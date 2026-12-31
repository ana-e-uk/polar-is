"""Estimate a fresh ingestion or measure a local rewrite in a disposable stage."""

import argparse
from contextlib import redirect_stdout
import json
from functools import lru_cache
from math import ceil
from pathlib import Path
import sys
from time import perf_counter

import pandas as pd
import xarray as xr

from polaris.config import get_settings
from storage import hierarchy
from storage.bucket_lookup import bucket_windows
from storage.catalog_store import empty_catalog_bytes
from storage.grid_topology import carra_coordinates, era5_template
from storage.hierarchy import (
    DAILY_SAMPLES, FREQUENCIES, complete_period_labels, normalize_temporal_resolution,
    partition_periods, product_policy, utc_index,
)
from storage.ingest_data.aggregate_data import infer_native_temporal_resolution
from storage.ingest_data.incremental import check_cadence, ingest_batch, resolve_grid
from storage.ingest_data.ingest_data import (
    _read_data_to_manage, _validate_request, check_data, check_disk_capacity,
)
from storage.ingest_data.publication import staged_store, store_snapshot
from storage.ingest_data.standardize import prepare_source, read_metadata, standardize
from storage.ingest_data.windows import Window, aligned_tiles
from storage.limits import storage_bytes


def _cells(window, factor=1):
    """Count touched cells on the original grid, including partial cells at each edge."""
    rows = ceil(window.bottom / factor) - window.y // factor
    cols = ceil(window.right / factor) - window.x // factor
    return rows * cols


def estimate_ingestion(file_bytes, grid, timestamps, cadence, policy=None, *,
                       reuse_grid=False, crop=None, settings=None, buckets=None, reuse_catalog=False):
    """Estimate fresh managed bytes and elapsed seconds without opening a data field."""
    settings = settings or get_settings()
    policy = {"aggregation": "average"} if policy is None else policy
    current_month = hierarchy.current_utc_month()
    cadence = normalize_temporal_resolution(cadence)
    dates = utc_index(timestamps)
    if type(file_bytes) is not int or file_bytes <= 0:
        raise ValueError("Expected positive input bytes")
    check_cadence(dates, cadence)
    if infer_native_temporal_resolution(dates, cadence) != cadence:
        raise ValueError("Timestamp cadence differs from the declared native cadence")
    if normalize_temporal_resolution(policy.get("temporal_resolution", cadence)) != cadence:
        raise ValueError("Policy and input cadence disagree")
    levels = product_policy(policy, cadence, settings)
    if grid is None:
        grid = _grid(policy_grid(policy))
    elif crop is None and policy_grid(policy):
        grid, crop = _source_window(grid, policy)
    ny, nx = grid.sizes["y"], grid.sizes["x"]
    full = Window(0, 0, ny, nx)
    crop = crop or full
    if full.intersection(crop) != crop:
        raise ValueError("Crop must be inside the grid")
    if buckets is None:
        buckets = bucket_windows(grid, "0" * 32, settings.container_grid)
    tiles = list(aligned_tiles(crop, (ny, nx), buckets, settings))
    months = dates.to_period("M").nunique()
    days = dates.normalize().nunique()
    complete = {}
    for level in levels:
        resolution = level.resolution(cadence)
        if resolution not in complete:
            complete[resolution] = dates if resolution == cadence else pd.DatetimeIndex(
                complete_period_labels(dates, cadence, resolution)
            )

    # Effective compressed bytes per observation and per set of sufficient
    # statistics from the temperature pilots in tests/integration/REPORT.md.
    projected = grid.latitude.ndim == 2
    raw_rate, derived_rate, daily_rate = (1.65, 8.0, 5.4) if projected else (1.65, 10.5, 6.6)
    native_values = _cells(crop) * len(dates)
    padded_cells = sum(_cells(tile) for tile, _ in tiles)
    pending = sum(n for n in dates.normalize().value_counts() if n < DAILY_SAMPLES.get(cadence, 1))
    support_files = months * len(tiles)
    support = (34_000 * support_files + _cells(crop) * (days * daily_rate + pending * raw_rate)
               + (padded_cells - _cells(crop)) * days * .04)
    grid_bytes = 0 if reuse_grid else (
        ny * nx * (24 if projected else 8) + 16_000 + (ny + nx) * (8 if projected else 24)
        + 175 * len(buckets)
    )
    products = []
    derived_values = raw_values = 0
    for level in levels:
        labels = complete[level.resolution(cadence)]
        product = level.to_dict()
        if level.years:
            periods = labels.to_period("M")
            retained = [m for m in periods.unique() if level.retains_month(m, current_month)]
            labels = labels[periods.isin(retained)]
            product["effective_years"] = sorted({m.year for m in retained})
            if "rolling-year" in level.years:
                product["rolling_start_month"] = str(current_month - 12)
                product["rolling_end_month"] = str(current_month)
        native = level.time_unit == "Source"
        partitions = partition_periods(labels, level.time_unit)
        files = len(tiles) * partitions.nunique()
        count = _cells(crop, level.coarseness_factor) * len(labels)
        if native and level.coarseness_factor == 1:
            raw_values += count
            size = files * 14_000 + count * raw_rate
        else:
            derived_values += count
            size = files * 30_000 + count * derived_rate
        products.append(dict(**product, labels=len(labels), files=files,
                             estimated_bytes=round(size)))
    product_files = sum(row["files"] for row in products)
    # Allow for SQLite pages, indexed product rows and monthly continuation records.
    index = (0 if reuse_catalog else empty_catalog_bytes()) + (
        475 * product_files + 270 * support_files + len(tiles) * (23 * len(dates) + 15 * days)
    )
    breakdown = dict(products=sum(row["estimated_bytes"] for row in products),
                     continuation=round(support), grid_and_buckets=grid_bytes, indexes=index)
    added = sum(breakdown.values())

    # Reading, standardizing and reducing every input still costs time when
    # native output is omitted. Charge only its extra write cost to raw_values.
    seconds = (.25 + file_bytes / 150e6 + .16 * support_files + .075 * product_files
               + .075 * padded_cells * len(dates) / 1e6
               + (.16 * native_values + .11 * raw_values + 1.75 * derived_values) / 1e6)
    return dict(input_bytes=file_bytes, cadence=cadence, observations=len(dates),
                pending_observations=int(pending), grid_shape=[ny, nx], tiles=len(tiles),
                aggregation=policy["aggregation"], levels=products, estimated_bytes=breakdown,
                estimated_added_bytes=added, total_with_input_bytes=file_bytes + added,
                estimated_seconds=round(seconds, 2),
                scope="One new variable/time range, local temperature calibration. "
                      "Excludes overlap, combination, downloads and temporary files.")


