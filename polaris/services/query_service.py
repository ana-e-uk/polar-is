"""Execute one validated job and build its downloadable artifacts."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import math
import os
from pathlib import Path
from typing import Any, Iterable

from polaris.config import Settings
from polaris.services.result_serializer import serialize_result
from polaris.visualization.plot_model import build_plot_model
from polaris.visualization.png_renderer import render_png
from storage.hierarchy import FIXED_STEPS, RESOLUTIONS
from storage.query_data.fallback import domain_grid, is_combined, requested_mask
from storage.query_data.executor import QueryResult, complete_guards, execute_plan
from storage.ingest_data.publication import store_snapshot
from polaris.services.acquisition import proposal_for
from storage.query_data.query_data import (
    _first_time_label,
    _plan,
    normalize_query,
    Query,
)


SUPPORTED_OUTPUTS = frozenset({"plot-json", "png", "netcdf"})
PLOT_FUNCTIONS = frozenset({"timeseries", "heatmap", "find-time", "find-area"})


@dataclass(frozen=True)
class OutputArtifact:
    group_id: str
    kind: str
    path: Path
    media_type: str
    filename: str


@dataclass(frozen=True)
class QueryArtifacts:
    result: dict[str, Any]
    groups: tuple[dict[str, Any], ...]
    outputs: tuple[OutputArtifact, ...]
    output_root: Path


@dataclass(frozen=True)
class QueryEstimate:
    """Logical input work before predicate pruning and dense output bounds."""

    spatial_cells: int
    time_intervals: int
    matching_blocks: int
    result_values: int
    result_groups: int
    stored_values: int
    provider_values: int
    download_bytes: int

    @property
    def input_values(self):
        return self.stored_values + self.provider_values


def _positive_limit(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _longitude_span(west: float, east: float) -> float:
    if west < east:
        return east - west
    if west > east:
        return 360.0 - west + east
    return 360.0


def _estimated_group_cells(query, settings: Settings) -> int:
    try:
        grid = settings.name_docs[query.repository][query.dataset]["grid"]
        # Rectangular grids such as MERRA-2 give degrees latitude x longitude.
        height, separator, width = str(grid["resolution"][0]).partition("x")
        dy = float(height) * query.coarseness_factor
        dx = float(width if separator else height) * query.coarseness_factor
        units = str(grid["units"]).lower()
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise ValueError(
            "Polar-is cannot safely estimate the selected dataset's grid size"
        ) from error
    if not all(math.isfinite(step) and step > 0 for step in (dy, dx)):
        raise ValueError(
            "Polar-is cannot safely estimate the selected dataset's grid size"
        )

    latitude_span = query.region.north - query.region.south
    longitude_span = _longitude_span(query.region.west, query.region.east)
    if units in {"degree", "degrees"}:
        rows = math.ceil(latitude_span / dy) + 1
        columns = math.ceil(longitude_span / dx) + 1
    elif units in {"km", "kilometer", "kilometers"}:
        # Use the latitude closest to the equator for a conservative longitude
        # width. The extra boundary row/column avoids underestimating partial
        # grid cells along the requested envelope.
        closest_latitude = (
            0.0
            if query.region.south <= 0 <= query.region.north
            else min(abs(query.region.south), abs(query.region.north))
        )
        latitude_km = latitude_span * 111.32
        longitude_km = (
            longitude_span
            * 111.32
            * math.cos(math.radians(closest_latitude))
        )
        rows = math.ceil(latitude_km / dy) + 1
        columns = math.ceil(longitude_km / dx) + 1
    else:
        raise ValueError(
            f"Polar-is cannot estimate grid sizes expressed in {grid['units']!r}"
        )
    return max(1, rows) * max(1, columns)


def _interval_count(query, native):
    """Count labels without allocating an hourly range for a large calendar request."""
    cadence = RESOLUTIONS.get(query.time_unit, native)
    first, last = _first_time_label(query.time_start, cadence), query.time_end
    if first > last:
        return 0
    if cadence == "1YS":
        return last.year - first.year + 1
    if cadence == "1MS":
        return 12 * (last.year - first.year) + last.month - first.month + 1
    seconds = FIXED_STEPS[cadence].total_seconds()
    # Source queries include every native label in the final requested hour.
    return math.ceil(((last - first).total_seconds() + 3600) / seconds)


def _check_limit(label, actual, name, default):
    maximum = _positive_limit(name, default)
    if actual > maximum:
        raise ValueError(
            f"Estimated {label} ({actual:,}) exceed the configured limit "
            f"({maximum:,}). Reduce the region, time range, or resolution"
        )


def _bounded_plan(query, settings, *, approximate=False):
    """Bound the target grid before allocating coverage masks or opening product files."""
    q = query if isinstance(query, Query) else normalize_query(query, settings)
    cells = _estimated_group_cells(q, settings)
    native = settings.name_docs[q.repository][q.dataset]["temporal_sampling"][0]
    intervals = _interval_count(q, native)
    maximum = _positive_limit("POLARIS_MAX_PLANNING_CELLS", 2_000_000)
    if cells * intervals > maximum or cells > _positive_limit("POLARIS_MAX_SPATIAL_CELLS", 250_000):
        grid = domain_grid(q, settings)
        if grid is not None:
            cells = int(requested_mask(grid, q).sum())
    _check_limit("spatial cells", cells, "POLARIS_MAX_SPATIAL_CELLS", 250_000)
    _check_limit("planning cells", cells * intervals, "POLARIS_MAX_PLANNING_CELLS", 2_000_000)
    return _plan(q, settings, approximate=approximate)


def _estimate_plan(plan, settings, proposal):
    """Count distinct selected runs, predicate guards and expanded provider inputs."""
    q = plan.query
    cells = intervals = outputs = blocks = stored = 0

    def output_size(space, times):
        if q.function in ("timeseries", "find-time"):
            return times
        if q.function in ("heatmap", "find-area"):
            return space
        return space * times

    for group in plan.coverage.groups:
        layout = group.layout
        if not layout.selections and not proposal:
            continue
        # The executor allocates a dense rectangular grid even on projected grids.
        space = len({y for y, x in layout.positions}) * len({x for y, x in layout.positions})
        cells += space
        intervals = max(intervals, len(layout.times))
        outputs += output_size(space, len(layout.times))
        refs = {ref for sel in layout.selections for ref in sel.inputs}
        if proposal:
            refs.update(layout.partial_inputs)
        guards = {ref for group_refs in complete_guards(q, layout).values() for ref in group_refs}
        stored += sum(ref.length for ref in refs) + len(guards)
        blocks += len({ref.block for ref in refs | guards})
    if not plan.coverage.groups and proposal and proposal["records"]:
        grid = domain_grid(q, settings)
        cells = int(requested_mask(grid, q).sum()) if grid is not None else _estimated_group_cells(q, settings)
        native = settings.name_docs[q.repository][q.dataset]["temporal_sampling"][0]
        intervals = _interval_count(q, native)
        outputs = output_size(cells, intervals)
    requests = proposal["requests"] if proposal else ()
    return QueryEstimate(cells, intervals, blocks, outputs, max(1, len(plan.coverage.groups)),
                         stored, sum(r["observations"] for r in requests),
                         sum(r["download_bytes"] for r in requests))


def estimate_query(query, settings: Settings) -> QueryEstimate:
    """Estimate the same local and provider work used by the execution plan."""
    with store_snapshot(settings):
        plan = _bounded_plan(query, settings)
        return _estimate_plan(plan, settings, proposal_for(plan, settings))


def _enforce_query_limits(estimate: QueryEstimate) -> None:
    limits = (
        (
            "spatial cells",
            estimate.spatial_cells,
            "POLARIS_MAX_SPATIAL_CELLS",
            250_000,
        ),
        (
            "matching storage blocks",
            estimate.matching_blocks,
            "POLARIS_MAX_MATCHING_BLOCKS",
            1_000,
        ),
        (
            "result values",
            estimate.result_values,
            "POLARIS_MAX_RESULT_VALUES",
            2_000_000,
        ),
        ("result groups", estimate.result_groups, "POLARIS_MAX_RESULT_GROUPS", 5),
    )
    for limit in limits:
        _check_limit(*limit)
    _check_limit("input values", estimate.stored_values, "POLARIS_MAX_INPUT_VALUES", 100_000_000)


def reviewed_download(query, settings):
    """Recheck query work against the current storage snapshot under the acquisition lock."""
    with store_snapshot(settings):
        plan = _bounded_plan(query, settings)
        proposal = proposal_for(plan, settings)
        _enforce_query_limits(_estimate_plan(plan, settings, proposal))
        return proposal


def validate_job_request(
    query: dict[str, Any], outputs: Iterable[str], settings: Settings, *, local_only=False
) -> tuple[str, ...]:
    """Validate a job before it enters the bounded worker queue."""
    requested = tuple(dict.fromkeys(outputs))
    if not requested:
        raise ValueError("At least one output must be requested")
    unsupported = sorted(set(requested) - SUPPORTED_OUTPUTS)
    if unsupported:
        raise ValueError(f"Unsupported output type: {', '.join(unsupported)}")

    with store_snapshot(settings):
        normalized = normalize_query(query, settings)
    if "png" in requested and normalized.function not in PLOT_FUNCTIONS:
        raise ValueError(f"PNG output is not supported for {normalized.function!r}")

    with store_snapshot(settings):
        plan = _bounded_plan(normalized, settings)
        if local_only or (not plan.coverage.unmatched_miss_set and not any(g.miss_set for g in plan.coverage.groups)):
            _enforce_query_limits(_estimate_plan(plan, settings, None))
    return requested


def _output_url(job_id: str, group_id: str, kind: str) -> str:
    return f"/api/v1/jobs/{job_id}/outputs/{group_id}/{kind}"


class ApprovalRequired(Exception):
    """Suspend a job without holding a worker or a storage lock."""

    def __init__(self, proposal):
        self.proposal = proposal
        super().__init__(proposal["message"])


def execute_job(
    job_id: str,
    query: dict[str, Any],
    outputs: tuple[str, ...],
    settings: Settings,
    decision=None,
) -> QueryArtifacts:
    """Run the shared executor and create all requested job artifacts."""
    output_root = settings._query_results / "jobs" / job_id
    with store_snapshot(settings):
        plan = _bounded_plan(query, settings, approximate=decision == "estimate")
        proposal = proposal_for(plan, settings) if decision is None else None
        if proposal:
            if (proposal["records"] or not is_combined(plan.query, settings)
                    or plan.query.time_unit == "Hour"):
                raise ApprovalRequired(proposal)
            # No authorized transfer can create the required overlap.
            warnings = (*plan.coverage.warnings, proposal["unavailable_reason"])
            plan = replace(plan, coverage=replace(plan.coverage, warnings=warnings))
        _enforce_query_limits(_estimate_plan(plan, settings, None))
        result: QueryResult = execute_plan(plan, settings, output_root / "netcdf")
    artifacts: list[OutputArtifact] = []
    manifest_groups: list[dict[str, Any]] = []

    def netcdf_url(group) -> str:
        return (
            _output_url(job_id, group.group_id, "netcdf")
            if "netcdf" in outputs
            else ""
        )

    serialized_result = serialize_result(result, settings, netcdf_url)
    serialized_by_group = {
        group["group_id"]: group for group in serialized_result["groups"]
    }

    for group in result.groups:
        manifest: dict[str, Any] = {
            "group_id": group.group_id,
            "source": group.source.dataset,
        }
        if "plot-json" in outputs:
            plot_json_path = output_root / "plot-json" / f"{group.group_id}.json"
            plot_json_path.parent.mkdir(parents=True, exist_ok=True)
            plot_json_path.write_text(
                json.dumps(serialized_by_group[group.group_id], allow_nan=False)
            )
            artifacts.append(
                OutputArtifact(
                    group.group_id,
                    "plot-json",
                    plot_json_path,
                    "application/json",
                    f"polar-is-{job_id}-{group.group_id}.json",
                )
            )
            manifest["plot_json_url"] = _output_url(
                job_id, group.group_id, "plot-json"
            )
        if "png" in outputs:
            png_path = output_root / "png" / f"{group.group_id}.png"
            render_png(build_plot_model(group, result.function), png_path)
            artifacts.append(
                OutputArtifact(
                    group.group_id,
                    "png",
                    png_path,
                    "image/png",
                    f"polar-is-{job_id}-{group.group_id}.png",
                )
            )
            manifest["png_url"] = _output_url(job_id, group.group_id, "png")
        if "netcdf" in outputs:
            artifacts.append(
                OutputArtifact(
                    group.group_id,
                    "netcdf",
                    group.file_path,
                    "application/x-netcdf",
                    f"polar-is-{job_id}-{group.group_id}.nc",
                )
            )
            manifest["data_url"] = _output_url(
                job_id, group.group_id, "netcdf"
            )
        else:
            # The shared executor always materializes NetCDF atomically. Remove
            # that intermediate when the caller only requested plot artifacts.
            group.file_path.unlink(missing_ok=True)
        manifest_groups.append(manifest)

    maximum_bytes = _positive_limit("POLARIS_MAX_OUTPUT_BYTES", 256 * 1024 * 1024)
    output_bytes = sum(item.path.stat().st_size for item in artifacts)
    if output_bytes > maximum_bytes:
        raise ValueError(
            f"Generated output exceeds the {maximum_bytes}-byte prototype limit"
        )
    return QueryArtifacts(
        result=serialized_result,
        groups=tuple(manifest_groups),
        outputs=tuple(artifacts),
        output_root=output_root,
    )
