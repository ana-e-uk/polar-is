"""Plan and execute a query against the shared storage index."""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
import json
import math
from pathlib import Path
import re
from typing import Any, Mapping

from polaris.config import Settings, get_settings
from storage.hierarchy import FIXED_STEPS, RESOLUTIONS
from storage.space_containers import container_definitions


TIME_UNITS = (*RESOLUTIONS, "Source")
_TIME_PATTERN = re.compile(
    r"^(?P<year>\d{4})-(?P<month>\d{2})"
    r"(?:-(?P<day>\d{2})(?:[T ](?P<hour>\d{2}))?)?$"
)
_PREDICATE_ALIASES = {
    "lt": "lt",
    "<": "lt",
    "le": "le",
    "<=": "le",
    "eq": "eq",
    "==": "eq",
    "ne": "ne",
    "!=": "ne",
    "ge": "ge",
    ">=": "ge",
    "gt": "gt",
    ">": "gt",
}


@dataclass(frozen=True)
class BoundingBox:
    """A storage query region using longitudes in the [0, 360) range."""

    west: float
    east: float
    south: float
    north: float


@dataclass(frozen=True)
class Query:
    """Normalized input shared by the API, CLI, and storage planner."""

    variable: str
    region: BoundingBox
    time_start: datetime
    time_end: datetime
    coarseness_factor: int
    time_unit: str
    function: str
    aggregation_method: str
    repository: str | None = None
    dataset: str | None = None
    additional_parameters: dict[str, Any] = field(default_factory=dict)
    predicate: str | None = None
    filter_value: float | None = None


@dataclass(frozen=True)
class RequestedDataGrid:
    """The spatial and temporal resolution requested by a query."""

    coarseness_factor: int
    time_unit: str


@dataclass(frozen=True)
class MatchingBlockGroup:
    """Time partitions from one dataset variant and product grid."""

    repository: str
    dataset: str
    variable: str
    additional_parameters: dict[str, Any]
    blocks: tuple[dict[str, Any], ...]
    dataset_variant_id: str = ""
    grid_id: str = ""
    grid_window: tuple[int, int, int, int] = (0, 0, 0, 0)


CoverageCell = tuple[str, datetime]


@dataclass(frozen=True)
class BlockGroupCoverage:
    """Spatio-temporal coverage for one matching block group."""

    group: MatchingBlockGroup
    hit_set: frozenset[CoverageCell]
    miss_set: frozenset[CoverageCell]
    warnings: tuple[str, ...]
    layout: Any = None


@dataclass(frozen=True)
class CoverageResult:
    """Coverage results for all block groups at the exact requested grid."""

    groups: tuple[BlockGroupCoverage, ...]
    unmatched_miss_set: frozenset[CoverageCell]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class QueryPlan:
    """Selected and grouped partitions plus their requested grid windows."""

    query: Query
    requested_data_grid: RequestedDataGrid
    index_records: tuple[dict[str, Any], ...]
    overlapping_bucket_ids: tuple[str, ...]
    matching_blocks: tuple[dict[str, Any], ...]
    block_groups: tuple[MatchingBlockGroup, ...]
    coverage: CoverageResult


def available_repositories(settings: Settings | None = None) -> tuple[str, ...]:
    settings = settings or get_settings()
    return tuple(settings.name_docs)


def available_datasets(
    repository: str | None = None,
    settings: Settings | None = None,
) -> tuple[str, ...]:
    settings = settings or get_settings()
    if repository is not None and repository not in settings.name_docs:
        return ()
    repositories = (
        {repository: settings.name_docs[repository]}
        if repository is not None
        else settings.name_docs
    )
    return tuple(
        sorted(
            {
                dataset
                for datasets in repositories.values()
                for dataset in datasets
            }
        )
    )


def available_variables(
    repository: str | None = None,
    dataset: str | None = None,
    settings: Settings | None = None,
) -> tuple[str, ...]:
    """Return canonical variables for the selected optional filters."""
    settings = settings or get_settings()
    variables = set()
    for repository_name, datasets in settings.name_docs.items():
        if repository is not None and repository_name != repository:
            continue
        for dataset_name, definition in datasets.items():
            if dataset is not None and dataset_name != dataset:
                continue
            variables.update(definition.get("variables", {}).values())
    return tuple(sorted(variables))


