"""Use the same domain geometry and daily inputs as ingestion when products leave gaps."""

from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from storage.catalog_store import open_catalog
from storage.grid_topology import (
    canonical_grid, canonical_grid_id, carra_coordinates, domain_key, era5_template,
)
from storage.hierarchy import DAILY_SAMPLES, RESOLUTIONS, time_ranges
from storage.ingest_data.combine_data import (
    combination_groups, combine_contributors, daily_contributors,
    regrid_daily_to_target,
)
from storage.ingest_data.incremental import combination_parameters
from storage.ingest_data.product_partitions import dataset_variant_identity
from storage.ingest_data.windows import Window
from storage.query_data.layout import _coarsen_coordinate, _load_grid, _spatial_mask, query_stop
from storage.query_data.query_data import _first_time_label


def is_combined(q, settings):
    config = settings.combined_dataset
    return (q.repository, q.dataset) == (config.get("repository"), config.get("dataset"))


def domain_grid(q, settings):
    """Use the registered full domain across all variables, including before a new variable arrives."""
    config = settings.combined_dataset
    key = domain_key(vars(q))
    if is_combined(q, settings):
        key = config["target_repository"], config["target_dataset"], None
    with open_catalog(settings) as catalog:
        rows = catalog.variables(dataset=None if is_combined(q, settings) else q.dataset)
    for row in rows:
        if domain_key(row) == key or (row.get("combined") and is_combined(q, settings)):
            return _load_grid(settings.grids_dir / f"{row['grid_id']}.nc")
    if key[1] == "era5_single_level":
        grid = canonical_grid(era5_template())
        path = settings.grids_dir / f"{canonical_grid_id(grid)}.nc"
        return _load_grid(path) if path.exists() else grid
    if key[1] == "carra_height":
        return carra_coordinates(key[2])
    if is_combined(q, settings) and len({r["grid_id"] for r in rows}) == 1:
        return _load_grid(settings.grids_dir / f"{rows[0]['grid_id']}.nc")
    return None


def requested_mask(grid, q):
    """Select hierarchy centers on the original grid, including clipped outer cells."""
    factor = q.coarseness_factor
    return _spatial_mask({
        "latitude": _coarsen_coordinate(grid.latitude, factor),
        "longitude": _coarsen_coordinate(grid.longitude, factor, circular=True),
    }, q.region).values


def _block(row, ranges, cadence, unit):
    """Expose an existing statistics tile to the ordinary planner without copying values."""
    ny, nx = row["shape"]
    y, x = row["grid_y_start"], row["grid_x_start"]
    window = dict(grid_y_start=y, grid_x_start=x, grid_y_stop=y+ny, grid_x_stop=x+nx)
    native = row["temporal_resolution"]
    return dict(row, **window, support=True, query_windows=[window],
                dataset_variant_id=dataset_variant_identity(row)[0],
                partition_id=f"support-{row['series_id']}-{row['month']}-{unit}",
                source_temporal_resolution=native, temporal_resolution=unit, cadence=cadence,
                time_ranges=ranges, coarseness_factor=1, required=DAILY_SAMPLES.get(native, 1),
                statistics=["polaris_covered_count", "polaris_min", "polaris_max"])


def retained_blocks(q, settings, index, filters):
    """Reuse complete daily summaries and unfinished native labels before requesting a file."""
    stale = {r.get("series_id") for r in index if r.get("stale")}
    last = (query_stop(q) - pd.Timedelta(seconds=1)).strftime("%Y-%m")
    with open_catalog(settings) as catalog:
        rows = catalog.support(**filters, first=q.time_start.strftime("%Y-%m"), last=last)
    for row in rows:
        if row["series_id"] in stale:
            continue
        native = row["temporal_resolution"]
        cadence = "1D" if native in DAILY_SAMPLES else native
        unit = "Day" if cadence == "1D" else "Source"
        if row.get("combined"):
            days = [stamp for stamp, signature in row["observations"].items() if signature]
        elif native not in DAILY_SAMPLES:
            days = row["observations"]
        else:
            days = row["day_revisions"]
        if days:
            yield _block(row, time_ranges(sorted(days), cadence), cadence, unit)
        if row.get("pending_ranges"):
            block = _block(row, row["pending_ranges"], native, "Source")
            yield dict(block, pending=True, statistics=["polaris_covered_count"])


def source_days(q, settings):
    """Find contributors for the same variable and physical selectors, across all domains."""
    first = _first_time_label(q.time_start, RESOLUTIONS.get(q.time_unit, "1D"))
    stop = query_stop(q)
    with open_catalog(settings) as catalog:
        sources = catalog.support(variable=q.variable, combined=False,
                                  first=first.strftime("%Y-%m"), last=stop.strftime("%Y-%m"))
    rows = (r for r in sources if combination_parameters(r) == q.additional_parameters)
    return {day: inputs for days in combination_groups(rows).values()
            for day, inputs in days.items() if first <= pd.Timestamp(day) < stop}


def contributors(inputs, day, settings, grid, window):
    """Apply ingestion's coverage and remapping rules without publishing during a query."""
    grids = {r["grid_id"]: _load_grid(settings.grids_dir / f"{r['grid_id']}.nc")
             for tiles in inputs.values() for r in tiles}
    def regrid(values, source, target, cache, method):
        with TemporaryDirectory() as tmp:
            return regrid_daily_to_target(values, source, target, Path(tmp), method)

    return daily_contributors(inputs, day, settings, grid, grids, regrid, window)


def local_combined(q, settings, blocks):
    """Rebuild missing Combined days in memory only when two compatible datasets exist."""
    if not settings.combined_dataset.get("enabled") or q.time_unit == "Hour":
        return
    stored = {stamp[:10] for r in blocks if r.get("support")
              for stamp, signature in r["observations"].items() if signature}
    days = {day: inputs for day, inputs in source_days(q, settings).items()
            if day not in stored and len(inputs) >= 2}
    if not days:
        return
    grid = domain_grid(q, settings)
    if grid is None:
        return
    gid = canonical_grid_id(grid)
    yy, xx = np.nonzero(requested_mask(grid, q))
    if not yy.size:
        return
    f = q.coarseness_factor
    y, x = int(yy.min())*f, int(xx.min())*f
    window = Window(y, x, min(grid.sizes["y"], int(yy.max()+1)*f),
                    min(grid.sizes["x"], int(xx.max()+1)*f))
    for day, inputs in days.items():
        semantics = {(r["units"], r["aggregation"]) for tiles in inputs.values() for r in tiles}
        if len(semantics) != 1:
            continue
        units, aggregation = semantics.pop()
        if not units:
            continue
        stats = combine_contributors(contributors(inputs, day, settings, grid, window), day)
        if stats is None:
            continue
        row = dict(repository=q.repository, dataset=q.dataset, variable=q.variable,
                   additional_parameters=q.additional_parameters, aggregation=aggregation, units=units,
                   grid=grid, grid_id=gid, grid_y_start=y, grid_x_start=x,
                   shape=[stats.sizes["y"], stats.sizes["x"]], temporal_resolution="1D",
                   series_id="local", month=day, memory=stats,
                   contributors=stats.attrs.pop("contributors"))
        yield _block(row, [(day, day)], "1D", "Day")
