"""Plan explicit, bounded provider requests and run only approved acquisitions."""

from collections import Counter, defaultdict
from dataclasses import asdict, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd
import xarray as xr

from storage import hierarchy
from storage.catalog import stable_128_bit_id
from storage.grid_topology import carra_projection
from storage.hierarchy import HierarchyLevel, RESOLUTIONS, product_policy
from storage.ingest_data.get_remote_data.get_remote_data import (
    EXECUTORS, describe_requests, provider_grid, registered_grids,
)
from storage.ingest_data.combine_data import dataset_key
from storage.ingest_data.incremental import combination_parameters
from storage.ingest_data.ingest_data import _ingestion_lock, _ingest_data_unlocked
from storage.catalog_store import open_catalog
from storage.ingest_data.product_partitions import dataset_variant_identity
from storage.ingest_data.publication import store_snapshot
from storage.ingest_data.windows import Window
from storage.limits import storage_budget
from storage.query_data.fallback import contributors, domain_grid, is_combined, requested_mask, source_days
from storage.query_data.layout import end, period
from storage.query_data.query_data import _first_time_label, _plan


def _bounds(q):
    west, east = q.region.west, q.region.east
    return [west-360 if west >= 180 else west, east-360 if east > 180 else east,
            q.region.south, q.region.north]


def _rectangles(windows):
    """Merge adjacent native spans without filling holes between covered and missing cells."""
    rows = defaultdict(list)
    for top, left, bottom, right in windows:
        for y in range(top, bottom):
            rows[y].append((left, right))
    active = {}
    for y, spans in sorted(rows.items()):
        merged = []
        for left, right in sorted(spans):
            if merged and left <= merged[-1][1]:
                merged[-1] = merged[-1][0], max(right, merged[-1][1])
            else:
                merged.append((left, right))
        for span, (start, stop) in list(active.items()):
            if stop != y or span not in merged:
                yield start, span[0], stop, span[1]
                del active[span]
        for span in merged:
            active[span] = active.get(span, (y, y))[0], y+1
    for (left, right), (start, stop) in active.items():
        yield start, left, stop, right


def _native_bounds(axes, rectangle):
    """Convert half-open grid indices into inclusive provider coordinates."""
    lat, lon = axes
    y, x, bottom, right = rectangle
    # The adapter accepts signed longitudes. Split at 180 before conversion.
    seam = int(np.searchsorted(lon, 180))
    for a, b in ((x, min(right, seam)), (max(x, seam), right)):
        if a < b:
            shift = 360 if a >= seam else 0
            yield [float(lon[a]-shift), float(lon[b-1]-shift),
                   float(lat[y]), float(lat[bottom-1])]


def _requested_windows(q, axes):
    """Select hierarchy centers on the provider grid and include every supporting native cell."""
    lat, lon = axes
    factor = q.coarseness_factor
    grid = xr.Dataset(coords={"latitude": ("y", lat), "longitude": ("x", lon)})
    mask = requested_mask(grid, q)
    rows, cols = np.flatnonzero(mask.any(axis=1)), np.flatnonzero(mask.any(axis=0))
    if not rows.size:
        raise ValueError("No requested hierarchy cell centers lie in the provider grid and region")
    for run in np.split(cols, np.flatnonzero(np.diff(cols) > 1) + 1):
        yield (int(rows[0])*factor, int(run[0])*factor,
               min(len(lat), int(rows[-1]+1)*factor), min(len(lon), int(run[-1]+1)*factor))


def _missing_windows(plan, native, axes):
    """Group actual gaps by footprint and adjacent UTC days, the minimum provider interval."""
    q = plan.query
    cadence = RESOLUTIONS.get(q.time_unit, native)
    groups = plan.coverage.groups
    if not groups:
        first = _first_time_label(q.time_start, cadence)
        if first > q.time_end:
            raise ValueError("No provider labels in the requested time range")
        last = end(period(pd.Timestamp(q.time_end), cadence), cadence) - pd.Timedelta(seconds=1)
        if axes is None:
            yield first.date(), last.date(), None
        else:
            for window in _requested_windows(q, axes):
                yield first.date(), last.date(), window
        return

    # Change the active rectangles only at interval boundaries. A missing
    # year needs two events per footprint, even for an hourly provider.
    changes = defaultdict(Counter)
    for group in groups:
        for y, x, t, f, unit in group.layout.gaps:
            window = None
            if axes is not None:
                window = (y, x, min(y+f, len(axes[0])), min(x+f, len(axes[1])))
            changes[t.normalize()][window] += 1
            changes[end(period(t, unit), unit).ceil("D")][window] -= 1
    if not changes:
        raise ValueError("No requested hierarchy cell centers lie in the registered grid and region")
    yield from _spans(changes)


