"""Run bounded source batches in order and combine exactly at phase boundaries."""

from collections import deque
from dataclasses import asdict, dataclass, replace
from itertools import groupby
import json
from math import ceil
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from time import perf_counter

from storage import hierarchy
from storage.catalog import stable_128_bit_id
from storage.catalog_store import open_catalog
from storage.ingest_data.combine_data import combine_published
from storage.ingest_data.incremental import ingest_batch, source_identity
from storage.ingest_data.ingest_data import (
    DISK_SPACE_MULTIPLIER, InsufficientStorageError, _ingestion_lock, check_data,
    check_disk_capacity, prep_storage, validate_existing_store, verify_standardize,
)
from storage.ingest_data.product_partitions import dataset_variant_identity
from storage.ingest_data.publication import staged_store
from storage.ingest_data.standardize import standardize
from storage.ingest_data.windows import aligned_tiles
from storage.limits import storage_budget, storage_bytes

from .preflight import cell_count, estimate, inspect_plan, labels
from .progress import Progress, committed, record_publication
from .schedule import batches, split
from .source import inspect_source, stage_slice


# Even one tile needs a continuation file (34 kB in the shared estimator).
_MINIMUM_HEADROOM = 32 * 1024


@dataclass(frozen=True)
class Limits:
    reserve: int
    other: int
    margin: float = 1.15
    max_batches: int | None = None
    require_mount: bool = False


def _usage(settings, limits, when):
    """Count the local installation and scratch allowance separately from managed storage."""
    root = settings.products_dir.parent
    budget = storage_budget(settings)
    return {f"managed_bytes_{when}": budget.current_data_bytes,
            f"catalog_bytes_{when}": settings.catalog_db.stat().st_size if settings.catalog_db.exists() else 0,
            f"quota_free_{when}": budget.total_storage_bytes - limits.other - budget.current_data_bytes,
            f"filesystem_free_{when}": shutil.disk_usage(root).free}


def _event(span, source, batch, archive, year):
    """Identify the actual source, crop, calendar interval and retention rules across retries."""
    record = source.record
    relative = Path("/data") / span.path.relative_to(archive)
    key = dict(archive_path_514=str(relative), source_revision=source.revision,
               dataset=record["dataset"], canonical_variable=source.canonical,
               selectors=json.dumps(record["additional_parameters"], sort_keys=True),
               grid_id=source.grid_id, native_window=json.dumps(asdict(batch.window)),
               start_utc=batch.start.isoformat(), stop_utc_exclusive=batch.stop.isoformat(),
               policy=json.dumps({k: record[k] for k in ("levels", "aggregation", "temporal_resolution")},
                                 sort_keys=True))
    identity = stable_128_bit_id(dict(key, repository=record["repository"]))
    return dict(key, batch_id=identity, phase=span.phase, event_type="source_batch",
                mounted_path_513=str(span.path), jsonl_line=span.line, resolved_native_year=year)


def _price(event, settings, source, times, window, limits):
    """Allow for staging, decoded fields, the catalog snapshot and the whole pending phase."""
    event.update(_usage(settings, limits, "before"), phase_reserved_combined_and_weights_bytes=limits.reserve)
    budget = storage_budget(settings, used=event["managed_bytes_before"])
    free = min(event["quota_free_before"], event["filesystem_free_before"])
    if min(free - event["catalog_bytes_before"], budget.storage_limit_bytes - budget.current_data_bytes) <= limits.reserve:
        return False
    with open_catalog(settings) as catalog:
        reuse = any(r["grid_id"] == source.grid_id for r in catalog.grids())
    cost = estimate(source, times, window, reuse_grid=reuse, reuse_catalog=settings.catalog_db.exists())
    growth = cost["estimated_added_bytes"]
    raw = len(times) * cell_count(window) * source.itemsize + source.grid.nbytes
    working = ceil((1 + DISK_SPACE_MULTIPLIER) * raw + growth * limits.margin)
    event.update(estimated_source_seconds=cost["estimated_seconds"], estimated_managed_source_bytes=growth)
    event["estimated_peak_scratch_bytes"] = working + event["catalog_bytes_before"]
    return (event["estimated_peak_scratch_bytes"] + limits.reserve <= free and
            budget.current_data_bytes + ceil(growth * limits.margin) + limits.reserve <= budget.storage_limit_bytes)


