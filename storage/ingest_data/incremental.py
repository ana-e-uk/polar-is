"""Build independent products and monthly continuation support on fixed source tiles."""

from collections import defaultdict
from contextlib import ExitStack

import numpy as np
import pandas as pd
import xarray as xr

from storage import hierarchy
from storage.bucket_lookup import ensure_bucket_lookup
from storage.catalog import canonical_parameters, stable_128_bit_id
from storage.catalog_store import open_catalog
from storage.grid_topology import (
    CARRA_DOMAINS,
    add_rectilinear_bounds,
    canonical_grid,
    era5_template,
    ensure_grid_catalog,
)
from storage.hierarchy import (
    DAILY_SAMPLES,
    FIXED_STEPS,
    FREQUENCIES,
    complete_period_labels,
    normalize_temporal_resolution,
    product_policy,
    reduce_statistics,
    samples,
    spatial_statistics,
    time_ranges,
)
from storage.ingest_data.product_partitions import (
    dataset_variant_identity,
    register_variable,
    write_netcdf,
    write_product_partitions,
)
from storage.ingest_data.publication import store_path
from storage.ingest_data.windows import Window, bucket_parts


def resolve_grid(native, record):
    """Validate the crop against its full template and resolve native index offsets."""
    if record.get("dataset") == "era5_single_level":
        template = era5_template()
    elif record.get("grid_template"):
        with xr.open_dataset(record["grid_template"]) as opened:
            template = opened.load()
    else:
        template = native
    if record.get("dataset") in ("carra_height", "carra_single_level", "carra_pressure_level"):
        domain = record["additional_parameters"]["region"]
        if (template.sizes["y"], template.sizes["x"]) != CARRA_DOMAINS[domain][:2]:
            raise ValueError("CARRA requires a complete regional grid or grid_template")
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
        record[f"grid_{dim}_start"] = offset
        offsets[dim] = slice(offset, end)
    window = grid.isel(offsets)
    for axis in ("latitude", "longitude"):
        if not np.allclose(window[axis], native[axis], rtol=0, atol=1e-6):
            raise ValueError("Crop does not match its canonical grid")
    return template, grid


def grid_window(native, record, settings, catalog=None):
    """Register the full grid and locate the crop without rounding its boundaries."""
    template, grid = resolve_grid(native, record)
    asset = ensure_grid_catalog(template, record.get("grid_type"), settings=settings, catalog=catalog)
    ensure_bucket_lookup(asset, grid, settings=settings)
    record.update(
        grid_id=asset.grid_id,
        grid_type=asset.grid_type,
        shape=[native.sizes["y"], native.sizes["x"]],
    )
    return xr.DataArray(grid.cell_area.data, dims=("y", "x"))


def source_identity(record):
    """Identify a fixed source tile independently of incoming crop boundaries."""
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
    """Validate aligned labels and return their offset in seconds from the cadence boundary."""
    if not len(index) or not index.is_monotonic_increasing or not index.is_unique:
        raise ValueError("Expected nonempty, strictly increasing unique timestamps")
    if index.hasnans or any(index.microsecond) or any(index.nanosecond):
        raise ValueError("Expected timestamps at whole second precision")
    if cadence in ("1MS", "1YS"):
        valid = index.is_month_start if cadence == "1MS" else index.is_year_start
        if not valid.all() or not (index == index.normalize()).all():
            raise ValueError(f"Expected aligned {cadence} timestamps")
        return 0
    seconds = int(FIXED_STEPS[cadence].total_seconds())
    phases = {int(t.timestamp()) % seconds for t in index}
    if len(phases) != 1:
        raise ValueError(f"Timestamp alignment differs from declared {cadence}")
    return phases.pop()


def combination_parameters(record):
    """Keep physical selectors while allowing domains of one variable to overlap."""
    return {
        k: v
        for k, v in canonical_parameters(record.get("additional_parameters", {})).items()
        if k not in ("region", "domain")
    }


