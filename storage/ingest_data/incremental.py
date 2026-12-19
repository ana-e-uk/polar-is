"""Monthly support for continuations and post-ingestion combination.

A digest identifies each native observation on a fixed window. Daily sufficient
statistics survive even if no requested calendar period has finished yet.
"""

import math
from contextlib import ExitStack

import numpy as np
import pandas as pd
import xarray as xr

from storage.bucket_lookup import ensure_bucket_lookup
from storage.catalog import stable_128_bit_id
from storage.grid_topology import (
    add_rectilinear_bounds,
    canonical_grid,
    ensure_grid_catalog,
)
from storage.hierarchy import (
    FREQUENCIES,
    complete_period_labels,
    normalize_temporal_resolution,
    product_policy,
    reduce_statistics,
    samples,
    spatial_statistics,
    time_ranges,
)
from storage.ingest_data.downloaded_manifest import _write_jsonl_atomically
from storage.ingest_data.product_partitions import (
    _read_jsonl,
    dataset_variant_identity,
    register_variable,
    write_netcdf,
    write_product_partitions,
)
from storage.ingest_data.windows import Window, new_indices, partition_input


def support_index(settings):
    return settings.products_dir.parent / "support" / "series.jsonl"


def grid_window(native, record, settings):
    """A crop must carry a full grid reference, never infer its origin from the crop."""
    if record.get("grid_template"):
        with xr.open_dataset(record["grid_template"]) as opened:
            template = opened.load()
    elif record.get("global_era5"):
        template = add_rectilinear_bounds(
            xr.Dataset(
                coords={
                    "latitude": ("y", np.arange(-90, 90.25, 0.25)),
                    "longitude": ("x", np.arange(0, 360, 0.25)),
                }
            )
        )
    else:
        template = native
    if template.latitude.ndim == 1 and "latitude_bounds" not in template:
        template = add_rectilinear_bounds(template)
    grid = canonical_grid(template, record.get("grid_type"))
    offsets = {}
    for dim, axis in (("y", "latitude"), ("x", "longitude")):
        offset = record.get(f"grid_{dim}_start", 0)
        if template is not native and grid[axis].ndim == 1:
            offset = int(np.argmin(abs(grid[axis].values - native[axis].values[0])))
        end = offset + native.sizes[dim]
        if offset < 0 or end > grid.sizes[dim]:
            raise ValueError("Window exceeds canonical grid")
        for level in record["levels"]:
            factor = 1 if level["space"] == "source" else int(level["space"].split("-")[1])
            if offset % factor or (end != grid.sizes[dim] and end % factor):
                raise ValueError("Crop must contain complete globally aligned hierarchy cells")
        record[f"grid_{dim}_start"] = offset
        offsets[dim] = slice(offset, end)
    window = grid.isel(offsets)
    for axis in ("latitude", "longitude"):
        if not np.allclose(window[axis], native[axis], rtol=0, atol=1e-6):
            raise ValueError("Crop does not match its canonical grid")
    asset = ensure_grid_catalog(template, record.get("grid_type"), settings=settings)
    ensure_bucket_lookup(asset, grid, settings=settings)
    record.update(
        grid_id=asset.grid_id,
        grid_type=asset.grid_type,
        shape=[window.sizes["y"], window.sizes["x"]],
    )
    return window.cell_area.reset_coords(drop=True)


def source_identity(record):
    variant_id, _ = dataset_variant_identity(record)
    return stable_128_bit_id(
        dict(
            variant=variant_id,
            variable=record["variable"],
            grid=record["grid_id"],
            cadence=record["temporal_resolution"],
            shape=record["shape"],
            y=record["grid_y_start"],
            x=record["grid_x_start"],
        )
    )


def check_cadence(index, cadence):
    if not len(index) or not index.is_monotonic_increasing or not index.is_unique:
        raise ValueError("Expected nonempty, strictly increasing unique timestamps")
    if index.hasnans or any(index.microsecond) or any(index.nanosecond):
        raise ValueError("Expected timestamps at whole second precision")
    if cadence in ("1MS", "1YS"):
        valid = index.is_month_start if cadence == "1MS" else index.is_year_start
        if not valid.all() or not (index == index.normalize()).all():
            raise ValueError(f"Expected aligned {cadence} timestamps")
        return 0
    seconds = int(pd.Timedelta(FREQUENCIES[cadence]).total_seconds())
    phases = {int(t.timestamp()) % seconds for t in index}
    if len(phases) != 1:
        raise ValueError(f"Timestamp alignment differs from declared {cadence}")
    return phases.pop()


def _complete_days(row):
    expected = {"1H": 24, "3H": 8}.get(row["temporal_resolution"], 1)
    days = pd.DatetimeIndex(list(row["observations"])).normalize()
    counts = days.value_counts()
    return counts[counts == expected].index.sort_values()