def _verify_tiles(catalog, source, times, window):
    """Check the touched grid tiles and months against catalog support before confirming a batch."""
    shape = source.grid.sizes["y"], source.grid.sizes["x"]
    record = dict(source.record, variable=source.canonical, grid_id=source.grid_id)
    expected = {source_identity(tile.apply(record))
                for tile, _ in aligned_tiles(window, shape, source.buckets, source.settings)}
    months = set(times.to_period("M").astype(str))
    rows = catalog.support(variant=dataset_variant_identity(record)[0], variable=source.canonical,
                           first=min(months), last=max(months), flags_only=True,
                           windows=[(window.y, window.bottom, window.x, window.right)])
    available = {(r["series_id"], r["month"]) for r in rows}
    if not expected or any((s, m) not in available for s in expected for m in months):
        raise ValueError("Missing continuation coverage for this source batch. Audit the store.")


def _publish(settings, source, times, window, event, limits, priced_month):
    """Run Polaris validation and staging on a private slice, without consuming the archive or queue."""
    with TemporaryDirectory(prefix="initialization-", dir=settings._downloaded.parent) as temp:
        work = Path(temp)
        started = perf_counter()
        record = stage_slice(source, times, window, work)
        event["extraction_seconds"] = round(perf_counter() - started, 3)
        records, size = check_data([dict(record, keep_source=True)], settings)
        required, _ = check_disk_capacity(size, settings)
        local_bytes = sum(p.stat().st_size for p in work.iterdir())
        if required + local_bytes + limits.reserve > event["quota_free_before"]:
            raise InsufficientStorageError("Staging would exceed remaining quota")
        scratch = replace(settings, _standardized=work, standardized_data_=work / "standardized.jsonl")
        standardize(records, work, scratch.standardized_data_, settings=scratch)
        checked = verify_standardize(1, scratch)
        # Only this stage can publish a batch. A failed attempt discards its private intermediates.
        with staged_store(settings) as staged:
            ingest_batch(checked, staged)
            with open_catalog(staged) as catalog:
                _verify_tiles(catalog, source, times, window)
            if hierarchy.current_utc_month() != priced_month:
                raise ValueError("UTC month changed while staging. Recheck retention before resuming.")
            record_publication(staged, event["batch_id"], event["phase"])
            event["peak_scratch_bytes"] = (
                sum(p.stat().st_size for p in work.iterdir())
                + sum(p.stat().st_size for p in staged.products_dir.parent.rglob("*")
                      if p.is_file() and p.stat().st_nlink == 1)
            )
            if event["peak_scratch_bytes"] + limits.reserve > event["quota_free_before"]:
                raise InsufficientStorageError("Measured staging exceeds remaining quota")
            total = storage_bytes(staged) + limits.reserve
            if total > storage_budget(settings, used=0).storage_limit_bytes:
                raise InsufficientStorageError("Insufficient space for the pending phase combination")