def available_additional_parameters(
    dataset: str,
    repository: str | None = None,
    settings: Settings | None = None,
) -> dict[str, tuple[Any, ...]]:
    """Return the union of dataset parameter options across repositories."""
    settings = settings or get_settings()
    parameters: dict[str, list[Any]] = {}
    for repository_name, datasets in settings.name_docs.items():
        if repository is not None and repository_name != repository:
            continue
        definition = datasets.get(dataset)
        if definition is None:
            continue
        for name, options in definition.get("additional_parameters", {}).items():
            values = parameters.setdefault(name, [])
            values.extend(option for option in options if option not in values)
    return {name: tuple(options) for name, options in parameters.items()}


def available_combined_variants(settings):
    """Share physical selectors across the catalog and queries, even before combination."""
    from storage.ingest_data.incremental import combination_parameters

    variants = {}

    def include(entry, variables):
        parameters = combination_parameters(entry)
        for variable in variables:
            choices = variants.setdefault(variable, [])
            if parameters not in choices:
                choices.append(parameters)

    for row in _read_jsonl(settings.datasets_catalog):
        include(row, row["variables"])
    for source in settings.access.get("combined_sources", []):
        definition = settings.name_docs.get(source["repository"], {}).get(source["dataset"], {})
        include(source, definition.get("variables", {}).values())
    return variants


def _normalize_region(value: Any) -> BoundingBox:
    if not isinstance(value, Mapping):
        raise ValueError("region must contain west, east, south, and north")
    names = ("west", "east", "south", "north")
    if any(name not in value for name in names):
        raise ValueError("region must contain west, east, south, and north")
    coordinates = {}
    for name in names:
        coordinate = value[name]
        if isinstance(coordinate, bool):
            raise ValueError(f"region {name} must be a number")
        try:
            coordinate = float(coordinate)
        except (TypeError, ValueError) as error:
            raise ValueError(f"region {name} must be a number") from error
        if not math.isfinite(coordinate):
            raise ValueError(f"region {name} must be finite")
        coordinates[name] = round(coordinate, 3)

    if not -180 <= coordinates["west"] < coordinates["east"] <= 180:
        raise ValueError("region must satisfy -180 <= west < east <= 180")
    if not -90 <= coordinates["south"] < coordinates["north"] <= 90:
        raise ValueError("region must satisfy -90 <= south < north <= 90")
    coordinates["west"] %= 360
    coordinates["east"] %= 360
    return BoundingBox(**coordinates)


def _normalize_time(value: Any, boundary: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"time_{boundary} must be a string")
    match = _TIME_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError(
            f"time_{boundary} must be YYYY-MM, YYYY-MM-DD, or YYYY-MM-DDTHH"
        )
    parts = {
        name: int(part) if part is not None else None
        for name, part in match.groupdict().items()
    }
    year = parts["year"]
    month = parts["month"]
    day = parts["day"]
    hour = parts["hour"]
    try:
        if day is None:
            day = 1 if boundary == "start" else calendar.monthrange(year, month)[1]
        if hour is None:
            hour = 0 if boundary == "start" else 23
        return datetime(year, month, day, hour)
    except ValueError as error:
        raise ValueError(f"time_{boundary} is not a valid date-time") from error