def invalidate_combined(info, days, catalog):
    """Mark dependent products without running a combination or importing xESMF."""
    if info["temporal_resolution"] not in DAILY_SAMPLES:
        return
    parameters = combination_parameters(info)
    catalog.queue_combination(info, parameters, days)
    # Invalidate stored dependencies even if combination is currently disabled
    # or its configuration was removed.
    support = catalog.support(variable=info["variable"], combined=True,
                              first=min(days)[:7], last=max(days)[:7])
    derived = set()
    for row in support:
        if row["additional_parameters"] != parameters:
            continue
        derived.add(row["series_id"])
        changed = False
        for stamp in row["observations"]:
            if stamp[:10] in days and row["observations"][stamp]:
                row["observations"][stamp] = None
                changed = True
        if changed:
            catalog.save_support(row)
    for series in derived:
        for row in catalog.products(series=series, start=min(days), stop=max(days) + "T23:59:59"):
            n = {"Day": 10, "Month": 7, "Year": 4}[row["temporal_resolution"]]
            if any(a[:n] <= day[:n] <= b[:n] for day in days for a, b in row["time_ranges"]):
                catalog.mark_stale(row["partition_id"])


def _save_month(stats, row, settings):
    """Save monthly support and index its acquired labels separately from valid values."""
    path = store_path(settings, row["relative_path"], required=False)
    stats.timestamp.encoding.clear()
    write_netcdf(stats, path)
    if "pending_time" in stats:
        row["pending_ranges"] = time_ranges(stats.pending_time.values, row["temporal_resolution"])
    else:
        row.pop("pending_ranges", None)
    row["size_bytes"] = path.stat().st_size
    row["revision"] = stable_128_bit_id(row.get("day_revisions", row["observations"]))
    row["time_ranges"] = time_ranges(sorted(row["observations"]), row["temporal_resolution"])


def _complete_days(row, data):
    """Expose daily statistics only where all expected timestamps were acquired."""
    if row.get("combined"):
        return data
    required = DAILY_SAMPLES.get(row["temporal_resolution"], 1)
    complete = data.acquired == required
    result = data[["polaris_sum", "polaris_count", "polaris_min", "polaris_max"]]
    return result.assign(polaris_covered_count=complete.astype("uint8"))


def _mask_incomplete(stats):
    """Exclude incomplete native cells from both the numerator and denominator."""
    covered = stats.polaris_covered_count > 0
    for name in ("polaris_sum", "polaris_count", "source_count"):
        if name in stats:
            stats[name] = stats[name].where(covered, 0)
    for name in ("polaris_min", "polaris_max"):
        stats[name] = stats[name].where(covered)
    return stats


def publish(stats, area, record, level, settings, catalog):
    """Reduce each aligned tile directly from its native cells before writing."""
    if record.get("combined"):
        tiles = bucket_parts(record, record["shape"], settings)
    else:
        tile = Window.of(record)
        tiles = [(tile, tile)]
    written = []
    for tile, _ in tiles:
        y, x = tile.slices(Window.of(record))
        product = spatial_statistics(
            stats.isel(y=y, x=x), area.isel(y=y, x=x), record["aggregation"],
            level.coarseness_factor,
        )
        written.extend(write_product_partitions(product, tile.apply(record), level, settings, catalog))
    return written


def publish_calendar(record, rows, months, area, settings, catalog, fresh=None):
    """Build calendar candidates from complete time sequences on each source cell."""
    native = record["temporal_resolution"]
    base = "1D" if native in DAILY_SAMPLES else native
    levels = product_policy(record, native, settings)
    written = []
    for unit in ("Day", "Month", "Year"):
        targets = [level for level in levels if level.time_unit == unit]
        if not targets:
            continue
        resolution = targets[0].resolution(native)
        for period in sorted({m if unit == "Day" else m[:4] for m in months}):
            with ExitStack() as stack:
                arrays = []
                for row in rows:
                    if row["series_id"] != record["series_id"] or not row["month"].startswith(
                        period
                    ):
                        continue
                    path = store_path(settings, row["relative_path"])
                    data = stack.enter_context(xr.open_dataset(path, chunks={}))
                    days = _complete_days(row, data)
                    if fresh and row["month"] in fresh:
                        # Use a complete new day when promoting a spatial estimate.
                        # Existing complete products are protected by the cell merge.
                        recent = fresh[row["month"]].reindex(timestamp=days.timestamp)
                        days = xr.where(recent.polaris_covered_count == 1, recent, days)
                    arrays.append(days)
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
                stats = _mask_incomplete(stats)
                for level in targets:
                    written.extend(publish(stats, area, record, level, settings, catalog))
    return written


def _overlay(pieces, shape):
    """Resolve all shards in manifest order before deriving any hierarchy cell."""
    indexes = [field.get_index("timestamp") for _, field in pieces]
    stamps = indexes[0].append(indexes[1:]).unique().sort_values()
    values = np.full((len(stamps), *shape), np.nan)
    present = np.zeros(values.shape, dtype=bool)
    for (y, x), field in pieces:
        times = stamps.get_indexer(field.get_index("timestamp"))
        values[times, y, x] = field.values
        present[times, y, x] = True
    return xr.Dataset(
        {
            "value": (("timestamp", "y", "x"), values),
            "present": (("timestamp", "y", "x"), present),
        },
        coords={"timestamp": stamps},
    )


