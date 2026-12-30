"""Execute planned queries from time-partitioned products."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from collections import defaultdict
import json
import math
import operator
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import xarray as xr

from polaris.config import get_settings
from storage.catalog import stable_128_bit_id
from storage.catalog_store import open_catalog
from storage.hierarchy import FREQUENCIES
from storage.ingest_data.publication import store_snapshot
from storage.query_data.layout import open_block, samples_per_period
from storage.query_data.reads import read_points
from storage.query_data.query_data import (
    MatchingBlockGroup,
    Query,
    QueryPlan,
    _plan,
)


@dataclass(frozen=True)
class SourceInfo:
    repository: str
    dataset: str
    variable: str
    additional_parameters: dict[str, Any]
    native_temporal_resolutions: tuple[str, ...]
    native_spatial_resolutions: tuple[Any, ...]
    partition_ids: tuple[str, ...]


@dataclass(frozen=True)
class GroupResult:
    group_id: str
    data: xr.Dataset
    file_path: Path
    source: SourceInfo
    units: str | None
    grid_id: str
    grid_window: tuple[int, int, int, int]
    hit_set: frozenset[tuple[str, datetime]]
    miss_set: frozenset[tuple[str, datetime]]
    warnings: tuple[str, ...]
    contributors: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class QueryResult:
    query_id: str
    function: str
    groups: tuple[GroupResult, ...]
    unmatched_miss_set: frozenset[tuple[str, datetime]]
    warnings: tuple[str, ...]


def _query_id(query: Query) -> str:
    return stable_128_bit_id(asdict(query))


def _group_id(group: MatchingBlockGroup) -> str:
    return stable_128_bit_id(
        {
            "dataset_variant_id": group.dataset_variant_id,
            "variable": group.variable,
            "grid_id": group.grid_id,
        }
    )


def _source_info(
    group: MatchingBlockGroup,
    records: tuple[dict[str, Any], ...],
) -> SourceInfo:
    source_resolutions = tuple(
        dict.fromkeys(
            record.get("source_temporal_resolution") for record in records
        )
    )
    return SourceInfo(
        repository=group.repository,
        dataset=group.dataset,
        variable=group.variable,
        additional_parameters=group.additional_parameters,
        native_temporal_resolutions=source_resolutions,
        native_spatial_resolutions=tuple(dict.fromkeys(
            r["spatial_resolution"] for r in records if r.get("spatial_resolution") is not None
        )),
        partition_ids=tuple(record["partition_id"] for record in records),
    )


def _decorate_result(
    data: xr.Dataset,
    plan: QueryPlan,
    group: MatchingBlockGroup,
    query_id: str,
    group_id: str,
    records: tuple[dict[str, Any], ...],
) -> xr.Dataset:
    result = data.copy()
    result.attrs.update(
        {
            "query_id": query_id,
            "group_id": group_id,
            "function": plan.query.function,
            "repository": group.repository,
            "dataset": group.dataset,
            "variable": group.variable,
            "additional_parameters": json.dumps(
                group.additional_parameters, sort_keys=True
            ),
            "coarseness_factor": plan.requested_data_grid.coarseness_factor,
            "time_unit": plan.requested_data_grid.time_unit,
            "aggregation_method": plan.query.aggregation_method,
            "grid_id": group.grid_id,
            "grid_window": json.dumps(group.grid_window),
            "partition_ids": json.dumps(
                [record["partition_id"] for record in records]
            ),
        }
    )
    return result


def _write_result(data: xr.Dataset, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".partial")
    try:
        data.to_netcdf(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


OPERATIONS = {
    "lt": operator.lt, "le": operator.le, "eq": operator.eq,
    "ne": operator.ne, "ge": operator.ge, "gt": operator.gt,
}

# Area weighting and reduction order can move an equal mean a few ulps.
FILTER_RTOL = 64 * np.finfo(float).eps


def _filter_values(query, values):
    """Compare computed sums and means at the same precision as predicate pruning."""
    threshold = query.filter_value
    if query.aggregation_method in ("mean", "sum"):
        equal = np.isclose(values, threshold, rtol=FILTER_RTOL, atol=0)
        values = np.where(equal, threshold, values)
    return np.isfinite(values) & OPERATIONS[query.predicate](values, threshold)


def _batches(cells, maximum=1_000_000):
    """Bound temporary point and weight arrays while keeping each contiguous run intact."""
    start = size = 0
    for i, cell in enumerate(cells):
        if size and size + cell.length > maximum:
            yield cells[start:i]
            start, size = i, 0
        size += cell.length
    if size:
        yield cells[start:]


def _reduce_runs(data, cells, row, variable, layout, method, options):
    """Gather paired coordinates and reduce each run using its sufficient statistics."""
    labels = data.get_index("timestamp").get_indexer([c.stamp for c in cells])
    if np.any(labels < 0):
        raise ValueError("The product time runs disagree with the stored labels")
    lengths = np.array([c.length for c in cells])
    offsets = np.cumsum(lengths) - lengths
    positions = np.arange(lengths.sum()) + np.repeat(labels - offsets, lengths)
    y = np.repeat([c.y for c in cells], lengths)
    x = np.repeat([c.x for c in cells], lengths)

    def read(name):
        return read_points(data[name], (positions, y, x), options)

    if method == "bounds":
        first, second = read("polaris_min"), read("polaris_max")
    elif variable in data:
        values = read(variable)
        if row["aggregation"] == "average" and method not in ("min", "max"):
            factor = int(row["coarseness_factor"])
            area = layout.grid.cell_area.values
            if factor != layout.factor:
                area = layout.native_area
            weights = area[y + row["grid_y_start"] // factor, x + row["grid_x_start"] // factor]
        else:
            weights = np.ones(len(y))
        second = np.where(np.isnan(values), 0, weights)
        first = values if method in ("min", "max") else np.where(second, values * second, 0)
    elif method in ("min", "max"):
        first = read(f"polaris_{method}")
        second = (~np.isnan(first)).astype(float)
    elif row["aggregation"] == "average" and row.get("support"):
        area = layout.native_area[y + row["grid_y_start"], x + row["grid_x_start"]]
        first, second = read("polaris_sum") * area, read("polaris_count") * area
    elif row["aggregation"] == "average":
        first, second = read("polaris_weighted_sum"), read("polaris_weight_sum")
    else:
        first, second = read("polaris_sum"), read("polaris_count")
    if len(positions) != len(cells):
        reducer = {"min": np.fmin, "max": np.fmax}.get(method, np.add)
        first = reducer.reduceat(first, offsets)
        second = np.add.reduceat(second, offsets)
    return zip(cells, zip(first, second))


def _read_cells(refs, group, settings, layout, method):
    """Gather selected positions in batches, reading only the necessary fields."""
    by_file = defaultdict(set)
    for ref in refs:
        by_file[ref.block].add(ref)
    result = {}
    for i, cells in by_file.items():
        cells = sorted(cells, key=lambda c: (c.stamp, c.y, c.x))
        row = group.blocks[i]
        with open_block(settings.products_dir.parent, row) as data:
            options = settings.access.get("netcdf_reads", {})
            for batch in _batches(cells):
                result.update(_reduce_runs(data, batch, row, group.variable, layout, method, options))
    return result


def _output_key(query, target):
    y, x, stamp = target
    if query.function in ("timeseries", "find-time"):
        return stamp
    if query.function in ("heatmap", "find-area"):
        return y, x
    return target


def complete_guards(query, layout):
    """Use bounds only for outputs where every contributing selection has a guard."""
    if not layout.guards:
        return {}
    guards = defaultdict(set)
    for sel in layout.selections:
        guards[_output_key(query, sel.target)].add(layout.guards.get(sel.target))
    return {k: refs for k, refs in guards.items() if None not in refs}


def _prune(query, group, settings, layout):
    """Reject an entire output only if all contributions prove the predicate impossible."""
    if not layout.guards:
        return set(), set()
    complete = complete_guards(query, layout)
    bounds = _read_cells((r for refs in complete.values() for r in refs),
                         group, settings, layout, "bounds")
    rejected = set()
    for key, refs in complete.items():
        valid = [(a, b) for a, b in map(bounds.get, refs) if not np.isnan(a + b)]
        if not valid:
            rejected.add(key)
            continue
        lo = min(a for a, b in valid)
        hi = max(b for a, b in valid)
        value = query.filter_value
        if query.aggregation_method == "mean":
            # Leave borderline decisions to the final numerical comparison.
            if any(math.isclose(v, value, rel_tol=FILTER_RTOL) for v in (lo, hi)):
                continue
        possible = {
            "lt": lo < value, "le": lo <= value, "gt": hi > value, "ge": hi >= value,
            "eq": lo <= value <= hi, "ne": lo != value or hi != value,
        }
        if not possible[query.predicate]:
            rejected.add(key)
    return rejected, {r.block for r in bounds}


def _estimate_weight(layout, row, target, ref, observed):
    """Project the parent's valid area-time fraction onto the requested cell."""
    y, x, stamp = target
    f = row["coarseness_factor"]
    a, b = y // f * f, x // f * f
    parent = layout.native_area[a:a+f, b:b+f].sum()
    area = layout.grid.cell_area.values[y//layout.factor, x//layout.factor]
    expected = parent * samples_per_period(ref.stamp, layout.native, row["cadence"], layout.anchor)
    return observed / expected * area * samples_per_period(stamp, layout.native, layout.cadence, layout.anchor)


def _compute_result(query, group, settings, layout):
    """Resample source contributions first, then apply the requested query operation."""
    rejected, used = _prune(query, group, settings, layout)
    selections = [sel for sel in layout.selections if _output_key(query, sel.target) not in rejected]
    raw = query.function == "get-data"
    aggregation = group.blocks[0]["aggregation"]
    native_cells = layout.factor == 1 and layout.cadence == layout.native
    method = query.aggregation_method
    if raw:
        method = "sum" if aggregation == "accumulated" else "mean"
    reads = _read_cells((ref for sel in selections for ref in sel.inputs),
                        group, settings, layout, method)
    used.update(r.block for r in reads)
    series = query.function in ("timeseries", "find-time")
    ys, xs = (sorted({p[i] for p in layout.positions}) for i in (0, 1))
    ti = {t: i for i, t in enumerate(layout.times)}
    yi, xi = ({v: i for i, v in enumerate(axis)} for axis in (ys, xs))
    dims, coords, shape = [], {}, []
    if series or raw:
        dims.append("timestamp")
        shape.append(len(ti))
        coords["timestamp"] = list(layout.times)
    if not series:
        grid = layout.grid.isel(y=np.array(ys)//layout.factor, x=np.array(xs)//layout.factor)
        grid = grid.rename(y="grid_y", x="grid_x").assign_coords(grid_y=ys, grid_x=xs)
        coords.update(grid.coords)
        dims.extend(["grid_y", "grid_x"])
        shape.extend((len(ys), len(xs)))
    numerator = np.zeros(shape)
    weight = np.zeros(shape)
    coverage = np.zeros(shape)
    estimated = np.zeros(shape, dtype=np.uint8)
    for sel in selections:
        y, x, stamp = sel.target
        index = ((ti[stamp],) if series or raw else ()) + (() if series else (yi[y], xi[x]))
        ref = sel.inputs[0]
        if sel.estimate is not None:
            estimated[index] = 1
        else:
            coverage[index] += sel.size * ref.count / ref.expected
        values = [(a, b) for a, b in map(reads.get, sel.inputs) if b > 0]
        if not values:
            continue
        if method in ("min", "max"):
            reduce = min if method == "min" else max
            number = reduce(a for a, b in values)
            if weight[index]:
                number = reduce(number, numerator[index])
            numerator[index], weight[index] = number, 1
            continue
        total = sum(a for a, b in values)
        divisor = sum(b for a, b in values)
        if aggregation == "average":
            if method == "sum" and not raw:
                if native_cells and not series and sel.estimate is None:
                    total /= layout.native_area[y, x]
                else:
                    total /= divisor
                divisor = 1
            elif sel.estimate is not None:
                total = total / divisor
                divisor = _estimate_weight(layout, group.blocks[ref.block], sel.target, ref, divisor)
                total *= divisor
        else:
            total *= sel.estimate if sel.estimate is not None else 1
            if not native_cells or sel.estimate is not None:
                divisor = 1
        numerator[index] += total
        weight[index] += divisor
    divide = method == "mean"
    result = np.divide(numerator, weight if divide else 1, out=np.full(shape, np.nan), where=weight > 0)
    count = 1 if raw else len(layout.positions) if series else len(layout.times)
    data = xr.Dataset({query.variable: (dims, result),
                       "spatial_coverage_percent": (dims, coverage * 100 / count)}, coords=coords)
    if estimated.any():
        data["estimated"] = (dims, estimated)
    if group.blocks[0].get("units"):
        data[query.variable].attrs["units"] = group.blocks[0]["units"]
    if "crs" in data.coords:
        data[query.variable].attrs["grid_mapping"] = "crs"
    if query.function.startswith("find-"):
        valid = _filter_values(query, result)
        if series:
            data = data.isel(timestamp=valid)
        else:
            y, x = np.nonzero(valid)
            data = data.isel(grid_y=xr.DataArray(y, dims="cell"), grid_x=xr.DataArray(x, dims="cell"))
        data.attrs.update(predicate=query.predicate, filter_value=query.filter_value)
    return data, tuple(group.blocks[i] for i in sorted(used))


def execute_query(query, settings=None, output_dir=None, *, approximate=False):
    """Read one consistent snapshot and never initiate transfers from the executor."""
    settings = settings or get_settings()
    with store_snapshot(settings):
        plan = _plan(query, settings, approximate=approximate)
        return execute_plan(plan, settings, output_dir)


def _contributors(group, layout, settings):
    """Attribute combined values to the source datasets for the selected days."""
    config = settings.combined_dataset
    if (group.repository, group.dataset) != (config.get("repository"), config.get("dataset")):
        return ()
    sources = set()
    months = defaultdict(set)
    runs = {(ref.block, ref.stamp, ref.length) for sel in layout.selections for ref in sel.inputs}
    for block, stamp, length in runs:
        row = group.blocks[block]
        if "contributors" in row:
            sources.update(row["contributors"])
            continue
        stop = stamp + length * pd.tseries.frequencies.to_offset(FREQUENCIES[row["cadence"]])
        for date in pd.date_range(stamp, stop, inclusive="left"):
            day = date.date().isoformat()
            months[row["series_id"], day[:7]].add(day)
    if months:
        with open_catalog(settings) as catalog:
            for (series, month), days in months.items():
                by_day = catalog.contributors(series, month)
                for day in days:
                    sources.update(tuple(pair) for pair in by_day.get(day, ()))
    return tuple(sorted(sources))


def execute_plan(plan, settings, output_dir=None):
    """Materialize a refined plan while the caller holds a store snapshot."""
    query_id = _query_id(plan.query)
    output_dir = Path(output_dir or settings._query_results)
    results = []
    for coverage in plan.coverage.groups:
        group = coverage.group
        if not coverage.layout.selections:
            continue
        data, records = _compute_result(plan.query, group, settings, coverage.layout)
        group_id = _group_id(group)
        data = _decorate_result(data, plan, group, query_id, group_id, records)
        path = output_dir / query_id / plan.query.function / f"{group_id}.nc"
        _write_result(data, path)
        results.append(GroupResult(
            group_id, data, path, _source_info(group, records),
            data[plan.query.variable].attrs.get("units"), group.grid_id, group.grid_window,
            coverage.hit_set, coverage.miss_set, coverage.warnings,
            _contributors(group, coverage.layout, settings),
        ))
    return QueryResult(query_id, plan.query.function, tuple(results),
                       plan.coverage.unmatched_miss_set, plan.coverage.warnings)