def _spans(changes):
    """Merge consecutive dates with identical uncovered rectangles."""
    by_window = defaultdict(list)
    windows = Counter()
    dates = sorted(changes)
    day = pd.Timedelta(days=1)
    for first, stop in zip(dates, dates[1:]):
        windows += changes[first]
        for window in ([None] if None in windows else _rectangles(windows)):
            spans = by_window[window]
            if spans and spans[-1][1] + day == first:
                spans[-1][1] = stop-day
            else:
                spans.append([first, stop-day])
    for window, spans in by_window.items():
        for first, last in spans:
            yield first.date(), last.date(), window


def _records(base, axes, spans):
    """Convert missing native-index rectangles to inclusive provider coordinates."""
    for first, last, window in spans:
        remote = dict(start=str(first), end=str(last))
        if axes is None:
            yield dict(base, remote=remote)
        else:
            for bounds in _native_bounds(axes, window):
                yield dict(base, remote=dict(remote, coordinates=bounds))


def _policy(q, settings, source, *, combined=False):
    """Resolve provider aliases and extend only the specified variable's retention policy."""
    repo, dataset = source["repository"], source["dataset"]
    definition = settings.name_docs[repo][dataset]
    aliases = definition["variables"]
    variable = next((k for k, value in aliases.items() if value == q.variable), None)
    if not variable:
        raise ValueError(f"{dataset} does not provide {q.variable}")
    base = dict(repository=repo, dataset=dataset, variable=variable,
                additional_parameters=source.get("additional_parameters", {}))
    variant, base["additional_parameters"] = dataset_variant_identity(base)
    with open_catalog(settings) as catalog:
        saved = catalog.policy(variant, q.variable)
    native = saved.get("source_temporal_resolution") or definition["temporal_sampling"][0]
    defaults = settings.access.get("aggregation", {}).get(dataset, {})
    aggregation = saved.get("aggregation") or next(
        (k for k, names in defaults.items() if q.variable in names), None
    )
    if not aggregation:
        raise ValueError(f"No registered aggregation or provider default for {dataset}/{q.variable}")
    level = HierarchyLevel("Day", 1) if combined else HierarchyLevel(q.time_unit, q.coarseness_factor)
    levels = list(saved.get("levels", []))
    years = next((v["years"] for v in levels if v.get("years")), ())
    if (level.coarseness_factor == 1 and level.resolution(native) == native
            and years):
        # Approval extends retention over the queried years, even if only some need transfers.
        retained = HierarchyLevel("Source", 1, tuple(years))
        current_month = hierarchy.current_utc_month()
        months = pd.period_range(q.time_start, q.time_end, freq="M")
        extra = tuple(sorted({m.year for m in months if not retained.retains_month(m, current_month)}))
        if extra:
            levels.append(HierarchyLevel("Source", 1, extra).to_dict())
    elif level.to_dict() not in levels:
        levels.append(level.to_dict())
    base.update(aggregation=aggregation, temporal_resolution=native,
                spatial_resolution=definition["grid"]["resolution"][0],
                levels=levels)
    base["levels"] = [v.to_dict() for v in product_policy(base, native, settings)]
    return base