def _finish_phase(settings, progress, phase, limits):
    """Retry only the pending combination after a phase-end failure."""
    event = dict(event_type="phase_combination", phase=phase, batch_id=f"phase-{phase}",
                 phase_reserved_combined_and_weights_bytes=limits.reserve,
                 **_usage(settings, limits, "before"))
    start = perf_counter()
    progress.append(event, "running", combination_status="running")
    try:
        before = event["managed_bytes_before"]
        free = min(event["quota_free_before"], event["filesystem_free_before"])
        available = free - event["catalog_bytes_before"]
        if available < limits.reserve:
            raise InsufficientStorageError("Insufficient quota or workspace for the combination reserve and snapshot")
        ceiling = min(before + available, storage_budget(settings, used=before).storage_limit_bytes)
        bounded = replace(settings, access=dict(settings.access, storage_bytes=ceiling))
        result = combine_published(bounded)
        with open_catalog(settings) as catalog:
            if catalog.db.execute("SELECT 1 FROM combination_pending LIMIT 1").fetchone():
                raise ValueError("Combination still pending")
        after = _usage(settings, limits, "after")
        seconds = round(perf_counter() - start, 3)
        progress.append(event, "verified", **after, actual_combination_seconds=seconds,
                        actual_wall_seconds=seconds, combined_partitions=len(result),
                        storage_delta_bytes=after["managed_bytes_after"] - before,
                        combination_status="complete", verification_status="verified")
        print(f"Phase {phase}: verified, {len(result)} Combined partitions updated", flush=True)
    except Exception as error:
        progress.append(event, "failed", combination_status="failed", last_error=str(error))
        raise


def _load_span(span, revision, settings, archive, limits, progress, receipts, year, counts):
    """Preserve split decisions on restart so a partial batch is never replayed as a whole."""
    source = inspect_source(span.record, settings)
    if source.revision != revision:
        raise ValueError(f"Line {span.line} changed after preflight")
    queue = deque(batches(span, source, settings))
    while queue:
        batch = queue.popleft()
        times = labels(source, batch)
        event = _event(span, source, batch, archive, year)
        key = event["batch_id"]
        status = progress.latest.get(key)
        if key in receipts:
            with open_catalog(settings) as catalog:
                _verify_tiles(catalog, source, times, batch.window)
            if status not in {"published", "reconciled"}:
                progress.append(event, "reconciled", verification_status="verified",
                                source_status="published", combination_status="pending")
            counts["skipped"] += 1
            continue
        if status in {"published", "reconciled"}:
            raise ValueError("Ledger entry has no matching catalog publication. Audit before retrying.")
        if status == "split":
            children = split(batch, source, settings)
            if not children:
                raise ValueError("Stored split no longer matches the source")
            queue.extendleft(reversed(children))
            continue
        if counts["published"] == limits.max_batches:
            return False
        priced_month = hierarchy.current_utc_month()
        if priced_month.year != year:
            raise ValueError("UTC year changed. Review retention before restarting.")
        if progress.dirty - {span.phase}:
            raise ValueError(f"Resume unfinished phase {sorted(progress.dirty)} first")
        started = perf_counter()
        try:
            if limits.require_mount and not archive.is_mount():
                raise ValueError(f"Archive mount is unavailable: {archive}")
            if not _price(event, settings, source, times, batch.window, limits):
                raise InsufficientStorageError("Estimated managed growth or workspace exceeds budget")
            progress.append(event, "running", source_status="running")
            print(f"Phase {span.phase}, line {span.line}: {source.canonical} "
                  f"{batch.start.date()} to {batch.stop.date()} exclusive {batch.window}", flush=True)
            _publish(settings, source, times, batch.window, event, limits, priced_month)
        except InsufficientStorageError as error:
            # When the reserve alone consumes all headroom, even a single tile cannot fit.
            budget = storage_budget(settings)
            workspace = min(event["quota_free_before"], event["filesystem_free_before"]) - event["catalog_bytes_before"]
            room = min(budget.storage_limit_bytes - budget.current_data_bytes, workspace)
            if room < limits.reserve + _MINIMUM_HEADROOM:
                progress.append(event, "deferred", source_status="deferred", last_error=str(error))
                counts["deferred"] += 1
                return False
            can_slice = workspace - limits.reserve > (1 + DISK_SPACE_MULTIPLIER) * source.grid.nbytes
            children = split(batch, source, settings) if can_slice else ()
            action = "split" if children else "deferred"
            progress.append(event, action, source_status=action, last_error=str(error))
            if not children:
                counts["deferred"] += 1
            queue.extendleft(reversed(children))
            continue
        except Exception as error:
            progress.append(event, "failed", source_status="failed", last_error=str(error))
            raise
        after = _usage(settings, limits, "after")
        elapsed = round(perf_counter() - started, 3)
        delta = after["managed_bytes_after"] - event["managed_bytes_before"]
        progress.append(event, "published", **after, actual_wall_seconds=elapsed,
                        actual_source_seconds=round(elapsed - event["extraction_seconds"], 3),
                        storage_delta_bytes=delta,
                        source_status="published", combination_status="pending",
                        verification_status="verified")
        receipts[key] = span.phase
        counts["published"] += 1
        print(f"Published {key}: {delta:+,} bytes in {elapsed}s, "
              f"{after['managed_bytes_after']:,} managed bytes", flush=True)
    return True


