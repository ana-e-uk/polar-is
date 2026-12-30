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
from storage.bucket_lookup import ensure_bucket_lookup
from storage.grid_topology import (
    _axis_edges,
    grid_cell_area,
    latitude_edges,
    ensure_grid_catalog,
    era5_template,
)
from storage.hierarchy import DAILY_SAMPLES, next_time_label, product_policy, samples
from storage.catalog_store import open_catalog
from storage.ingest_data.incremental import (
    _save_month,
    combination_parameters,
    publish_calendar,
    source_identity,
)
from storage.ingest_data.product_partitions import (
    dataset_variant_identity,
    register_variable,
)
from storage.ingest_data.publication import staged_store, store_path
from storage.ingest_data.windows import Window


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
    combined = (numerator / denominator).where(source_count >= 2)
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
            lat_b=("y_b", latitude_edges(data)),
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


_REMAP_AREAS: dict[str, xr.DataArray] = {}


def _remap_area(xe, grid, grid_id):
    """Reuse the spherical areas used by ESMF's conservative weights across days."""
    area = _REMAP_AREAS.get(grid_id)
    if area is None:
        # Projected pixel widths cannot recover the spherical overlap fractions.
        area = xr.DataArray(xe.util.cell_area(grid).values, dims=("y", "x"))
        if len(_REMAP_AREAS) >= 4:
            _REMAP_AREAS.clear()
        _REMAP_AREAS[grid_id] = area
    return area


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
        density = values.fillna(0) / _remap_area(xe, source_grid, source_hash)
        support = regridder(values.notnull().astype(float))
        remapped = (regridder(density) * _remap_area(xe, target_grid, target_hash)).where(support > 0)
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


def _daily_field(row, day, settings, required, overlap):
    """Apply independent per-cell thresholds to scientific values and acquired labels."""
    with xr.open_dataset(store_path(settings, row["relative_path"])) as data:
        y, x = overlap.slices(Window.of(row))
        fields = data[["polaris_sum", "polaris_count", "acquired"]]
        stats = fields.sel(timestamp=pd.Timestamp(day)).isel(y=y, x=x).load()
    field = stats.polaris_sum.where(stats.polaris_count >= required)
    if row["aggregation"] == "average":
        field = field / stats.polaris_count.where(stats.polaris_count > 0)
    return field.values, (stats.acquired >= required).values


def dataset_key(row):
    """Count each dataset once even where its regional domains overlap."""
    return row["repository"], row["dataset"]


def daily_contributors(inputs, day, settings, target, grids, regrid, window=None):
    """Return one field and acquisition mask per distinct dataset on the target grid."""
    config = settings.combined_dataset
    minimum = float(config["minimum_daily_coverage"])
    if not 0 < minimum <= 1:
        raise ValueError("minimum_daily_coverage must be in (0, 1]")
    contributors = {}
    for key, tiles in sorted(inputs.items()):
        domains = defaultdict(list)
        for tile in tiles:
            required = math.ceil(DAILY_SAMPLES[tile["temporal_resolution"]] * minimum)
            if sum(stamp.startswith(day) for stamp in tile["observations"]) >= required:
                domains[tile["grid_id"]].append((tile, required))
        for gid, pieces in sorted(domains.items()):
            source = grids[gid]
            extent = Window(0, 0, source.sizes["y"], source.sizes["x"])
            if source is target and window is not None:
                extent = window
            values = np.full((extent.bottom - extent.y, extent.right - extent.x), np.nan)
            acquired = np.zeros_like(values)
            for tile, required in pieces:
                overlap = extent.intersection(Window.of(tile))
                if overlap:
                    region = overlap.slices(extent)
                    values[region], acquired[region] = _daily_field(
                        tile, day, settings, required, overlap
                    )
            field = xr.DataArray(values, dims=("y", "x"))
            covered = xr.DataArray(acquired, dims=("y", "x"))
            if source is not target:
                method = ("regridding_method" if tile["aggregation"] == "average"
                          else "accumulated_regridding_method")
                pair = regrid(xr.concat([field, covered], dim="component"), source, target,
                              Path(config["cache_dir"]), config[method])
                if window is not None:
                    pair = pair.isel(y=slice(window.y, window.bottom), x=slice(window.x, window.right))
                field = pair.isel(component=0, drop=True).reset_coords(drop=True)
                covered = pair.isel(component=1, drop=True).reset_coords(drop=True)
            covered = covered > 0
            field = field.where(covered)
            if key in contributors:
                previous, mask, _ = contributors[key]
                field = previous.fillna(field)
                covered = covered | mask
            contributors[key] = field, covered, _weight_for(tile, config)
    return contributors