def _with_retained_cells(chunk, info, settings, catalog):
    """Include earlier native positions when creating a missing spatial estimate."""
    if chunk.present.values.all():
        return chunk
    stamps = chunk.get_index("timestamp")
    result = chunk.copy(deep=True)
    for row in catalog.products(series=info["series_id"], level=("Source", 1),
                                start=stamps[0].isoformat(),
                                stop=(stamps[-1] + pd.Timedelta(seconds=1)).isoformat()):
        y, x = (
            slice(row[f"grid_{d}_start"] - info[f"grid_{d}_start"],
                  row[f"grid_{d}_stop"] - info[f"grid_{d}_start"])
            for d in ("y", "x")
        )
        with xr.open_dataset(store_path(settings, row["relative_path"])) as old:
            common = stamps.intersection(old.get_index("timestamp"))
            if common.empty:
                continue
            old = old.sel(timestamp=common)
            region = np.s_[stamps.get_indexer(common), y, x]
            fill = ~result.present.values[region]
            if "polaris_covered_count" in old:
                fill &= old.polaris_covered_count.values > 0
            result.value.values[region] = np.where(
                fill, old[info["variable"]].values, result.value.values[region]
            )
            result.present.values[region] |= fill
    return result


def _publish_native_levels(chunk, info, levels, area, settings, catalog, current_year):
    """Keep requested native labels and their exact spatial acquisition mask."""
    written = []
    stats = None
    for level in levels:
        if level.time_unit != "Source":
            continue
        if level.coarseness_factor == 1:
            # Rollover limits new coverage. Retained peers still accept corrections.
            year = chunk.get_index("timestamp")[0].year
            restricted = bool(level.years) and year not in level.resolved_years(current_year)
            data = chunk.value.to_dataset(name=info["variable"])
            data["polaris_covered_count"] = chunk.present.astype("uint8")
            written.extend(write_product_partitions(data, info, level, settings, catalog, existing_only=restricted))
        else:
            if stats is None:
                source = _with_retained_cells(chunk, info, settings, catalog)
                stats = samples(source.value, source.present)
            written.extend(publish(stats, area, info, level, settings, catalog))
    return written


def _complete_intervals(chunk, cadence, target):
    """Reduce only cells containing every timestamp in a UTC hour or day."""
    frequency = FREQUENCIES[target]
    stats = reduce_statistics(samples(chunk.value, chunk.present), frequency=frequency)
    required = FIXED_STEPS[target] // FIXED_STEPS[cadence]
    complete = chunk.present.resample(timestamp=frequency).sum() == required
    return _mask_incomplete(stats.assign(polaris_covered_count=complete.astype("uint8")))


def _publish_hours(chunk, row, targets, area, settings, catalog):
    """Finish subhourly rollups using pending samples before daily support discards them."""
    if row.get("pending_ranges"):
        with xr.open_dataset(store_path(settings, row["relative_path"])) as old:
            prior = old.pending_value.rename(pending_time="timestamp")
            mask = old.pending_present.rename(pending_time="timestamp")
            stamps = prior.get_index("timestamp").union(chunk.get_index("timestamp"))
            chunk = chunk.reindex(timestamp=stamps, fill_value={"present": False, "value": np.nan})
            chunk["value"] = chunk.value.where(chunk.present, prior.reindex(timestamp=stamps))
            chunk["present"] = chunk.present | mask.reindex(timestamp=stamps, fill_value=False)
            chunk.load()
    stats = _complete_intervals(chunk, row["temporal_resolution"], "1H")
    return [part for level in targets for part in publish(stats, area, row, level, settings, catalog)]


def _daily_stats(values, present):
    """Summarize a day while counting acquired NaNs separately from valid samples."""
    return {
        "acquired": present.sum(axis=0, dtype=np.uint8),
        "polaris_count": (~np.isnan(values)).sum(axis=0, dtype=np.int32),
        "polaris_sum": np.nansum(values, axis=0),
        "polaris_min": np.fmin.reduce(values, axis=0),
        "polaris_max": np.fmax.reduce(values, axis=0),
    }


