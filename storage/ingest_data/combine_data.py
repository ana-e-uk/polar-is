"""Combine compatible daily fields after source publication or on manual retry.

The source datasets remain on their native grids until after their daily mean
and per-cell coverage threshold have been calculated.  Spatial operators and
their grid geometry are cached independently of the source values.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd
import xarray as xr

from polaris.config import get_settings
from storage.catalog import stable_128_bit_id
from storage.grid_topology import (
    _axis_edges,
    grid_cell_area,
)
from storage.hierarchy import product_policy, samples
from storage.ingest_data.downloaded_manifest import _write_jsonl_atomically
from storage.ingest_data.incremental import (
    _save_month,
    combination_parameters,
    publish_calendar,
    source_identity,
    support_index,
)
from storage.ingest_data.product_partitions import (
    _read_jsonl,
    dataset_variant_identity,
    register_variable,
)
from storage.ingest_data.publication import staged_store

_EXPECTED_DAILY_SAMPLES = {"1H": 24, "3H": 8, "1D": 1}


def daily_mean_with_coverage(
    values: xr.DataArray,
    native_resolution: str,
    minimum_coverage: float,
) -> xr.DataArray:
    """Return daily means only where enough native samples are valid."""
    if not 0 < minimum_coverage <= 1:
        raise ValueError("minimum_daily_coverage must be in the interval (0, 1]")
    try:
        expected = _EXPECTED_DAILY_SAMPLES[native_resolution]
    except KeyError as error:
        raise ValueError(
            f"Cannot create daily values from {native_resolution!r} data"
        ) from error
    required = math.ceil(expected * minimum_coverage)
    resampler = values.resample(timestamp="1D")
    result = resampler.mean(skipna=True, keep_attrs=True)
    valid_count = resampler.count()
    result = result.where(valid_count >= required)
    result.attrs = values.attrs.copy()
    result.attrs.update(
        {
            "polaris_daily_expected_samples": expected,
            "polaris_daily_required_samples": required,
            "polaris_minimum_daily_coverage": minimum_coverage,
        }
    )
    return result


def combine_daily_arrays(
    arrays: Iterable[xr.DataArray],
    weights: Iterable[float],
) -> tuple[xr.DataArray, xr.DataArray]:
    """Combine aligned fields and return their mean and contributor count."""
    arrays = list(arrays)
    weights = list(weights)
    if not arrays:
        raise ValueError("At least one daily source array is required")
    if len(arrays) != len(weights):
        raise ValueError("Every daily source array must have one weight")
    if any(not np.isfinite(weight) or weight <= 0 for weight in weights):
        raise ValueError("Combined dataset weights must be finite and positive")

    aligned = xr.align(*arrays, join="outer", copy=False)
    numerator = xr.zeros_like(aligned[0], dtype=np.float64)
    denominator = xr.zeros_like(aligned[0], dtype=np.float64)
    source_count = xr.zeros_like(aligned[0], dtype=np.int16)
    for values, weight in zip(aligned, weights):
        valid = values.notnull()
        numerator = numerator + values.fillna(0) * weight
        denominator = denominator + valid.astype(np.float64) * weight
        source_count = source_count + valid.astype(np.int16)
    combined = (numerator / denominator).where(denominator > 0)
    combined.attrs = arrays[0].attrs.copy()
    source_count.name = "source_count"
    source_count.attrs = {
        "long_name": "number of source datasets contributing to Combined",
        "units": "1",
    }
    return combined, source_count


def _projected_corners(data: xr.Dataset) -> tuple[np.ndarray, np.ndarray] | None:
    if "projection_x" not in data.coords or "projection_y" not in data.coords:
        return None
    from storage.grid_topology import transformer_from_grid_mapping

    transformer = transformer_from_grid_mapping(data)
    if transformer is None:
        return None
    x_edges = _axis_edges(data, "projection_x")
    y_edges = _axis_edges(data, "projection_y")
    xx, yy = np.meshgrid(x_edges, y_edges)
    longitude, latitude = transformer.transform(xx, yy)
    return np.asarray(latitude), np.asarray(longitude) % 360


def xesmf_grid(data: xr.Dataset) -> xr.Dataset:
    """Return an xESMF grid plus centers, corners, and retained cell areas."""
    latitude = data["latitude"]
    longitude = data["longitude"]
    grid = xr.Dataset(
        coords={
            "lat": (latitude.dims, latitude.data, latitude.attrs),
            "lon": (longitude.dims, longitude.data, longitude.attrs),
        }
    )
    if latitude.ndim == 1 and longitude.ndim == 1:
        grid = grid.assign_coords(
            lat_b=("y_b", _axis_edges(data, "latitude")),
            lon_b=("x_b", _axis_edges(data, "longitude")),
        )
    else:
        corners = _projected_corners(data)
        if corners is not None:
            grid = grid.assign_coords(
                lat_b=(("y_b", "x_b"), corners[0]),
                lon_b=(("y_b", "x_b"), corners[1]),
            )
    grid["cell_area"] = grid_cell_area(data)
    grid["domain_mask"] = xr.DataArray(
        np.ones((data.sizes["y"], data.sizes["x"]), dtype=np.int8),
        dims=("y", "x"),
        attrs={
            "long_name": "static source-grid domain mask",
            "flag_values": [0, 1],
            "flag_meanings": "outside_domain inside_domain",
        },
    )
    if "crs" in data:
        for name in ("crs_wkt", "spatial_ref", "grid_mapping_name"):
            if name in data["crs"].attrs:
                grid.attrs[name] = data["crs"].attrs[name]
    return grid


def _grid_hash(grid: xr.Dataset) -> str:
    digest = hashlib.blake2b(digest_size=16)
    for name in ("lat", "lon", "lat_b", "lon_b"):
        if name not in grid:
            continue
        values = np.ascontiguousarray(grid[name].values, dtype=np.float64)
        digest.update(name.encode())
        digest.update(str(values.shape).encode())
        digest.update(values.tobytes())
    digest.update(json.dumps(grid.attrs, sort_keys=True, default=str).encode())
    return digest.hexdigest()


def _write_netcdf_once(data: xr.Dataset, path: Path) -> None:
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.partial.nc")
    try:
        data.to_netcdf(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.partial")
    try:
        temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _load_xesmf():
    try:
        import xesmf as xe
    except ImportError as error:
        raise RuntimeError(
            "Combined spatial remapping requires xESMF and ESMF/ESMPy. "
            "Run this pipeline from the project's xESMF-capable environment."
        ) from error
    return xe


def _is_periodic(grid: xr.Dataset) -> bool:
    if grid["lon"].ndim != 1 or "lon_b" not in grid:
        return False
    edges = np.asarray(grid["lon_b"].values)
    return bool(abs(edges[-1] - edges[0]) >= 359)


def regrid_daily_to_target(
    values: xr.DataArray,
    source: xr.Dataset,
    target: xr.Dataset,
    cache_dir: Path,
    method: str,
) -> xr.DataArray:
    """Apply one cached xESMF operator to a daily source field."""
    source_grid = xesmf_grid(source)
    target_grid = xesmf_grid(target)
    source_hash = _grid_hash(source_grid)
    target_hash = _grid_hash(target_grid)
    weights_dir = cache_dir / "weights"

    operator_id = f"{source_hash}__to__{target_hash}__{method}"
    weights_path = weights_dir / f"{operator_id}.nc"
    weights_dir.mkdir(parents=True, exist_ok=True)
    xe = _load_xesmf()
    common_kwargs = {
        "periodic": _is_periodic(source_grid),
        "unmapped_to_nan": True,
        "ignore_degenerate": True,
    }
    if weights_path.exists():
        regridder = xe.Regridder(
            source_grid,
            target_grid,
            method,
            filename=str(weights_path),
            reuse_weights=True,
            **common_kwargs,
        )
    else:
        temporary_weights = weights_path.with_name(f".{weights_path.stem}.partial.nc")
        try:
            regridder = xe.Regridder(
                source_grid,
                target_grid,
                method,
                filename=str(temporary_weights),
                **common_kwargs,
            )
            temporary_weights.replace(weights_path)
        finally:
            temporary_weights.unlink(missing_ok=True)
    _write_json(
        weights_dir / f"{operator_id}.json",
        {
            "method": method,
            "periodic_source": _is_periodic(source_grid),
            "source_grid_hash": source_hash,
            "target_grid_hash": target_hash,
            "weight_file": weights_path.name,
            "xesmf_version": getattr(xe, "__version__", None),
        },
    )
    if method == "conservative":
        # Conservative interpolation acts on densities. Missing cells add no
        # quantity and must not inflate neighboring totals by renormalization.
        density = values.fillna(0) / source_grid.cell_area
        support = regridder(values.notnull().astype(float))
        remapped = (regridder(density) * target_grid.cell_area).where(support > 0)
    else:
        remapped = regridder(values, keep_attrs=True, skipna=True, na_thres=1.0)
    # xESMF preserves auxiliary source coordinates. A projected source can
    # therefore leave its scalar CRS on an otherwise rectilinear target field.
    # Reconstruct the array with dimension coordinates only, then attach the
    # canonical target grid explicitly.
    dimension_coordinates = {
        dimension: remapped[dimension]
        for dimension in remapped.dims
        if dimension not in {"y", "x"} and dimension in remapped.coords
    }
    result = xr.DataArray(
        remapped.data,
        dims=remapped.dims,
        coords=dimension_coordinates,
        name=values.name,
        attrs=remapped.attrs.copy(),
    ).assign_coords(
        latitude=(
            target["latitude"].dims,
            target["latitude"].data,
            target["latitude"].attrs,
        ),
        longitude=(
            target["longitude"].dims,
            target["longitude"].data,
            target["longitude"].attrs,
        ),
    )
    return result


def _weight_for(record: dict[str, Any], configuration: dict[str, Any]) -> float:
    key = f"{record['repository']}/{record['dataset']}"
    return float(configuration.get("weights", {}).get(key, configuration["default_weight"]))


def _daily_field(row, day, settings, required):
    with xr.open_dataset(settings.products_dir.parent / row["relative_path"]) as data:
        stats = data.sel(timestamp=pd.Timestamp(day)).load()
    field = stats.polaris_sum.where(stats.polaris_count >= required)
    if row["aggregation"] == "average":
        field = field / stats.polaris_count.where(stats.polaris_count > 0)
    return field


def _combine_day(inputs, day, settings, target, grids, regrid):
    config = settings.combined_dataset
    minimum = float(config["minimum_daily_coverage"])
    if not 0 < minimum <= 1:
        raise ValueError("minimum_daily_coverage must be in (0, 1]")
    # Check distinct acquired labels before reading values or regridding.
    # Scientific NaNs are evaluated separately, at each cell.
    eligible = {}
    for variant, tiles in inputs.items():
        required = math.ceil(_EXPECTED_DAILY_SAMPLES[tiles[0]["temporal_resolution"]] * minimum)
        covered = [
            tile for tile in tiles
            if sum(stamp.startswith(day) for stamp in tile["observations"]) >= required
        ]
        if covered:
            eligible[variant] = (covered, required)
    if len(eligible) < 2:
        return None
    fields, weights, footprints = [], [], []
    for variant in sorted(eligible):
        tiles, required = eligible[variant]
        row = tiles[0]
        grid_id = row["grid_id"]
        source = grids[grid_id]
        values = np.full((source.sizes["y"], source.sizes["x"]), np.nan)
        footprint = np.zeros_like(values)
        for tile in tiles:
            y, x = tile["grid_y_start"], tile["grid_x_start"]
            ny, nx = tile["shape"]
            footprint[y : y + ny, x : x + nx] = 1
            values[y : y + ny, x : x + nx] = _daily_field(tile, day, settings, required).values
        field = xr.DataArray(values, dims=("y", "x"))
        covered = xr.DataArray(footprint, dims=("y", "x"))
        if source is not target:
            method = (
                config["regridding_method"]
                if row["aggregation"] == "average"
                else config["accumulated_regridding_method"]
            )
            # Remap the footprint independently of scientific NaNs, with the
            # same operator, in one call. Scientific NaNs may still be covered.
            pair = xr.concat([field, covered], dim="component")
            pair = regrid(pair, source, target, Path(config["cache_dir"]), method)
            field = pair.isel(component=0, drop=True)
            covered = pair.isel(component=1, drop=True)
        footprints.append(covered.reset_coords(drop=True) > 0)
        fields.append(field.reset_coords(drop=True))
        weights.append(_weight_for(row, config))
    footprint_count = xr.concat(footprints, dim="source").sum("source")
    if not (footprint_count >= 2).any().item():
        return None
    values, count = combine_daily_arrays(fields, weights)
    return (
        samples(values)
        .assign(source_count=count, polaris_covered=(footprint_count > 0).astype("int32"))
        .expand_dims(timestamp=[pd.Timestamp(day)])
    )


def _combination_groups(rows):
    groups = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for row in rows:
        if row.get("combined") or row["temporal_resolution"] not in _EXPECTED_DAILY_SAMPLES:
            continue
        # Domain describes the footprint. Height and other physical coordinates
        # must agree before fields can contribute to the same output.
        params = combination_parameters(row)
        key = (row["variable"], json.dumps(params, sort_keys=True), row["month"])
        variant = dataset_variant_identity(row)[0]
        for day in sorted({stamp[:10] for stamp in row["observations"]}):
            groups[key][day][variant].append(row)
    return groups


def _withdraw_periods(series, month, settings):
    """Remove affected derived files before rebuilding a now incomplete period."""
    keep = []
    for product in _read_jsonl(settings.product_index):
        prefix = month if product["temporal_resolution"] == "Day" else month[:4]
        if product["series_id"] == series and product["time_start"].startswith(prefix):
            (settings.products_dir.parent / product["relative_path"]).unlink()
        else:
            keep.append(product)
    _write_jsonl_atomically(settings.product_index, keep)


def _combine(settings, regrid):
    config = settings.combined_dataset
    if not config.get("enabled"):
        return []
    rows = _read_jsonl(support_index(settings))
    targets = {
        r["grid_id"]: r
        for r in rows
        if r["repository"] == config["target_repository"]
        and r["dataset"] == config["target_dataset"]
    }
    if not targets:
        # The first ingested dataset need not be the target. A later batch
        # supplying that grid will also consider the previously stored days.
        return []
    if len(targets) != 1:
        raise ValueError("Combination needs one ingested canonical target grid")
    target_id, target_row = next(iter(targets.items()))
    groups = _combination_groups(rows)
    policy = stable_128_bit_id({k: v for k, v in config.items() if k != "cache_dir"})
    written = []
    changed = {}
    with ExitStack() as stack:
        grids = {
            gid: stack.enter_context(xr.open_dataset(settings.grids_dir / f"{gid}.nc"))
            for gid in {r["grid_id"] for r in rows}
        }
        target = grids[target_id]
        if target.latitude.ndim != 1 or target.longitude.ndim != 1:
            raise ValueError("The combination target must be rectilinear")
        for (variable, parameters, month), days in sorted(groups.items()):
            eligible = {d: variants for d, variants in days.items() if len(variants) >= 2}
            if not eligible:
                continue
            sources = [
                tile
                for variants in eligible.values()
                for tiles in variants.values()
                for tile in tiles
            ]
            if (
                len({(r["units"], r["aggregation"]) for r in sources}) != 1
                or not sources[0]["units"]
            ):
                raise ValueError(f"Incompatible or unknown units or aggregation for {variable}")
            info = dict(
                repository=config["repository"],
                dataset=config["dataset"],
                additional_parameters=json.loads(parameters),
                variable=variable,
                display_name=config["display_name"],
                temporal_resolution="1D",
                spatial_resolution=target_row["spatial_resolution"],
                levels=config["levels"],
                aggregation=sources[0]["aggregation"],
                units=sources[0]["units"],
                grid_id=target_id,
                combined=True,
                grid_y_start=0,
                grid_x_start=0,
                phase_seconds=0,
                shape=[target.sizes["y"], target.sizes["x"]],
            )
            levels = product_policy(info, "1D", settings)
            if any(level.time_unit not in ("Day", "Month", "Year") for level in levels):
                raise ValueError("Combined products must use Day, Month or Year")
            series = info["series_id"] = source_identity(info)
            row = next(
                (r for r in rows if r["series_id"] == series and r["month"] == month), None
            )
            if row is None:
                row = dict(
                    info,
                    month=month,
                    observations={},
                    dependencies={},
                    relative_path=f"support/{series}/{month}.nc",
                )
            changes, withdrawn = [], []
            for day, inputs in sorted(eligible.items()):
                dependencies = {
                    r["series_id"]: stable_128_bit_id(
                        {
                            t: digest
                            for t, digest in r["observations"].items()
                            if t.startswith(day)
                        }
                    )
                    for tiles in inputs.values()
                    for r in tiles
                }
                signature = stable_128_bit_id(
                    dict(sources=dependencies, policy=policy, grid=target_id)
                )
                stamp = pd.Timestamp(day).isoformat()
                if row["observations"].get(stamp) == signature:
                    continue
                result = _combine_day(inputs, day, settings, target, grids, regrid)
                if result is None:
                    # A stricter threshold can disqualify an existing day.
                    if stamp in row["observations"]:
                        withdrawn.append(pd.Timestamp(day))
                        del row["observations"][stamp]
                        del row["dependencies"][day]
                    continue
                changes.append(result)
                row["observations"][stamp] = signature
                row["dependencies"][day] = dict(sources=dependencies, policy=policy)
            if not changes and not withdrawn:
                continue
            if row not in rows:
                rows.append(row)
            changed.setdefault(series, (info, set()))[1].add(month)
            info["levels"] = register_variable(info, settings)
            row["levels"] = info["levels"]
            path = settings.products_dir.parent / row["relative_path"]
            if withdrawn:
                _withdraw_periods(series, month, settings)
                if not row["observations"]:
                    rows.remove(row)
                    path.unlink()
                    continue
            if path.exists():
                with xr.open_dataset(path) as old:
                    replaced = [item.get_index("timestamp")[0] for item in changes]
                    keep = ~old.get_index("timestamp").isin(withdrawn + replaced)
                    if keep.any():
                        changes.append(old.isel(timestamp=keep).load())
            replacement = xr.concat(changes, dim="timestamp", join="exact").sortby("timestamp")
            _save_month(replacement, row, settings)
        for info, months in changed.values():
            written.extend(
                publish_calendar(
                    info, rows, months, target.cell_area.reset_coords(drop=True), settings
                )
            )
    if changed:
        _write_jsonl_atomically(support_index(settings), rows)
    return list({r["partition_id"]: r for r in written}.values())


def combine_published(settings, regrid=None):
    """Run in a separate transaction while the caller holds the writer lock."""
    from storage.ingest_data.ingest_data import validate_existing_store

    if not settings.combined_dataset.get("enabled"):
        return []
    with staged_store(settings) as staged:
        written = _combine(staged, regrid or regrid_daily_to_target)
        validate_existing_store(staged)
    return written


def combine_data(*, settings=None, regrid=None):
    """Manual retry without reingesting any sources."""
    from storage.ingest_data.ingest_data import (
        _ingestion_lock,
        prep_storage,
    )

    settings = settings or get_settings()
    with _ingestion_lock(settings):
        prep_storage(settings)
        return combine_published(settings, regrid)


if __name__ == "__main__":
    print(f"Published {len(combine_data())} combined partitions")