def _review_lines(records, requests):
    """Show actual provider expansion and policy changes on both interactive clients."""
    lines = []
    for record in records:
        levels = ", ".join(
            f"{item['space']}/{item['time']}" +
            (f" ({', '.join(map(str, item['years']))})" if item.get("years") else "")
            for item in record["levels"]
        )
        line = f"Keep {record['dataset']} ({record['aggregation']}) at {levels}."
        if line not in lines:
            lines.append(line)
    for request in requests:
        params = request["parameters"]
        month = params["year"][0] + "-" + params["month"][0]
        dates = f"{month}-{params['day'][0]} through {month}-{params['day'][-1]}"
        hours = params["time"]
        area = params.get("domain", "full grid")
        if "area" in params:
            north, west, south, east = params["area"]
            area = f"lat {south:g} to {north:g}°, lon {west:g} to {east:g}° E"
        if "height_level" in params:
            area += " at " + params["height_level"][0].replace("_", " ")
        action = "Reuse queued" if request["queued"] else "Download"
        lines.append(f"{action} {request['dataset']}/{request['variable']} for {dates}, "
                     f"{len(hours)} samples/day ({hours[0]}–{hours[-1]} UTC), {area}.")
    return lines


def _combined_providers(q, settings, registered):
    """Select authorized provider variants matching the requested physical quantity."""
    if q.time_unit == "Hour" or not settings.combined_dataset.get("enabled"):
        raise ValueError("Combined requires an enabled daily product")
    for source in settings.access.get("combined_sources", []):
        if (combination_parameters(source) != q.additional_parameters
                or source["repository"] not in EXECUTORS):
            continue
        definition = settings.name_docs[source["repository"]][source["dataset"]]
        if q.variable not in definition["variables"].values():
            continue
        base = _policy(q, settings, source, combined=True)
        _, axes = provider_grid(base, settings, registered)
        yield base, axes, defaultdict(Counter)


def _provider_mask(base, axes, grid, window):
    """Restrict proposed transfers to positions inside a source's domain."""
    lat, lon = grid.latitude.values, grid.longitude.values
    if axes is not None:
        if not (np.array_equal(axes[0], lat) and np.array_equal(axes[1], lon)):
            raise ValueError("Combined provider requires the registered target grid")
        return np.ones((window.bottom-window.y, window.right-window.x), dtype=bool)
    domain = base["additional_parameters"]["region"]
    projection, xs, ys = carra_projection(domain)
    u, v = projection.transform(*np.meshgrid(lon[window.x:window.right], lat[window.y:window.bottom]))
    return (xs[0] <= u) & (u <= xs[-1]) & (ys[0] <= v) & (v <= ys[-1])


def _needed_sources(local, providers, grid, window):
    """Fill each position up to two distinct datasets, skipping already acquired values."""
    valid = {k: field.notnull().values for k, (field, _, _) in local.items()}
    possible = dict(valid)
    candidates = []
    for base, axes, changes in providers:
        key = dataset_key(base)
        available = _provider_mask(base, axes, grid, window)
        if key in local:
            available &= ~local[key][1].values
        possible[key] = available | possible.get(key, False)
        candidates.append((key, axes, changes, available))
    if len(possible) < 2:
        return
    overlap = np.sum(list(possible.values()), axis=0) >= 2
    counts = sum(valid.values(), start=np.zeros_like(overlap, dtype=int))
    for key, axes, changes, available in candidates:
        take = overlap & available & (counts < 2) & ~np.asarray(valid.get(key, False))
        if not take.any():
            continue
        valid[key] = take | valid.get(key, False)
        counts += take
        if axes is None:
            yield changes, None
            continue
        rows, cols = np.nonzero(take)
        for rect in _rectangles((int(y), int(x), int(y)+1, int(x)+1)
                                for y, x in zip(rows+window.y, cols+window.x)):
            yield changes, rect