def _optional_name(query: Mapping[str, Any], name: str) -> str | None:
    value = query.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def normalize_query(
    query: Mapping[str, Any],
    settings: Settings | None = None,
) -> Query:
    """Validate and normalize a query before storage planning."""
    settings = settings or get_settings()
    required = {
        "variable",
        "region",
        "time_start",
        "time_end",
        "coarseness_factor",
        "time_unit",
        "function",
        "aggregation_method",
    }
    missing = sorted(required - query.keys())
    if missing:
        raise ValueError(f"Missing required query fields: {', '.join(missing)}")

    repository = _optional_name(query, "repository")
    if repository is not None and repository not in available_repositories(settings):
        raise ValueError(f"Unsupported repository: {repository!r}")

    dataset = _optional_name(query, "dataset")
    if dataset is not None and dataset not in available_datasets(
        repository, settings
    ):
        raise ValueError(f"Unsupported dataset: {dataset!r}")

    if dataset is None:
        raise ValueError("Specify a dataset for each query")
    if repository is None:
        choices = [repo for repo, datasets in settings.name_docs.items() if dataset in datasets]
        if len(choices) != 1:
            raise ValueError("Specify a repository to identify the dataset")
        repository = choices[0]
    variable = query["variable"]
    if not isinstance(variable, str) or variable not in available_variables(
        repository, dataset, settings
    ):
        raise ValueError(f"Unsupported variable: {variable!r}")

    raw_coarseness_factor = query["coarseness_factor"]
    if isinstance(raw_coarseness_factor, bool):
        raise ValueError("coarseness_factor must be an integer")
    try:
        coarseness_factor = int(raw_coarseness_factor)
    except (TypeError, ValueError) as error:
        raise ValueError("coarseness_factor must be an integer") from error
    if (
        isinstance(raw_coarseness_factor, float)
        and not raw_coarseness_factor.is_integer()
    ):
        raise ValueError("coarseness_factor must be an integer")
    if coarseness_factor not in settings.supported_coarseness_factors:
        raise ValueError(f"Unsupported coarseness factor: {coarseness_factor!r}")

    time_unit = query["time_unit"]
    if not isinstance(time_unit, str):
        raise ValueError(f"Unsupported time unit: {time_unit!r}")
    time_unit = time_unit.title()
    if time_unit not in TIME_UNITS:
        raise ValueError(f"Unsupported time unit: {time_unit!r}")

    function = str(query["function"]).lower().replace("_", "-")
    if function not in settings.supported_query_functions:
        raise ValueError(f"Unsupported function: {function!r}")

    aggregation_method = str(query["aggregation_method"]).lower()
    if aggregation_method not in settings.function_aggregation_methods:
        raise ValueError(
            f"Unsupported aggregation method: {aggregation_method!r}"
        )

    time_start = _normalize_time(query["time_start"], "start")
    time_end = _normalize_time(query["time_end"], "end")
    if time_start > time_end:
        raise ValueError("time_start must not be after time_end")
    if time_unit in RESOLUTIONS and (
        _first_time_label(time_start, RESOLUTIONS[time_unit]) > time_end
    ):
        raise ValueError(f"Select a range containing at least one {time_unit} label")

    additional_parameters = query.get("additional_parameters", {})
    if additional_parameters is None:
        additional_parameters = {}
    if not isinstance(additional_parameters, Mapping):
        raise ValueError("additional_parameters must be a dictionary")
    # HTML selectors and CLI KEY=VALUE pairs submit numeric hPa labels as text.
    pressure = additional_parameters.get("pressure_level")
    if isinstance(pressure, str) and pressure.isdecimal():
        additional_parameters = dict(additional_parameters, pressure_level=int(pressure))
    combined = settings.combined_dataset
    if (repository, dataset) == (combined.get("repository"), combined.get("dataset")):
        variants = available_combined_variants(settings).get(variable)
        if variants and dict(additional_parameters) not in variants:
            raise ValueError("Specify the physical parameters of one Combined variant")
    else:
        allowed = available_additional_parameters(dataset, repository, settings)
        if set(additional_parameters) != set(allowed):
            raise ValueError("Specify all dataset parameters")
        for name, value in additional_parameters.items():
            if value not in allowed[name]:
                raise ValueError(f"Unsupported value {value!r} for additional parameter {name!r}")
    predicate = query.get("predicate")
    filter_value = query.get("filter_value")
    is_find_query = function in {"find-time", "find-area"}
    if is_find_query:
        predicate_key = predicate.lower() if isinstance(predicate, str) else None
        if predicate_key not in _PREDICATE_ALIASES:
            raise ValueError(
                "find-time and find-area require a supported predicate"
            )
        predicate = _PREDICATE_ALIASES[predicate_key]
        if isinstance(filter_value, bool):
            raise ValueError("filter_value must be a finite number")
        try:
            filter_value = float(filter_value)
        except (TypeError, ValueError) as error:
            raise ValueError("filter_value must be a finite number") from error
        if not math.isfinite(filter_value):
            raise ValueError("filter_value must be a finite number")
    elif predicate is not None or filter_value is not None:
        raise ValueError(
            "predicate and filter_value are only used by find-time and find-area"
        )

    return Query(
        variable=variable,
        region=_normalize_region(query["region"]),
        time_start=time_start,
        time_end=time_end,
        coarseness_factor=coarseness_factor,
        time_unit=time_unit,
        function=function,
        aggregation_method=aggregation_method,
        repository=repository,
        dataset=dataset,
        additional_parameters=dict(additional_parameters),
        predicate=predicate,
        filter_value=filter_value,
    )


def determine_requested_data_grid(query: Query) -> RequestedDataGrid:
    """Return the two resolution components that define the requested grid."""
    return RequestedDataGrid(query.coarseness_factor, query.time_unit)