def policy_grid(policy, requested=None):
    """Use the dataset domain by default and reject a conflicting grid override."""
    dataset = policy.get("dataset")
    known = None
    if dataset == "era5_single_level":
        known = "era5"
    elif dataset in ("carra_height", "carra_single_level", "carra_pressure_level"):
        region = policy["additional_parameters"]["region"]
        known = f"carra-{region}"
    if known and requested and known != requested:
        raise ValueError(f"Grid {requested} conflicts with {dataset} grid {known}")
    return known or requested


@lru_cache(maxsize=3)
def _grid(name):
    if name == "era5":
        return era5_template()
    if name in ("carra-east", "carra-west"):
        return carra_coordinates(name.removeprefix("carra-"))
    raise ValueError(f"Unknown grid {name!r}")


@lru_cache(maxsize=6)
def _provider_buckets(name, configuration):
    """Reuse static bucket boundaries across requests for the same full domain."""
    return bucket_windows(_grid(name), "0" * 32, dict(configuration))


def estimate_provider_requests(record, requests, settings, *, reuse_grid, reuse_catalog=False):
    """Price one variable and rectangle together so monthly transfers can complete a year."""
    name = policy_grid(record)
    grid = _grid(name)
    cadence = normalize_temporal_resolution(record["temporal_resolution"])
    area = requests[0].parameters.get("area")
    crop = Window(0, 0, grid.sizes["y"], grid.sizes["x"])
    if area is not None:
        north, west, south, east = area
        y, bottom = grid.latitude.to_index().get_indexer([south, north])
        x, right = grid.longitude.to_index().get_indexer([west, east])
        if min(y, bottom, x, right) < 0:
            raise ValueError("Provider rectangle is outside the canonical grid")
        crop = Window(int(y), int(x), int(bottom + 1), int(right + 1))
    buckets = _provider_buckets(name, tuple(sorted(settings.container_grid.items())))
    ranges = [req.timestamps() for req in requests]
    dates = ranges[0].append(ranges[1:]).unique().sort_values()
    observations = [_cells(crop) * len(labels) for labels in ranges]
    transfers = [8 * n + 65536 for n in observations]
    cost = estimate_ingestion(sum(transfers), grid, dates, cadence, record, crop=crop,
                              settings=settings, reuse_grid=reuse_grid, buckets=buckets,
                              reuse_catalog=reuse_catalog)
    # Charge shared geometry once and apportion the batch products by input count.
    geometry = cost["estimated_bytes"]["grid_and_buckets"]
    remaining = cost["estimated_added_bytes"] - geometry
    total = sum(observations)
    for count, size in zip(observations, transfers, strict=True):
        share = remaining * count // total
        yield count, size, share + geometry
        geometry = 0
        total -= count
        remaining -= share


def _source_window(source, policy):
    """Locate source coordinates on the same original grid used during ingestion."""
    record = dict(policy, shape=[source.sizes["y"], source.sizes["x"]])
    _, grid = resolve_grid(source, record)
    return grid, Window.of(record)