def _support_fields(old, dates, row):
    """Extend the monthly arrays without resetting previously acquired cells."""
    shape = (len(dates), *row["shape"])
    fields = {
        "acquired": np.zeros(shape, dtype=np.uint8),
        "polaris_count": np.zeros(shape, dtype=np.int32),
        "polaris_sum": np.zeros(shape),
        "polaris_min": np.full(shape, np.nan),
        "polaris_max": np.full(shape, np.nan),
    }
    if old:
        positions = dates.get_indexer(old.get_index("timestamp"))
        for name in fields:
            fields[name][positions] = old[name].values
    return fields


def _day_samples(chunk, old, day, frozen):
    """Overlay the incoming labels onto unfinished positions for this day."""
    stamps = chunk.get_index("timestamp")
    pending = old.indexes.get("pending_time", pd.DatetimeIndex([]))
    previous = pending.normalize() == day
    current = stamps.normalize() == day
    prior, incoming = pending[previous], stamps[current]
    labels = prior.union(incoming)
    values = np.full((len(labels), *frozen.shape), np.nan)
    present = np.zeros(values.shape, dtype=bool)
    if len(prior):
        indices = labels.get_indexer(prior)
        values[indices] = old.pending_value.values[previous]
        present[indices] = old.pending_present.values[previous]
    if len(incoming):
        indices = labels.get_indexer(incoming)
        mask = chunk.present.values[current] & ~frozen
        values[indices] = np.where(mask, chunk.value.values[current], values[indices])
        present[indices] |= mask
    return labels, values, present


def _support_dataset(fields, dates, unfinished):
    """Keep individual samples only for cells still missing timestamps."""
    result = xr.Dataset(
        {name: (("timestamp", "y", "x"), field) for name, field in fields.items()},
        coords={"timestamp": dates},
    )
    if unfinished:
        times, values, masks = zip(*unfinished, strict=True)
        result = result.assign_coords(pending_time=np.concatenate(times))
        result["pending_value"] = (("pending_time", "y", "x"), np.concatenate(values))
        result["pending_present"] = (("pending_time", "y", "x"), np.concatenate(masks))
    return result


def _update_support(chunk, row, settings):
    """Return revised days, an empty set for pending-only changes, or None for a replay."""
    path = store_path(settings, row["relative_path"], required="revision" in row)
    required = DAILY_SAMPLES.get(row["temporal_resolution"], 1)
    old = xr.load_dataset(path) if path.exists() else xr.Dataset()
    stamps = chunk.get_index("timestamp")
    # Weekly observations keep their provider label, including its time of day.
    days = stamps.normalize() if row["temporal_resolution"] in DAILY_SAMPLES else stamps
    dates = days.unique().union(old.indexes.get("timestamp", pd.DatetimeIndex([])))
    fields = _support_fields(old, dates, row)
    unfinished = []
    changed = set()
    for i, day in enumerate(dates):
        # Direct daily, monthly and yearly observations can replace a peer.
        frozen = (required > 1) & (fields["acquired"][i] == required)
        labels, values, present = _day_samples(chunk, old, day.normalize(), frozen)
        update = present.any(axis=0)
        if not update.any():
            continue
        summary = _daily_stats(values, present)
        for name, field in fields.items():
            replacement = summary[name][update]
            if not np.array_equal(field[i][update], replacement, equal_nan=True):
                changed.add(day.strftime("%Y-%m-%d"))
                field[i][update] = replacement
        present[:, summary["acquired"] == required] = False
        keep = present.any(axis=(1, 2))
        if keep.any():
            pending = np.where(present[keep], values[keep], np.nan)
            unfinished.append((labels[keep], pending, present[keep]))
    result = _support_dataset(fields, dates, unfinished)
    if not changed and result.equals(old):
        return None
    row["observations"] = sorted(set(row["observations"]).union(t.isoformat() for t in stamps))
    revisions = row["day_revisions"]
    for day in changed:
        revisions[day] = revisions.get(day, 0) + 1
    _save_month(result, row, settings)
    return changed


def _source_tiles(record, native, settings, catalog):
    """Map an arbitrary crop to stable series anchored on the original source grid."""
    cadence = normalize_temporal_resolution(record["temporal_resolution"])
    variable = record["variable"]
    values = native[variable].transpose("timestamp", "y", "x")
    info = {k: record[k] for k in ("repository", "dataset", "variable", "aggregation", "levels")}
    info.update(
        additional_parameters=dataset_variant_identity(record)[1],
        temporal_resolution=cadence,
        spatial_resolution=record.get("spatial_resolution"),
        units=values.attrs.get("units"),
        phase_seconds=check_cadence(values.get_index("timestamp"), cadence),
    )
    for key in ("grid_y_start", "grid_x_start", "grid_template", "grid_type"):
        if key in record:
            info[key] = record[key]
    area = grid_window(native, info, settings, catalog)
    info["levels"] = register_variable(info, settings, catalog)
    info.pop("grid_template", None)
    crop = Window.of(info)
    for window, overlap in bucket_parts(info, area.shape, settings):
        tile = window.apply(info)
        tile["series_id"] = source_identity(tile)
        y, x = overlap.slices(crop)
        tile_area = area[window.y:window.bottom, window.x:window.right]
        yield tile, tile_area, overlap.slices(window), values.isel(y=y, x=x)


