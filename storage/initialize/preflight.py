"""Read-only archive checks and estimates shared with the sequential loader."""

from collections import defaultdict
from math import ceil
from pathlib import Path

from storage.catalog_store import open_catalog
from storage.grid_topology import domain_key
from storage.hierarchy import FIXED_STEPS
from storage.ingest_data.estimate import estimate_ingestion
from storage.ingest_data.incremental import combination_parameters
from storage.ingest_data.product_partitions import dataset_variant_identity
from storage.initialize.source import inspect_source


def labels(source, interval):
    """Select provider timestamps within a half-open UTC interval, preserving gaps."""
    start, stop = source.times.searchsorted([interval.start, interval.stop])
    return source.times[start:stop]


def cell_count(window):
    return (window.bottom - window.y) * (window.right - window.x)


def estimate(source, times, window, *, reuse_grid, reuse_catalog):
    """Price the requested subset and its levels, counting only one selected field."""
    fraction = len(times) * cell_count(window) / (len(source.times) * cell_count(source.window))
    raw = ceil(source.input_bytes * fraction)
    return estimate_ingestion(
        raw, source.grid, times, source.record["temporal_resolution"], source.record,
        settings=source.settings, buckets=source.buckets, crop=window,
        reuse_grid=reuse_grid, reuse_catalog=reuse_catalog,
    )


def _compatible(fields, record, grid_id, phase_seconds):
    """Reject a conflicting grid, temporal phase or quantity before any source is published."""
    key = (record["repository"], record["dataset"])
    for other in fields:
        if domain_key(other) == domain_key(record) and other["grid_id"] != grid_id:
            raise ValueError("Canonical grid differs within a dataset domain")
        if other["variable"] != record["variable"]:
            continue
        if other["additional_parameters"] == record["additional_parameters"] and (
            other["repository"], other["dataset"]
        ) == key and (other["temporal_resolution"], other["phase_seconds"]) != (
            record["temporal_resolution"], phase_seconds
        ):
            raise ValueError("Conflicting native cadence or label alignment")
        if combination_parameters(other) == combination_parameters(record) and (
            record["units"], record["aggregation"]
        ) != (other["units"], other["aggregation"]):
            raise ValueError(
                f"Incompatible {record['variable']} units or aggregation with {other['dataset']} "
                f"({other['units']} vs {record['units']}). Hold the incompatible selection."
            )
    fields.append(dict(record, grid_id=grid_id, phase_seconds=phase_seconds))


def inspect_plan(spans, settings, *, forecast=False):
    """Inspect each file selection once and retain only its revision for the execution pass."""
    with open_catalog(settings) as catalog:
        fields = [r for r in catalog.variables() if not r.get("combined")]
    grids = {f["grid_id"] for f in fields}
    grouped = defaultdict(list)
    for span in spans:
        grouped[span.line].append(span)
    previous = defaultdict(list)
    revisions = {}
    totals = defaultdict(lambda: [0, 0])
    errors = []
    for line, selections in grouped.items():
        try:
            source = inspect_source(selections[0].record, settings)
            if source.canonical != selections[0].variable:
                raise ValueError("Resolved field differs from the requested canonical variable")
            record = dict(source.record, variable=source.canonical, units=source.units)
            _compatible(fields, record, source.grid_id, source.phase_seconds)
            key = dataset_variant_identity(record)[0], source.canonical
            selected = 0
            for span in selections:
                times = labels(source, span)
                if times.empty:
                    raise ValueError(f"no observations in phase {span.phase} interval")
                selected += len(times)
                if times[0].normalize() != span.start or times[-1].normalize() != span.stop - FIXED_STEPS["1D"]:
                    print(f"Line {line}: observed coverage in phase {span.phase} is "
                          f"{times[0]} to {times[-1]} UTC. Check scheduled boundaries.")
                for other, window, earlier in previous[key]:
                    if window.intersection(source.window) and times[0] <= earlier[-1] and (
                        earlier[0] <= times[-1] and len(times.intersection(earlier))
                    ):
                        raise ValueError(f"overlaps line {other} for the same variable and selectors")
                previous[key].append((line, source.window, times))
                if forecast:
                    cost = estimate(source, times, source.window, reuse_grid=source.grid_id in grids,
                                    reuse_catalog=bool(grids))
                    totals[span.phase][0] += cost["estimated_seconds"]
                    totals[span.phase][1] += cost["estimated_added_bytes"]
                grids.add(source.grid_id)
            cadence = record["temporal_resolution"]
            step = FIXED_STEPS.get(cadence)
            missing = (source.times[-1] - source.times[0]) // step + 1 - len(source.times) if step else "?"
            print(f"Line {line}: {record['dataset']}/{source.canonical} ({source.units}) "
                  f"{source.times[0]} to {source.times[-1]} UTC, {selected}/{len(source.times)} labels selected, "
                  f"{source.input_bytes:,} source bytes, "
                  f"{missing} internal gaps, grid {source.grid_id}, {Path(record['file_paths'][0]).name}",
                  flush=True)
            revisions[line] = source.revision
        except (OSError, ValueError, KeyError, TypeError) as error:
            errors.append(f"Line {line}: {error}")
    if errors:
        raise ValueError("Archive preflight failed:\n" + "\n".join(errors))
    for phase, (seconds, size) in sorted(totals.items()):
        print(f"Phase {phase}: {seconds/3600:.2f} source hours, {size/1e9:.3f} GB before combination")
    return revisions