def _combined_records(plan, settings, registered):
    """Propose only provider days that could complete missing Combined cells."""
    q = plan.query
    providers = list(_combined_providers(q, settings, registered))
    if not providers:
        raise ValueError("No compatible Combined contributors have been explicitly authorized")
    days = source_days(q, settings)
    keys = {dataset_key(base) for base, _, _ in providers}
    if len(keys) < 2 and not any(set(inputs) - keys for inputs in days.values()):
        return []
    grid = domain_grid(q, settings)
    if grid is None or grid.latitude.ndim != 1:
        raise ValueError("Combined requires a known rectilinear target")
    target = grid.latitude.values, grid.longitude.values
    for first, last, bounds in _missing_windows(plan, "1D", target):
        for stamp in pd.date_range(first, last):
            day = stamp.date().isoformat()
            inputs = days.get(day, {})
            if len(set(inputs) | keys) < 2:
                continue
            methods = {r["aggregation"] for tiles in inputs.values() for r in tiles}
            compatible = [p for p in providers if not methods or methods == {p[0]["aggregation"]}]
            window = Window(*bounds)
            local = contributors(inputs, day, settings, grid, window)
            for changes, rect in _needed_sources(local, compatible, grid, window):
                changes[stamp][rect] += 1
                changes[stamp + pd.Timedelta(days=1)][rect] -= 1
    return [r for base, axes, changes in providers for r in _records(base, axes, _spans(changes))]


def _interactive(settings):
    """Apply the interactive allowance to review, actual transfers and staged ingestion."""
    access = settings.access
    percent = access.get("query_download_limit_percent", 20)
    if type(percent) not in (int, float) or not 0 <= percent <= 100:
        raise ValueError("access.query_download_limit_percent must be between 0 and 100")
    return replace(settings, access=dict(access, download_limit_percent=percent))


def proposal_for(plan, settings, *, for_monitor=False):
    """Describe unavailable data without downloading or modifying a management policy."""
    q = plan.query
    missing = len(plan.coverage.unmatched_miss_set) + sum(len(g.miss_set) for g in plan.coverage.groups)
    if not missing:
        return None
    reason = None
    try:
        registered = registered_grids(settings)
        if is_combined(q, settings):
            records = _combined_records(plan, settings, registered)
            if not records:
                raise ValueError("Combined needs two distinct compatible datasets at the same position and day")
        else:
            base = _policy(q, settings, vars(q))
            _, axes = provider_grid(base, settings, registered)
            gaps = _missing_windows(plan, base["temporal_resolution"], axes)
            records = list(_records(base, axes, gaps))
        requests = describe_requests(records, settings)
    except (KeyError, ValueError, IndexError) as error:
        records, requests, reason = [], [], str(error)
    result = dict(message="Data out of bounds — download data?", missing=missing,
                  region=_bounds(q), start=q.time_start.isoformat(), end=q.time_end.isoformat(),
                  review=_review_lines(records, requests),
                  records=records, requests=requests, unavailable_reason=reason,
                  download_bytes=sum(p["download_bytes"] for p in requests),
                  storage_bytes=sum(p["storage_bytes"] for p in requests))
    # The monitor budgets all selected requests together after proposed removals.
    if not for_monitor and records:
        budget = storage_budget(_interactive(settings))
        result["limits"] = asdict(budget)
        result["review"].insert(0, (
            f"Download limit for this batch is {budget.download_limit_bytes:,} bytes. "
            f"Polaris stores {budget.current_data_bytes:,} of {budget.storage_limit_bytes:,} allowed bytes."
        ))
        result["unavailable_reason"] = budget.blocking_reason(
            result["download_bytes"], result["storage_bytes"]
        )
    result["id"] = stable_128_bit_id(result)
    return result


def plan_download(query, settings):
    with store_snapshot(settings):
        return proposal_for(_plan(query, settings), settings)


def run_records(records, settings):
    """Run an approved request through normal queueing, ingestion and automatic combination."""
    if not records:
        return {"transferred_bytes": 0}
    with TemporaryDirectory() as tmp:
        request = Path(tmp) / "approved.json"
        request.write_text(json.dumps(records))
        return _ingest_data_unlocked(settings=settings, data_to_manage=request)


def acquire(query, approval, settings, *, review=plan_download):
    """Recheck scope and budgets under the writer lock before any transfer."""
    with _ingestion_lock(settings):
        current = review(query, settings)
        if not current:
            return
        if current["unavailable_reason"]:
            raise ValueError(current["unavailable_reason"])
        if current["id"] != approval["id"] or not current["records"]:
            raise ValueError("The acquisition proposal changed. Review a new proposal.")
        return run_records(current["records"], _interactive(settings))