def combine_contributors(contributors, day):
    """Publish only the overlap and keep acquired missing values distinct from absent data."""
    if len(contributors) < 2:
        return None
    fields, masks, weights = zip(*contributors.values())
    overlap = xr.concat(masks, dim="source").sum("source") >= 2
    if not overlap.any().item():
        return None
    values, count = combine_daily_arrays(fields, weights)
    sources = [key for key, (_, mask, _) in contributors.items() if (mask & overlap).any().item()]
    return (samples(values, overlap).assign(source_count=count.where(overlap, 0))
            .expand_dims(timestamp=[pd.Timestamp(day)]).assign_attrs(contributors=sources))


def _combine_day(inputs, day, settings, target, grids, regrid):
    """Combine compatible daily fields at their common positions."""
    return combine_contributors(daily_contributors(inputs, day, settings, target, grids, regrid), day)


def combination_groups(rows, pending=None):
    """Group compatible source tiles by variable, selectors, day and distinct dataset."""
    groups = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for row in rows:
        if row.get("combined") or row["temporal_resolution"] not in DAILY_SAMPLES:
            continue
        # Domain describes the footprint. Height and other physical coordinates
        # must agree before fields can contribute to the same output.
        params = combination_parameters(row)
        key = (row["variable"], json.dumps(params, sort_keys=True, separators=(",", ":")), row["month"])
        variant = dataset_key(row)
        for day in row["day_revisions"]:
            if pending is not None and day not in pending.get(key, ()):
                continue
            groups[key][day][variant].append(row)
    return groups


def _eligible_groups(catalog, work):
    """Decode one variable and month at a time, including during policy rechecks."""
    if work is None:
        pending = None
        months = catalog.combination_months()
    else:
        pending = defaultdict(set)
        for variable, parameters, day in work:
            pending[variable, parameters, day[:7]].add(day)
        months = sorted({(variable, month) for variable, _, month in pending})
    for variable, month in months:
        rows = catalog.support(variable=variable, first=month, last=month, combined=False)
        for key, days in sorted(combination_groups(rows, pending).items()):
            eligible = {day: inputs for day, inputs in days.items() if len(inputs) >= 2}
            if eligible:
                yield key, eligible


def _withdraw_periods(series, month, settings, catalog):
    """Withdraw intersecting daily partitions and calendar parents before rebuilding."""
    start = pd.Timestamp(month)
    stop = next_time_label(start, "1MS")
    for product in catalog.products(series=series, start=start.isoformat(), stop=stop.isoformat()):
        store_path(settings, product["relative_path"]).unlink()
        catalog.delete_product(product["partition_id"])