def _retry_pending(settings, progress, limits):
    """Retry a failed or interrupted phase publication without opening any archive files."""
    pending = [p for p in progress.dirty if progress.latest.get(f"phase-{p}") in {"failed", "running"}]
    for phase in pending:
        _finish_phase(settings, progress, phase, limits)
    return len(pending)


def retry_combination(settings, limits):
    """Allow recovery from a phase-end failure even while the archive is offline."""
    if not settings.combined_dataset.get("enabled"):
        raise ValueError("Enable the Combined dataset to retry")
    with _ingestion_lock(settings):
        progress = Progress(settings.products_dir.parent)
        if not committed(settings) or not _retry_pending(settings, progress, limits):
            raise ValueError("No interrupted phase-end combination to retry")


def run(spans, settings, archive, limits, *, pilot=False, accept_rollover=False):
    """Own the ingestion lock for the run and leave any paused phase pending."""
    if not settings.combined_dataset.get("enabled"):
        raise ValueError("Enable the Combined dataset for phase-end checks")
    year = hierarchy.current_utc_year()
    root = settings.products_dir.parent
    counts = dict(published=0, skipped=0, deferred=0, paused=False)
    with _ingestion_lock(settings):
        prep_storage(settings)
        progress = Progress(root)
        receipts = committed(settings)
        if receipts and not progress.last:
            raise ValueError("Initialization history missing. Restore the corresponding progress.csv.")
        if any((phase == 0) != pilot for phase in receipts.values()):
            raise ValueError("Pilot and production must use separate stores")
        # A crash between catalog publication and CSV logging still leaves queued work.
        progress.dirty.update(phase for key, phase in receipts.items()
                              if progress.latest.get(key) not in {"published", "reconciled"})
        if progress.dirty - {s.phase for s in spans}:
            raise ValueError(f"Resume unfinished phase {sorted(progress.dirty)} first")
        if progress.year is not None and progress.year != year and not accept_rollover:
            raise ValueError("UTC year differs from prior run. Review native retention and use --accept-rollover.")
        _retry_pending(settings, progress, limits)
        revisions = inspect_plan(spans, settings)
        for phase, grouped in groupby(spans, key=lambda span: span.phase):
            for span in grouped:
                if not _load_span(span, revisions[span.line], settings, archive, limits, progress,
                                  receipts, year, counts):
                    if counts["published"] == limits.max_batches:
                        counts["paused"] = True
                    elif phase in progress.dirty:
                        _finish_phase(settings, progress, phase, limits)
                    return counts
            if phase in progress.dirty:
                _finish_phase(settings, progress, phase, limits)
        if pilot and not counts["deferred"]:
            from .pilot import verify_pilot
            event = dict(event_type="pilot_validation", phase=0, batch_id="pilot-validation")
            progress.append(event, "running")
            try:
                validate_existing_store(settings)
                verify_pilot(settings, spans)
            except Exception as error:
                progress.append(event, "failed", verification_status="failed", last_error=str(error))
                raise
            progress.append(event, "verified", verification_status="verified")
            print("Pilot store audit and query checks passed.", flush=True)
    return counts