def _longitude_intervals(region: BoundingBox) -> tuple[tuple[float, float], ...]:
    if region.west < region.east:
        return ((region.west, region.east),)
    if region.west > region.east:
        return ((region.west, 360.0), (0.0, region.east))
    return ((0.0, 360.0),)


def _first_time_label(start: datetime, resolution: str) -> datetime:
    if resolution in FIXED_STEPS:
        step = FIXED_STEPS[resolution].to_pytimedelta()
        origin = datetime(1970, 1, 1)
        step_count = math.ceil((start - origin) / step)
        return origin + step_count * step
    if resolution == "1MS":
        label = datetime(start.year, start.month, 1)
        return label if label >= start else _next_time_label(label, resolution)
    if resolution == "1YS":
        label = datetime(start.year, 1, 1)
        return label if label >= start else datetime(start.year + 1, 1, 1)
    raise ValueError(f"Unsupported coverage resolution: {resolution!r}")


def _next_time_label(timestamp: datetime, resolution: str) -> datetime:
    if resolution in FIXED_STEPS:
        return timestamp + FIXED_STEPS[resolution].to_pytimedelta()
    if resolution == "1MS":
        if timestamp.month == 12:
            return datetime(timestamp.year + 1, 1, 1)
        return datetime(timestamp.year, timestamp.month + 1, 1)
    if resolution == "1YS":
        return datetime(timestamp.year + 1, 1, 1)
    raise ValueError(f"Unsupported coverage resolution: {resolution!r}")


def _expected_timestamps(
    query: Query,
    resolution: str,
) -> tuple[datetime, ...]:
    timestamp = _first_time_label(query.time_start, resolution)
    timestamps = []
    while timestamp <= query.time_end:
        timestamps.append(timestamp)
        timestamp = _next_time_label(timestamp, resolution)
    return tuple(timestamps)


@lru_cache(maxsize=64)
def _cached_jsonl(path: str, modified_ns: int, size: int) -> tuple[dict[str, Any], ...]:
    del modified_ns, size
    return tuple(
        json.loads(line)
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    )


def _read_jsonl(path) -> tuple[dict[str, Any], ...]:
    if not path.exists():
        return ()
    status = path.stat()
    return _cached_jsonl(str(path), status.st_mtime_ns, status.st_size)


def _overlapping_base_buckets(
    region: BoundingBox,
    settings: Settings,
) -> tuple[str, ...]:
    from storage.space_containers import container_grid

    grid = container_grid("buckets", 1, **settings.container_grid)
    definitions = container_definitions(grid)
    longitude_intervals = _longitude_intervals(region)
    return tuple(
        bucket_id
        for bucket_id, definition in definitions.items()
        if definition["bounds"]["lat_min"] <= region.north
        and definition["bounds"]["lat_max"] > region.south
        and any(
            definition["bounds"]["lon_min"] <= east
            and definition["bounds"]["lon_max"] > west
            for west, east in longitude_intervals
        )
    )