def estimate_file(path, cadence, policy=None, *, variable=None, grid_name=None, reuse_grid=False):
    """Resolve file geometry through the same canonical grid and crop checks as ingestion."""
    record = dict(policy or {"aggregation": "average"})
    name = policy_grid(record, grid_name)
    if name == "era5":
        record["dataset"] = "era5_single_level"
    elif name:
        record.setdefault("dataset", "carra_height")
        record["additional_parameters"] = dict(record.get("additional_parameters", {}),
                                               region=name.removeprefix("carra-"))
    if variable and record.get("variable", variable) != variable:
        raise ValueError("Selected variable conflicts with the management record")
    with xr.open_dataset(path) as ds:
        source, _, kind = prepare_source(
            ds, variable=variable, record=record, metadata_only=True,
        )
        record["grid_type"] = kind
        grid, crop = _source_window(source, record)
        return estimate_ingestion(Path(path).stat().st_size, grid, source.timestamp.values,
                                  cadence, record, crop=crop, reuse_grid=reuse_grid)


def preview_ingestion(path, policy, *, settings=None):
    """Measure source changes using real compression and overlap rules without publication."""
    settings = settings or get_settings()
    _validate_request(policy, 1)
    if "remote" in policy:
        raise ValueError("Preview requires a local policy without a remote request")
    if not settings.products_dir.parent.is_dir():
        raise ValueError("Preview requires an existing store. Omit --preview for a fresh estimate.")
    record = dict(policy, file_paths=[str(Path(path).resolve())], keep_source=True)
    started = perf_counter()
    with store_snapshot(settings), staged_store(settings, publish=False) as staged:
        before = storage_bytes(staged)
        records, size = check_data([record], staged)
        check_disk_capacity(size, staged)
        scratch = staged.products_dir.parent / "tmp"
        scratch.mkdir()
        manifest = scratch / "standardized.jsonl"
        standardize(records, scratch, manifest, settings=staged)
        written = ingest_batch(read_metadata(manifest), staged)
        after = storage_bytes(staged)
    return dict(input_bytes=size, managed_bytes_before=before, managed_bytes_after=after,
                storage_delta_bytes=after-before, partitions_written=len(written),
                elapsed_seconds=round(perf_counter()-started, 3),
                scope="Discarded local source preview. Excludes combination and temporary files.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", type=Path)
    source.add_argument("--bytes", type=int, dest="size", help="Prospective input file bytes")
    parser.add_argument("--variable", help="NetCDF variable name for a multi-field file")
    parser.add_argument("--grid", choices=["era5", "carra-east", "carra-west"])
    parser.add_argument("--start", help="UTC start for a prospective file")
    parser.add_argument("--samples", type=int, help="Contiguous timestamp count for --bytes")
    parser.add_argument("--cadence", type=normalize_temporal_resolution, choices=FREQUENCIES)
    parser.add_argument("--policy", type=Path, help="One management record. Default levels keep "
                        "native factor 1 for the current UTC month and the preceding 12 months.")
    parser.add_argument("--reuse-grid", action="store_true", help="Grid and buckets already registered")
    parser.add_argument("--preview", action="store_true",
                        help="Measure an actual --file against the configured store using --policy")
    args = parser.parse_args(argv)
    try:
        policy = dict(aggregation="average")
        if args.policy:
            records = _read_data_to_manage(args.policy)
            if len(records) != 1:
                parser.error("Pass one policy record for the variable being estimated")
            policy = records[0]
        if args.preview:
            if not args.file or not args.policy:
                parser.error("--preview requires --file and --policy")
            if args.grid or args.reuse_grid or args.cadence or args.variable or args.start or args.samples is not None:
                parser.error("--preview takes the grid, cadence and variable from the file and policy")
            with redirect_stdout(sys.stderr):
                result = preview_ingestion(args.file, policy)
            print(json.dumps(result, indent=2))
            return
        args.grid = policy_grid(policy, args.grid)
        cadence = args.cadence or policy.get("temporal_resolution")
        if not cadence and args.grid:
            cadence = "1H" if args.grid == "era5" else "3H"
        if not cadence:
            parser.error("Specify --cadence or a known --grid")
        cadence = normalize_temporal_resolution(cadence)
        if args.file:
            if args.start or args.samples is not None:
                parser.error("--file reads timestamps directly")
            result = estimate_file(args.file, cadence, policy, variable=args.variable,
                                   grid_name=args.grid, reuse_grid=args.reuse_grid)
        else:
            if not (args.grid and args.start and args.samples and args.samples > 0):
                parser.error("--bytes requires --grid, --start and positive --samples")
            dates = pd.date_range(utc_index([args.start])[0], periods=args.samples, freq=FREQUENCIES[cadence])
            grid = None if policy_grid(policy) else _grid(args.grid)
            result = estimate_ingestion(args.size, grid, dates, cadence, policy,
                                        reuse_grid=args.reuse_grid)
    except (ValueError, KeyError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