def _combination_target(settings, catalog):
    """Resolve the target geometry once when the first eligible pair is found."""
    config = settings.combined_dataset
    fields = catalog.variables()
    target_key = config["target_repository"], config["target_dataset"]
    targets = {r["grid_id"]: r["spatial_resolution"] for r in fields if dataset_key(r) == target_key}
    if not targets and target_key[1] == "era5_single_level":
        # Geometry is independent of whether any target observations have arrived.
        asset = ensure_grid_catalog(era5_template(), settings=settings, catalog=catalog)
        with xr.open_dataset(settings.grids_dir / f"{asset.grid_id}.nc") as grid:
            ensure_bucket_lookup(asset, grid, settings=settings)
        targets[asset.grid_id] = .25
    if not targets:
        # Other configured targets may already have an identical grid in the store.
        sources = {r["grid_id"]: r["spatial_resolution"] for r in fields if not r.get("combined")}
        if len(sources) != 1:
            return None
        targets = sources
    if len(targets) != 1:
        raise ValueError("Combination needs one ingested canonical target grid")
    return next(iter(targets.items()))


def _combine(settings, regrid, catalog, work):
    """Refresh changed days one month at a time, sharing the target and source grids."""
    config = settings.combined_dataset
    policy = stable_128_bit_id({k: v for k, v in config.items() if k != "cache_dir"})
    written = []
    changed = {}
    with ExitStack() as stack:
        grids = {}
        for (variable, parameters, month), eligible in _eligible_groups(catalog, work):
            if not grids:
                geometry = _combination_target(settings, catalog)
                if geometry is None:
                    return []
                target_id, resolution = geometry
                target = stack.enter_context(xr.open_dataset(settings.grids_dir / f"{target_id}.nc"))
                grids[target_id] = target
                if target.latitude.ndim != 1 or target.longitude.ndim != 1:
                    raise ValueError("The combination target must be rectilinear")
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
            for gid in sorted({r["grid_id"] for r in sources} - grids.keys()):
                grids[gid] = stack.enter_context(xr.open_dataset(settings.grids_dir / f"{gid}.nc"))
            info = dict(
                repository=config["repository"],
                dataset=config["dataset"],
                additional_parameters=json.loads(parameters),
                variable=variable,
                display_name=config["display_name"],
                temporal_resolution="1D",
                spatial_resolution=resolution,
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
            existing = catalog.support(series=series, first=month, last=month)
            row = existing[0] if existing else None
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
                    r["series_id"]: r["day_revisions"][day]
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
                # The signature already covers every tile revision and the policy.
                # Keep the contributing dataset names for attribution.
                row["dependencies"][day] = result.attrs.pop("contributors")
            if not changes and not withdrawn:
                continue
            changed.setdefault(series, (info, set()))[1].add(month)
            info["levels"] = register_variable(info, settings, catalog)
            catalog.save_series(dataset_variant_identity(info)[0], info)
            row["levels"] = info["levels"]
            path = store_path(settings, row["relative_path"], required=bool(existing))
            if withdrawn:
                _withdraw_periods(series, month, settings, catalog)
                if not row["observations"]:
                    catalog.delete_support(series, month)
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
            catalog.save_support(row)
        for info, months in changed.values():
            series = info["series_id"]
            rows = [r for year in sorted({month[:4] for month in months})
                    for r in catalog.support(series=series, first=year+"-01", last=year+"-12")]
            written.extend(
                publish_calendar(
                    info, rows, months,
                    target.cell_area.reset_coords(drop=True), settings, catalog
                )
            )
    return list({r["partition_id"]: r for r in written}.values())


def combine_published(settings, regrid=None):
    """Run in a separate transaction while the caller holds the writer lock."""
    config = settings.combined_dataset
    if not config.get("enabled"):
        return []
    with open_catalog(settings) as catalog:
        targets = {r["grid_id"] for r in catalog.variables(dataset=config["target_dataset"])
                   if r["repository"] == config["target_repository"]}
        revision = stable_128_bit_id(dict(policy={k: v for k, v in config.items() if k != "cache_dir"},
                                          grids=sorted(targets)))
        work = catalog.pending_combinations(revision)
        if work == []:
            return []
    with staged_store(settings, stage_cache=True) as staged:
        with open_catalog(staged, write=True) as catalog:
            written = _combine(staged, regrid or regrid_daily_to_target, catalog, work)
            catalog.finish_combination(revision)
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