def ingest_batch(records, settings):
    """Collect all intersecting shards before publishing each tile and month once."""
    current_year = hierarchy.current_utc_year()
    tiles = {}
    with open_catalog(settings, write=True) as catalog, ExitStack() as stack:
        for record in records:
            data = stack.enter_context(xr.open_dataset(record["file_path"], cache=False))
            for info, area, slices, values in _source_tiles(record, data, settings, catalog):
                _, _, months = tiles.setdefault(
                    info["series_id"], (info, area, defaultdict(list))
                )
                labels = values.get_index("timestamp").strftime("%Y-%m")
                for month in labels.unique():
                    months[month].append((slices, values.isel(timestamp=labels == month)))
        written = []
        fields = {}
        for info, area, months in tiles.values():
            variant = dataset_variant_identity(info)[0]
            key = variant, info["variable"]
            if key not in fields:
                info["levels"] = catalog.policy(*key)["levels"]
                fields[key] = info, set()
            field, days = fields[key]
            info["levels"] = field["levels"]
            parts, changed = _ingest_tile(info, area, months, variant, settings, catalog, current_year)
            written.extend(parts)
            days.update(changed)
        # One daily combination spans all tiles of the contributing field.
        for field, days in fields.values():
            if days:
                invalidate_combined(field, days, catalog)
    return written


def _ingest_tile(info, area, months, variant, settings, catalog, current_year):
    """Update native peers and derive missing calendar cells only for affected periods."""
    series = info["series_id"]
    levels = product_policy(info, info["temporal_resolution"], settings)
    hourly = [level for level in levels if level.time_unit == "Hour"]
    written = []
    changed = set()
    applied = catalog.applied_levels(series)
    # Backfill newly requested calendar levels. Otherwise only the affected
    # months (or their full years for calendar products) can contribute.
    backfill = applied is not None and any(
        level.time_unit in ("Day", "Month", "Year") and level.to_dict() not in applied
        for level in levels
    )
    first, last = min(months), max(months)
    if any(level.time_unit in ("Month", "Year") for level in levels):
        first, last = first[:4] + "-01", last[:4] + "-12"
    rows = catalog.support(series=series, first=None if backfill else first,
                           last=None if backfill else last)
    if applied != info["levels"]:
        catalog.save_series(variant, info)
    indexed = {r["month"]: r for r in rows}
    rebuild = set(indexed) if backfill else set()
    fresh = {}
    for month, pieces in sorted(months.items()):
        row = indexed.get(month)
        if row is None:
            row = dict(
                info,
                month=month,
                observations=[],
                day_revisions={},
                shared_extrema=True,
                relative_path=f"support/{series}/{month}.nc",
            )
            rows.append(row)
        chunk = _overlay(pieces, info["shape"])
        prior_days = set(row["day_revisions"])
        peers = _publish_native_levels(chunk, info, levels, area, settings, catalog, current_year)
        if hourly:
            peers.extend(_publish_hours(chunk, row, hourly, area, settings, catalog))
        written.extend(peers)
        updated = _update_support(chunk, row, settings)
        if updated is None and not peers:
            continue
        changed.update(updated or ())
        # Independent levels remain usable. Only cross-level predicate pruning
        # needs evidence that the parent extrema still bound the finer values.
        incoming = {t.strftime("%Y-%m-%d") for t in chunk.get_index("timestamp")}
        if prior_days & incoming:
            row["shared_extrema"] = False
            required = DAILY_SAMPLES.get(info["temporal_resolution"], 1)
            if required > 1 and updated and any(level.coarseness_factor > 1 for level in levels):
                fresh[month] = _complete_intervals(chunk, info["temporal_resolution"], "1D")
        catalog.save_support(row)
    rebuild.update(day[:7] for day in changed)
    if rebuild:
        written.extend(publish_calendar(info, rows, rebuild, area, settings, catalog, fresh))
    return written, changed
