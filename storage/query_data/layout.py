"""Choose disjoint product cells on original source indices and calendar labels."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd
import xarray as xr

from storage.hierarchy import FIXED_STEPS, FREQUENCIES, ORDER, RESOLUTIONS, expected_samples
from storage.query_data.query_data import BoundingBox, BlockGroupCoverage


samples_per_period = lru_cache(maxsize=2048)(expected_samples)


def _coarsen_coordinate(
    coordinate: xr.DataArray,
    factor: int,
    *,
    circular: bool = False,
) -> xr.DataArray:
    if factor == 1:
        return coordinate
    windows = {
        dimension: factor
        for dimension in ("y", "x")
        if dimension in coordinate.dims
    }
    if circular:
        radians = np.deg2rad(coordinate)
        sine = np.sin(radians).coarsen(windows, boundary="pad").mean()
        cosine = np.cos(radians).coarsen(windows, boundary="pad").mean()
        result = np.rad2deg(np.arctan2(sine, cosine)) % 360
    else:
        result = coordinate.coarsen(windows, boundary="pad").mean()
    result.attrs = coordinate.attrs.copy()
    return result


def _product_grid(grid: xr.Dataset, factor: int) -> xr.Dataset:
    latitude = _coarsen_coordinate(grid["latitude"], factor)
    longitude = _coarsen_coordinate(
        grid["longitude"], factor, circular=True
    )
    result = xr.Dataset(coords={"latitude": latitude, "longitude": longitude})
    result["cell_area"] = grid["cell_area"].coarsen(
        {"y": factor, "x": factor}, boundary="pad"
    ).sum()
    for name in ("projection_x", "projection_y"):
        if name in grid.coords:
            result = result.assign_coords(
                {name: _coarsen_coordinate(grid[name], factor)}
            )
    if "crs" in grid:
        result = result.assign_coords(crs=grid["crs"])
    return result


def _spatial_mask(data: xr.Dataset, region: BoundingBox) -> xr.DataArray:
    latitude, longitude = xr.broadcast(data["latitude"], data["longitude"])
    latitude = latitude.transpose("y", "x")
    longitude = (longitude % 360).transpose("y", "x")
    # Circular means can differ from an inclusive endpoint by a few ulps.
    eps = 1e-10
    latitude_mask = (latitude >= region.south-eps) & (latitude <= region.north+eps)
    if region.west < region.east:
        longitude_mask = (longitude >= region.west-eps) & (longitude <= region.east+eps)
    elif region.west > region.east:
        longitude_mask = (longitude >= region.west-eps) | (longitude <= region.east+eps)
    else:
        longitude_mask = xr.ones_like(longitude, dtype=bool)
    return latitude_mask & longitude_mask


@lru_cache(maxsize=16)
def _cached_grid(path: str, modified_ns: int) -> xr.Dataset:
    """Load one immutable canonical grid once per process and file version."""
    del modified_ns
    with xr.open_dataset(path) as opened:
        return opened.load()


def _load_grid(path: Path) -> xr.Dataset:
    return _cached_grid(str(path), path.stat().st_mtime_ns)


@lru_cache(maxsize=8192)
def period(t, cadence):
    """Locate the calendar interval containing a native timestamp."""
    if cadence == "1YS":
        return pd.Timestamp(t.year, 1, 1)
    if cadence == "1MS":
        return pd.Timestamp(t.year, t.month, 1)
    return t.floor(FREQUENCIES[cadence])


@lru_cache(maxsize=8192)
def end(t, cadence):
    return t + pd.tseries.frequencies.to_offset(FREQUENCIES[cadence])


def query_stop(query):
    """Include the whole period represented by the final requested calendar label."""
    stop = pd.Timestamp(query.time_end)
    cadence = RESOLUTIONS.get(query.time_unit)
    if cadence:
        return end(period(stop, cadence), cadence)
    return stop + pd.Timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class Cell:
    """A contiguous run of labels at one position in an indexed file."""

    block: int
    stamp: pd.Timestamp
    y: int
    x: int
    count: int
    expected: int
    length: int = 1


@dataclass(slots=True)
class Selection:
    """A disjoint set of inputs and the requested cells it replaces."""

    target: tuple
    inputs: tuple[Cell, ...]
    size: int = 1
    estimate: float | None = None


@dataclass
class Layout:
    grid: xr.Dataset
    times: tuple
    positions: tuple
    selections: list[Selection]
    missing: set
    gaps: set
    partial_inputs: set
    guards: dict
    cadence: str
    native: str
    factor: int
    native_area: np.ndarray
    anchor: pd.Timestamp


@contextmanager
def open_block(root, row):
    """Read retained data and locally combined results through the same interface."""
    if "memory" in row:
        yield row["memory"]
        return
    with xr.open_dataset(root / row["relative_path"], cache=False) as data:
        if row.get("pending"):
            data = data[["pending_present", "pending_value"]].rename(
                pending_time="timestamp", pending_present="polaris_covered_count",
                pending_value=row["variable"],
            )
        yield data


class TilePlanner:
    """Resolve cells lazily using the time runs and optional acquisition masks."""

    def __init__(self, query, group, settings, grid):
        from storage.query_data.query_data import _read_jsonl

        self.q = query
        self.grid = grid
        self.rows = group.blocks
        self.native = self.rows[0]["source_temporal_resolution"]
        self.target = RESOLUTIONS.get(query.time_unit, self.native)
        self.factor = query.coarseness_factor
        self.root = settings.products_dir.parent
        support = _read_jsonl(self.root / "support" / "series.jsonl")
        self.shared_extrema = {
            (r["series_id"], r["month"]) for r in support
            if r.get("shared_extrema") or r.get("combined")
        }
        ids = {r.get("series_id") for r in self.rows}
        self.phase = pd.Timedelta(seconds=next(
            (r["phase_seconds"] for r in support if r["series_id"] in ids), 0
        ))
        self.anchor = pd.Timestamp("1970-01-01") + self.phase
        self.levels = defaultdict(list)
        self.by_month = defaultdict(list)
        self.runs = {}
        self.counts = {}
        self.partial_inputs = set()
        self.children = {}
        self.ny, self.nx = grid.sizes["y"], grid.sizes["x"]
        # Both names for a native cadence use the same product before support data.
        for i, row in sorted(enumerate(self.rows),
                             key=lambda item: (bool(item[1].get("support")),
                                               item[1]["temporal_resolution"] != "Source")):
            key = row["coarseness_factor"], row["cadence"]
            self.levels[key].append(i)
            runs = row.get("time_ranges") or [(row["time_start"], row["time_end"])]
            self.runs[i] = [(pd.Timestamp(a), pd.Timestamp(b)) for a, b in runs]
            # Route point lookups directly to the relevant monthly or yearly files.
            first, last = self.runs[i][0][0], self.runs[i][-1][1]
            for month in range(first.year * 12 + first.month, last.year * 12 + last.month + 1):
                self.by_month[key, month].append(i)
        self.factors = sorted({1, self.factor, *(f for f, _ in self.levels)}, reverse=True)

    def labels(self, start, stop, cadence):
        """Enumerate expected labels, including sources with midpoint timestamps."""
        key = start, stop, cadence
        if key not in self.children:
            first = period(start, cadence)
            if cadence == self.native and cadence in FIXED_STEPS and (
                self.q.time_unit == "Source" or cadence not in RESOLUTIONS.values()
            ):
                first += self.phase
            labels = pd.date_range(first, stop, freq=FREQUENCIES[cadence], inclusive="left")
            self.children[key] = tuple(t for t in labels if start <= t < stop)
        return self.children[key]

    def count(self, i, t, y, x, expected):
        """Read only the requested coverage slice when the index declares holes."""
        row = self.rows[i]
        if "polaris_covered_count" not in row.get("statistics", ()):
            return expected
        if i not in self.counts:
            f = row["coarseness_factor"]
            y0, x0 = row["grid_y_start"], row["grid_x_start"]
            top, bottom, left, right = self.bounds
            a, b = max(0, (top - y0) // f), max(0, (left - x0) // f)
            with open_block(self.root, row) as ds:
                name = "acquired" if row.get("support") and "acquired" in ds else "polaris_covered_count"
                mask = ds[name].isel(
                    y=slice(a, (bottom - y0 + f - 1) // f),
                    x=slice(b, (right - x0 + f - 1) // f),
                ).sel(timestamp=slice(period(self.start, row["cadence"]), self.stop))
                if name == "acquired":
                    mask = mask == row["required"]
                self.counts[i] = (a, b, {v: k for k, v in enumerate(mask.get_index("timestamp"))},
                                  mask.values)
        a, b, stamps, mask = self.counts[i]
        return int(mask[stamps[t], y-a, x-b]) if t in stamps else 0

    def at(self, y, x, t, f, cadence):
        """Find a positive-coverage record at this exact hierarchy position."""
        for i in self.by_month.get(((f, cadence), t.year * 12 + t.month), ()):
            row = self.rows[i]
            if not (row["grid_y_start"] <= y < row["grid_y_stop"]
                    and row["grid_x_start"] <= x < row["grid_x_stop"]):
                continue
            # A daily provider may label an observation at noon while its
            # calendar peer uses midnight. Read the actual label of this file.
            stamp = t
            if cadence == self.native and cadence in ("1D", "1H") and self.phase:
                stamp = period(t, cadence)
                if row["temporal_resolution"] == "Source":
                    stamp += self.phase
            if not any(a <= stamp <= b for a, b in self.runs[i]):
                continue
            iy, ix = (y - row["grid_y_start"]) // f, (x - row["grid_x_start"]) // f
            expected = min(f, self.ny - y) * min(f, self.nx - x)
            count = self.count(i, stamp, iy, ix, expected)
            if count:
                return Cell(i, stamp, iy, ix, count, expected)
        return None

    def can_bound(self, cell):
        """Use parent extrema to prune finer values only when they share inputs."""
        if cell.count != cell.expected:
            return False
        row = self.rows[cell.block]
        # Stage 1 partitions monthly labels by year and finer labels by month.
        month = cell.stamp.month
        span = {"1YS": 12, "1MS": cell.length}.get(row["cadence"], 1)
        return all((row.get("series_id"), f"{cell.stamp.year:04d}-{m:02d}") in self.shared_extrema
                   for m in range(month, month + span))

    def subcells(self, y, x, f, step):
        return ((a, b) for a in range(y, min(self.ny, y+f), step)
                for b in range(x, min(self.nx, x+f), step))

    def series(self, y, x, t, f, cadence, child):
        """Cover a calendar interval with contiguous file runs instead of individual samples."""
        labels = self.labels(t, end(t, cadence), child)
        inputs = []
        start = 0
        while start < len(labels):
            cell = self.at(y, x, labels[start], f, child)
            if not cell or cell.count != cell.expected:
                return ()
            last = next(b for a, b in self.runs[cell.block] if a <= cell.stamp <= b)
            stop = bisect_right(labels, last - (cell.stamp - labels[start]), lo=start)
            if cell.block in self.counts:
                a, b, stamps, mask = self.counts[cell.block]
                k = stamps[cell.stamp]
                counts = mask[k:k + stop-start, cell.y-a, cell.x-b]
                if len(counts) != stop-start or np.any(counts != cell.expected):
                    return ()
            inputs.append(Cell(cell.block, cell.stamp, cell.y, cell.x,
                               cell.count, cell.expected, stop-start))
            start = stop
        return tuple(inputs)

    def child_cadence(self, cadence):
        """Descend through calendar units only as far as the provider cadence."""
        child = {"1YS": "1MS", "1MS": "1D", "1D": "1H"}.get(cadence, self.native)
        return max(child, self.native, key=ORDER.index)

    def finer(self, f, cadence):
        return [(g, c) for g, c in self.levels if f % g == 0
                and ORDER.index(c) <= ORDER.index(cadence) and (g, c) != (f, cadence)]

    def resolve(self, y, x, t, f, cadence):
        """Tile one requested cell with complete, disjoint finer representations."""
        cell = self.at(y, x, t, f, cadence)
        if cell and (cell.count == cell.expected or (f, cadence) == (self.factor, self.target)):
            return (cell,)
        finer = self.finer(f, cadence)
        if not finer:
            return ()
        closest = max((c for g, c in finer if g == f), key=ORDER.index, default=None)
        if closest and not any(ORDER.index(c) > ORDER.index(closest) for _, c in finer):
            runs = self.series(y, x, t, f, cadence, closest)
            if runs or len(finer) == 1:
                return runs

        def split_space():
            step = next(g for g in self.factors if g < f and f % g == 0)
            for a, b in self.subcells(y, x, f, step):
                yield a, b, t, step, cadence

        def split_time():
            child = self.child_cadence(cadence)
            for label in self.labels(t, end(t, cadence), child):
                yield y, x, label, f, child

        # Preserve the stored spatial factor when only the cadence needs refinement.
        splits = []
        if any(g < f for g, _ in finer):
            splits.append(split_space)
        if any(g == f for g, _ in finer):
            splits.append(split_time)
        if not any(c == cadence for _, c in finer):
            splits.reverse()
        for split in splits:
            inputs = []
            for child in split():
                part = self.resolve(*child)
                if not part:
                    break
                inputs.extend(part)
            else:
                return tuple(inputs)
        return ()

    def uncovered(self, y, x, t, f, cadence):
        """Refine a miss down to the missing provider days and spatial subcells."""
        stop = end(t, cadence)

        def intersects(i):
            row = self.rows[i]
            return (row["grid_y_start"] < y+f and row["grid_y_stop"] > y
                    and row["grid_x_start"] < x+f and row["grid_x_stop"] > x
                    and any(a < stop and b >= t for a, b in self.runs[i]))

        finer = [(g, c) for g, c in self.finer(f, cadence)
                 if any(map(intersects, self.levels[g, c]))]
        if cadence in ("1YS", "1MS") and finer and all(c != cadence for _, c in finer):
            child = self.child_cadence(cadence)
            parts = ((y, x, label, f, child) for label in self.labels(t, stop, child))
        elif any(g < f for g, _ in finer):
            step = max(g for g, _ in finer if g < f)
            parts = ((a, b, t, step, cadence) for a, b in self.subcells(y, x, f, step))
        else:
            yield y, x, t, f, cadence
            return
        for part in parts:
            refs = self.resolve(*part)
            if refs:
                self.partial_inputs.update(refs)
            else:
                yield from self.uncovered(*part)

    def shortcuts(self, pending, selections):
        """Take whole coarser interiors before inspecting same-level products."""
        q = self.q
        spatial = q.function in ("timeseries", "find-time")
        aggregate = self.rows[0]["aggregation"]
        if q.function == "get-data" or ORDER.index(self.target) < ORDER.index(self.native):
            return
        native_cells = self.factor == 1 and self.target == self.native
        # Counts recover a mean of native totals. At a fixed native position,
        # dividing a weighted sum by its cell area recovers a temporal sum.
        if aggregate == "accumulated" and q.aggregation_method == "mean" and not native_cells:
            return
        if aggregate == "average" and q.aggregation_method == "sum" and (spatial or not native_cells):
            return
        # Collapse only the dimension discarded by the operation. The other
        # dimension may need a finer tiling (e.g. hourly tiles for daily output).
        candidates = []
        for f, cadence in self.levels:
            if spatial and f > self.factor and f % self.factor == 0 and (
                ORDER.index(cadence) <= ORDER.index(self.target)
            ):
                candidates.append((f, cadence))
            elif not spatial and f <= self.factor and self.factor % f == 0 and (
                ORDER.index(cadence) > ORDER.index(self.target)
            ):
                candidates.append((f, cadence))
        candidates.sort(
            key=lambda k: (k[0], ORDER.index(k[1])) if spatial else (ORDER.index(k[1]), k[0]),
            reverse=True,
        )
        for f, cadence in candidates:
            if not pending:
                break
            checked = set()
            for y, x, t in sorted(pending):
                origin = (y // f * f, x // f * f, t) if spatial else (y, x, period(t, cadence))
                if origin in checked:
                    continue
                checked.add(origin)
                a, b, label = origin
                if spatial:
                    parts = {(u, v, t) for u, v in self.subcells(a, b, f, self.factor)}
                    sources = [(a, b, t)]
                else:
                    labels = self.labels(label, end(label, cadence), self.target)
                    # A partial interval cannot use this parent. Check the actual
                    # first and last labels before building a set for each cell.
                    if not labels or labels[0] < self.start or labels[-1] >= self.stop:
                        continue
                    parts = {(y, x, h) for h in labels}
                    sources = ((u, v, label) for u, v in self.subcells(y, x, self.factor, f))
                if not parts or not parts <= pending:
                    continue
                if spatial and cadence != self.target:
                    inputs = self.series(a, b, t, f, self.target, cadence)
                else:
                    inputs = tuple(self.at(u, v, stamp, f, cadence) for u, v, stamp in sources)
                if not inputs or any(not c or c.count != c.expected for c in inputs):
                    continue
                selections.append(Selection((y, x, t), inputs, len(parts)))
                pending.difference_update(parts)

    def parent(self, target, *, guard=False):
        """Find the nearest parent estimate or a proven bound for predicate pruning."""
        y, x, t = target
        for f, cadence in sorted(self.levels, key=lambda k: (ORDER.index(k[1]), k[0])):
            if f < self.factor or ORDER.index(cadence) < ORDER.index(self.target):
                continue
            if (f, cadence) == (self.factor, self.target):
                continue
            label = t if self.target == cadence else period(t, cadence)
            cell = self.at(y // f * f, x // f * f, label, f, cadence)
            if not cell:
                continue
            if guard:
                fields = self.rows[cell.block].get("statistics", ())
                if self.can_bound(cell) and {"polaris_min", "polaris_max"} <= set(fields):
                    return cell
            else:
                ratio = 1.0
                if self.rows[cell.block]["aggregation"] == "accumulated":
                    count = min(self.factor, self.ny-y) * min(self.factor, self.nx-x)
                    ratio = count / cell.expected
                    if cadence != self.target:
                        ratio *= (samples_per_period(t, self.native, self.target, self.anchor)
                                  / samples_per_period(label, self.native, cadence, self.anchor))
                return Selection(target, (cell,), estimate=ratio)
        return None

    def build(self, approximate):
        """Choose one representation per requested position, preserving explicit gaps."""
        grid = _product_grid(self.grid, self.factor)
        yy, xx = np.nonzero(_spatial_mask(grid, self.q.region).values)
        positions = tuple(zip((yy*self.factor).tolist(), (xx*self.factor).tolist()))
        self.start = pd.Timestamp(self.q.time_start)
        self.stop = query_stop(self.q)
        times = self.labels(self.start, self.stop, self.target)
        pending = {(y, x, t) for y, x in positions for t in times}
        selections, guards = [], {}
        if pending:
            self.bounds = (int(yy.min())*self.factor, int(yy.max()+1)*self.factor,
                           int(xx.min())*self.factor, int(xx.max()+1)*self.factor)
            self.shortcuts(pending, selections)
        missing, gaps = set(), set()
        for target in sorted(pending):
            refs = self.resolve(*target, self.factor, self.target)
            if refs:
                selections.append(Selection(target, refs))
            else:
                missing.add(target)
                gaps.update(self.uncovered(*target, self.factor, self.target))
                if approximate and (selection := self.parent(target)):
                    selections.append(selection)
        if self.q.function.startswith("find-") and self.q.aggregation_method != "sum" and (
            self.rows[0]["aggregation"] == "average" or self.q.aggregation_method in ("min", "max")
        ):
            for sel in selections:
                if sel.size == 1 and sel.estimate is None:
                    guards[sel.target] = self.parent(sel.target, guard=True)
        return Layout(grid, times, positions, selections, missing, gaps, self.partial_inputs,
                      guards, self.target, self.native, self.factor, self.grid.cell_area.values,
                      self.anchor)


def refine_group(q, group, settings, approximate):
    """Expose exact source-index gaps separately from scientific missing values."""
    grid = group.blocks[0].get("grid")
    if grid is None:
        grid = _load_grid(settings.grids_dir / f"{group.grid_id}.nc")
    layout = TilePlanner(q, group, settings, grid).build(approximate)
    hits, misses = set(), set()
    times = [(t, t.to_pydatetime()) for t in layout.times]
    for y, x in layout.positions:
        position = f"{y},{x}"
        for t, stamp in times:
            dest = misses if (y, x, t) in layout.missing else hits
            dest.add((position, stamp))
    warnings = []
    if misses:
        warnings.append(f"Data out of bounds for {len(misses)} requested positions or intervals.")
    if any(s.estimate is not None for s in layout.selections):
        warnings.append("Approximation from coarser cells. Totals are distributed uniformly.")
    partial = [100 * c.count / c.expected for s in layout.selections for c in s.inputs
               if c.count < c.expected]
    if partial:
        warnings.append(f"Partial spatial estimates include cells with {min(partial):g}% coverage.")
    return BlockGroupCoverage(group, frozenset(hits), frozenset(misses), tuple(warnings), layout)