def publish(stats, area, record, level, settings):
    if not stats.sizes["timestamp"]:
        return []
    factor = level.coarseness_factor
    product = spatial_statistics(stats, area, record["aggregation"], factor)
    return write_product_partitions(
        product,
        record,
        grid_id=record["grid_id"],
        grid_shape=record["shape"],
        time_unit=level.time_unit,
        temporal_resolution=level.resolution(record["temporal_resolution"]),
        coarseness_factor=factor,
        settings=settings,
    )


def publish_calendar(record, rows, months, area, settings):
    """Recompute affected month/year files from complete, disjoint daily support."""
    native = record["temporal_resolution"]
    base = native if native in ("1MS", "1YS") else "1D"
    levels = product_policy(record, native, settings)
    written = []
    for unit in ("Day", "Month", "Year"):
        targets = [level for level in levels if level.time_unit == unit]
        if not targets:
            continue
        resolution = targets[0].resolution(native)
        for period in sorted({m if unit == "Day" else m[:4] for m in months}):
            parts = [
                r
                for r in rows
                if r["series_id"] == record["series_id"] and r["month"].startswith(period)
            ]
            with ExitStack() as stack:
                arrays = []
                for row in parts:
                    complete = _complete_days(row)
                    if len(complete):
                        path = settings.products_dir.parent / row["relative_path"]
                        data = stack.enter_context(xr.open_dataset(path, chunks={}))
                        arrays.append(data.sel(timestamp=complete))
                if not arrays:
                    continue
                stats = xr.concat(arrays, dim="timestamp", join="exact").sortby("timestamp")
                if base != resolution:
                    labels = complete_period_labels(stats.timestamp, base, resolution)
                    if not labels:
                        continue
                    stats = reduce_statistics(stats, frequency=FREQUENCIES[resolution]).sel(
                        timestamp=labels
                    )
                for level in targets:
                    written.extend(publish(stats, area, record, level, settings))
    return written


def _save_month(stats, row, settings):
    path = settings.products_dir.parent / row["relative_path"]
    stats.timestamp.encoding.clear()
    write_netcdf(stats, path)
    row["size_bytes"] = path.stat().st_size
    row["revision"] = stable_128_bit_id(row["observations"])
    row["time_ranges"] = time_ranges(sorted(row["observations"]), row["temporal_resolution"])


def _publish_native_levels(chunk, info, levels, area, products, settings):
    """Replayed observations can fill a new level without updating daily sums."""
    written = []
    stamps = chunk.get_index("timestamp")
    for level in levels:
        if level.time_unit not in ("Source", "Hour"):
            continue
        missing = np.ones(len(stamps), dtype=bool)
        for product in products:
            if (
                product["series_id"] == info["series_id"]
                and product["temporal_resolution"] == level.time_unit
                and product["coarseness_factor"] == level.coarseness_factor
            ):
                for start, end in product["time_ranges"]:
                    missing &= ~((stamps >= start) & (stamps <= end))
        if not missing.any():
            continue
        values = chunk.isel(timestamp=missing)
        if level.coarseness_factor == 1:
            written.extend(
                write_product_partitions(
                    values.to_dataset(name=info["variable"]),
                    info,
                    grid_id=info["grid_id"],
                    grid_shape=info["shape"],
                    time_unit=level.time_unit,
                    temporal_resolution=info["temporal_resolution"],
                    coarseness_factor=1,
                    settings=settings,
                )
            )
        else:
            written.extend(publish(samples(values), area, info, level, settings))
    return written