def _intersect_window(
    partition: Mapping[str, Any],
    lookup: Mapping[str, Any],
    factor: int = 1,
) -> dict[str, int | str] | None:
    """Round bucket windows outward to include the inputs of selected hierarchy cells."""
    y_start = max(partition["grid_y_start"], lookup["grid_y_start"] // factor * factor)
    y_stop = min(partition["grid_y_stop"], (lookup["grid_y_stop"] + factor - 1) // factor * factor)
    x_start = max(partition["grid_x_start"], lookup["grid_x_start"] // factor * factor)
    x_stop = min(partition["grid_x_stop"], (lookup["grid_x_stop"] + factor - 1) // factor * factor)
    if y_stop <= y_start or x_stop <= x_start:
        return None
    return {
        "bucket_id": lookup["bucket_id"],
        "grid_y_start": y_start,
        "grid_y_stop": y_stop,
        "grid_x_start": x_start,
        "grid_x_stop": x_stop,
    }


def _group_partitions(
    records: tuple[dict[str, Any], ...],
) -> tuple[MatchingBlockGroup, ...]:
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for record in records:
        key = (
            record["dataset_variant_id"],
            record["variable"],
            record["grid_id"],
        )
        grouped.setdefault(key, []).append(record)
    results = []
    for key, partitions in grouped.items():
        windows = [
            window
            for partition in partitions
            for window in partition["query_windows"]
        ]
        results.append(
            MatchingBlockGroup(
                repository=partitions[0]["repository"],
                dataset=partitions[0]["dataset"],
                variable=key[1],
                additional_parameters=partitions[0]["additional_parameters"],
                blocks=tuple(partitions),
                dataset_variant_id=key[0],
                grid_id=key[2],
                grid_window=(
                    min(window["grid_y_start"] for window in windows),
                    max(window["grid_y_stop"] for window in windows),
                    min(window["grid_x_start"] for window in windows),
                    max(window["grid_x_stop"] for window in windows),
                ),
            )
        )
    return tuple(results)


def plan_query(query, settings=None, *, refine=True, approximate=False):
    """Filter by index envelopes before checking actual cell and timestamp availability."""
    from storage.ingest_data.publication import store_snapshot

    settings = settings or get_settings()
    with store_snapshot(settings):
        return _plan(query, settings, refine=refine, approximate=approximate)


def _plan(query, settings, *, refine=True, approximate=False):
    from storage.query_data.fallback import (
        domain_grid, is_combined, local_combined, requested_mask, retained_blocks,
    )
    from storage.query_data.layout import query_stop, refine_group

    q = query if isinstance(query, Query) else normalize_query(query, settings)
    if not q.dataset or not q.repository:
        raise ValueError("Specify a dataset and repository")
    requested = determine_requested_data_grid(q)
    index = _read_jsonl(settings.product_index)
    variants = {
        row["dataset_variant_id"]: row
        for row in _read_jsonl(settings.datasets_catalog)
        if row["repository"] == q.repository and row["dataset"] == q.dataset
        and (row.get("additional_parameters") or {}) == q.additional_parameters
        and q.variable in row["variables"]
    }
    buckets = _overlapping_base_buckets(q.region, settings)
    stop = query_stop(q)
    matches, lookups = [], {}

    def windows_for(record):
        """Apply the same bucket filter to published products and retained statistics."""
        gid = record["grid_id"]
        if gid not in lookups:
            rows = _read_jsonl(settings.bucket_lookup_dir / f"{gid}.jsonl")
            lookups[gid] = [r for r in rows if r["bucket_id"] in buckets]
        return [window for lookup in lookups[gid]
                if (window := _intersect_window(record, lookup, q.coarseness_factor))]

    for record in index:
        variant = variants.get(record["dataset_variant_id"])
        if not variant or record["variable"] != q.variable or record.get("stale"):
            continue
        meta = variant["variables"][q.variable]
        native = meta["source_temporal_resolution"]
        resolution = record.get("cadence") or RESOLUTIONS.get(
            record["temporal_resolution"], native
        )
        # A month/year label can precede a query intersecting its interval.
        start = datetime.fromisoformat(record["time_start"])
        end = datetime.fromisoformat(record["time_end"])
        if start >= stop or _next_time_label(end, resolution) <= q.time_start:
            continue
        if windows := windows_for(record):
            matches.append(dict(
                record, repository=q.repository, dataset=q.dataset,
                additional_parameters=q.additional_parameters,
                source_temporal_resolution=native, cadence=resolution,
                units=meta.get("units"), spatial_resolution=meta.get("spatial_resolution"),
                aggregation=meta.get("aggregation", "average"),
                query_windows=windows,
            ))
    coverage, warnings = [], []
    if not refine:
        groups = _group_partitions(tuple(matches))
    else:
        def refine_matches():
            groups = _group_partitions(tuple(matches))
            return groups, [refine_group(q, g, settings, approximate) for g in groups]

        def needs_data():
            return not coverage or any(item.miss_set for item in coverage)

        # Prefer published products, then retained statistics for the same dataset.
        groups, coverage = refine_matches()
        if needs_data():
            extra = [dict(row, query_windows=windows)
                     for row in retained_blocks(q, settings, index)
                     if (windows := windows_for(row))]
            if extra:
                matches.extend(extra)
                groups, coverage = refine_matches()
        if needs_data() and is_combined(q, settings):
            extra = list(local_combined(q, settings, matches))
            if extra:
                matches.extend(extra)
                groups, coverage = refine_matches()
        matches = []
        for item in coverage:
            selected = {c.block for s in item.layout.selections for c in s.inputs}
            matches.extend(item.group.blocks[i] for i in sorted(selected))
            warnings.extend(item.warnings)
    missing = frozenset()
    grid = domain_grid(q, settings) if refine and not groups else None
    if not groups and (grid is None or requested_mask(grid, q).any()):
        warnings.append("No usable products overlap the requested region and time.")
        missing = frozenset({("region", q.time_start)})
    return QueryPlan(q, requested, index, buckets, tuple(matches), groups,
                     CoverageResult(tuple(coverage), missing, tuple(dict.fromkeys(warnings))))