def ingest_native(record, native, settings):
    cadence = normalize_temporal_resolution(record["temporal_resolution"])
    levels = product_policy(record, cadence, settings)
    variable = record["variable"]
    values = native[variable].transpose("timestamp", "y", "x").reset_coords(drop=True)
    # Use positional indexing throughout. Labelled source x/y axes must not
    # introduce an unintended outer join when canonical statistics are merged.
    values = values.drop_vars([dim for dim in ("y", "x") if dim in values.coords])
    index = pd.DatetimeIndex(values.timestamp.values)
    phase = check_cadence(index, cadence)
    info = {k: record[k] for k in ("repository", "dataset", "variable", "aggregation")}
    info.update(
        additional_parameters=dataset_variant_identity(record)[1],
        temporal_resolution=cadence,
        spatial_resolution=record.get("spatial_resolution"),
        units=values.attrs.get("units"),
        levels=[level.to_dict() for level in levels],
        phase_seconds=phase,
    )
    for key in ("grid_y_start", "grid_x_start", "grid_template", "global_era5", "grid_type"):
        if key in record:
            info[key] = record[key]
    info["levels"] = register_variable(info, settings)
    levels = product_policy(info, cadence, settings)
    area = grid_window(native, info, settings)
    # Provider requests already snap to all supported hierarchy factors.
    # Local crops need only align to the levels selected by the administrator.
    factors = (
        settings.supported_coarseness_factors
        if record.get("request_id") or info.get("global_era5")
        else [level.coarseness_factor for level in levels]
    )
    info["block_size"] = math.lcm(*factors)
    for level in levels:
        if level.coarseness_factor == 1 and level.time_unit in ("Hour", "Source"):
            # This product already preserves all samples for a new support month.
            info["verification_level"] = level.time_unit
            break
    for transient in ("grid_template", "global_era5"):
        info.pop(transient, None)
    path = support_index(settings)
    rows = _read_jsonl(path)
    windows, written = partition_input(info, rows, settings)
    parent = Window.of(info)
    for window in windows:
        y, x = window.slices(parent)
        tile = window.apply(info)
        tile["series_id"] = source_identity(tile)
        written.extend(
            _ingest_window(
                tile, values.isel(y=y, x=x), levels, area.isel(y=y, x=x), rows, settings
            )
        )
    if written or rows != _read_jsonl(path):
        _write_jsonl_atomically(path, sorted(rows, key=lambda r: (r["series_id"], r["month"])))
    return written


def _ingest_window(info, values, levels, area, rows, settings):
    series = info["series_id"]
    cadence = info["temporal_resolution"]
    index = values.get_index("timestamp")
    products = _read_jsonl(settings.product_index)
    written = []
    changed = set()
    rebuild = set()
    for row in rows:
        if row["series_id"] == series and row["levels"] != info["levels"]:
            if any(
                level.time_unit in ("Day", "Month", "Year") and level.to_dict() not in row["levels"]
                for level in levels
            ):
                rebuild.add(row["month"])
            row["levels"] = info["levels"]
    labels = index.strftime("%Y-%m")
    for month in sorted(set(labels)):
        row = next((r for r in rows if r["series_id"] == series and r["month"] == month), None)
        if row is None:
            row = dict(
                info, month=month, observations={}, relative_path=f"support/{series}/{month}.nc"
            )
            rows.append(row)
        chunk = values.isel(timestamp=np.flatnonzero(labels == month))
        indices = new_indices(chunk, row, settings.products_dir.parent)
        written.extend(_publish_native_levels(chunk, info, levels, area, products, settings))
        if not indices:
            continue
        chunk = chunk.isel(timestamp=indices)
        changed.update(t.strftime("%Y-%m-%d") for t in pd.DatetimeIndex(chunk.timestamp.values))
        stats = samples(chunk)
        # One daily row per observed day, including unfinished days. Missing
        # timestamps and invalid scientific values are deliberately distinct.
        days = pd.DatetimeIndex(chunk.timestamp.values).normalize().unique()
        if cadence in ("1H", "3H"):
            stats = reduce_statistics(stats, frequency="1D").sel(timestamp=days)
        else:
            stats = stats.assign_coords(timestamp=days)
        old_path = settings.products_dir.parent / row["relative_path"]
        with ExitStack() as stack:
            if old_path.exists():
                old = stack.enter_context(xr.open_dataset(old_path, chunks={}))
                both = xr.concat([old, stats], dim="timestamp", join="exact").sortby(
                    "timestamp"
                )
                days = both.get_index("timestamp").unique()
                stats = reduce_statistics(both, frequency="1D").sel(timestamp=days)
            _save_month(stats, row, settings)
    if changed or rebuild:
        rebuild.update(d[:7] for d in changed)
        written.extend(publish_calendar(info, rows, rebuild, area, settings))
    if changed:
        invalidate_combined(info, changed, rows, settings)
    return written


def combination_parameters(record):
    return {
        k: v
        for k, v in record["additional_parameters"].items()
        if k not in ("region", "domain")
    }


def invalidate_combined(info, days, support, settings):
    """Mark dependent products without running a combination or importing xESMF."""
    if info["temporal_resolution"] in ("1MS", "1YS"):
        return
    # Invalidate stored dependencies even if combination is currently disabled
    # or its configuration was removed.
    derived = {
        row["series_id"]
        for row in support
        if row.get("combined") and row["variable"] == info["variable"]
        and row["additional_parameters"] == combination_parameters(info)
    }
    if not derived:
        return
    rows = _read_jsonl(settings.product_index)
    dirty = False
    for row in rows:
        if row["series_id"] not in derived:
            continue
        n = {"Day": 10, "Month": 7, "Year": 4}[row["temporal_resolution"]]
        if any(a[:n] <= day[:n] <= b[:n] for day in days for a, b in row["time_ranges"]):
            row["stale"] = True
            dirty = True
    if dirty:
        _write_jsonl_atomically(settings.product_index, rows)
