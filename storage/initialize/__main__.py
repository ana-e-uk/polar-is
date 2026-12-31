"""Run with python -m storage.initialize. Writing commands require --execute."""

import argparse
from collections import Counter
from dataclasses import replace
import math
import os
from pathlib import Path
import sys

from polaris.config import get_settings
from storage.ingest_data.ingest_data import IngestionStateError, InsufficientStorageError
from storage.initialize.driver import Limits, retry_combination, run
from storage.initialize.preflight import inspect_plan
from storage.initialize.progress import Progress
from storage.initialize.schedule import read_schedule

GB = 1_000_000_000


def _gb(text):
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("Expected nonnegative decimal GB")
    return int(value * GB)


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "check", "pilot", "run", "status", "retry-combination"))
    parser.add_argument("--manifest", type=Path, default=Path("initialization/inventory.jsonl"))
    parser.add_argument("--schedule", type=Path, default=Path("initialization/phases.csv"))
    parser.add_argument("--archive", type=Path, default=Path("/mnt/polaris-514"))
    parser.add_argument("--store", type=Path, help="production root, required for writes and status")
    parser.add_argument("--phase", type=int, action="append", help="restrict check or run, repeatable")
    parser.add_argument("--hold", type=int, action="append", default=[], help="exclude a JSONL line, repeatable")
    parser.add_argument("--pilot", action="store_true", help="check, status or recovery for the isolated pilot")
    parser.add_argument("--require-mount", action="store_true", help="require an actual archive mount point")
    parser.add_argument("--total-gb", type=_gb, default=771 * GB)
    parser.add_argument("--limit-gb", type=_gb, default=750 * GB)
    parser.add_argument("--other-gb", type=_gb, default=0, help="quota used outside managed data")
    parser.add_argument("--reserve-gb", type=_gb, default=20 * GB, help="pending phase combination and weights")
    parser.add_argument("--margin", type=float, default=1.15, help="source growth safety factor")
    parser.add_argument("--max-batches", type=int, help="pause after this many new source batches")
    parser.add_argument("--accept-rollover", action="store_true", help="continue after reviewing the UTC year change")
    parser.add_argument("--execute", action="store_true", help="enable pilot, run or retry-combination")
    return parser


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    write = args.command in {"pilot", "run", "retry-combination"}
    pilot = args.command == "pilot" or args.pilot
    if args.execute != write:
        parser.error("Only pilot, run and retry-combination accept and require --execute")
    if args.pilot and args.command not in {"status", "check", "retry-combination"}:
        parser.error("--pilot is for check, status or retry-combination")
    if pilot and (args.phase or args.hold):
        parser.error("The pilot requires all its prescribed selections")
    if (write or args.command == "status") and not args.store:
        parser.error("Specify --store explicitly")
    if args.max_batches is not None and args.max_batches < 1:
        parser.error("--max-batches must be positive")
    if args.max_batches is not None and args.command != "run":
        parser.error("--max-batches applies only to production runs")
    if args.margin < 1 or not math.isfinite(args.margin):
        parser.error("--margin must be finite and at least one")
    if args.other_gb >= args.total_gb:
        parser.error("Other usage must be less than the total allocation")
    if not 0 <= args.reserve_gb < args.limit_gb <= args.total_gb:
        parser.error("Expected reserve < limit <= total GB")
    archive = args.archive.expanduser().resolve()
    store = (args.store or Path(os.environ.get("POLARIS_DATA_ROOT", "storage/data"))).expanduser().resolve()
    if store == store.parent:
        parser.error("Choose a dedicated directory for Polaris data")
    if pilot:
        store = store.with_name(store.name + ".pilot")
    if args.command == "status":
        Progress(store).report()
        return 0
    if archive.is_relative_to(store) or store.is_relative_to(archive):
        parser.error("Archive and managed store must be separate directories")
    previous_root = os.environ.get("POLARIS_DATA_ROOT")
    os.environ["POLARIS_DATA_ROOT"] = str(store)
    try:
        settings = get_settings.__wrapped__()
    finally:
        if previous_root is None:
            del os.environ["POLARIS_DATA_ROOT"]
        else:
            os.environ["POLARIS_DATA_ROOT"] = previous_root
    settings = replace(settings, access=dict(settings.access, total_storage_bytes=args.total_gb,
                                           storage_bytes=args.limit_gb, storage_limit_percent=100))
    if settings.catalog_db.parent != store:
        parser.error("Unexpected store configuration")
    limits = Limits(args.reserve_gb, args.other_gb, args.margin, args.max_batches, args.require_mount)
    if args.command == "retry-combination":
        retry_combination(settings, limits)
        return 0
    spans = read_schedule(args.manifest, args.schedule, archive, settings)
    if pilot:
        from .pilot import select_pilot
        spans = select_pilot(spans)
    if set(args.hold) - {s.line for s in spans} or set(args.phase or []) - {s.phase for s in spans}:
        parser.error("Unknown phase or held line")
    spans = [s for s in spans if s.line not in args.hold and (not args.phase or s.phase in args.phase)]
    if not spans:
        parser.error("No selections remain")
    print(f"{len(spans)} spans, {len({s.line for s in spans})} selections, "
          f"{len({s.path for s in spans})} files. Spans by phase: {dict(Counter(s.phase for s in spans))}")
    if args.hold:
        print("Excluded lines:", args.hold)
    if args.command == "plan":
        return 0
    if args.require_mount and not archive.is_mount():
        parser.error(f"Archive mount is unavailable: {archive}")
    if not archive.is_dir() or any(not s.path.resolve().is_relative_to(archive) for s in spans):
        parser.error("Missing archive directory or source path outside archive")
    print(f"Archive {archive} | managed store {store} | limit {args.limit_gb / GB:g} GB")
    if args.command == "check":
        inspect_plan(spans, settings, forecast=True)
        print("Read-only preflight complete.")
        return 0
    counts = run(spans, settings, archive, limits, pilot=pilot, accept_rollover=args.accept_rollover)
    print(counts, flush=True)
    if counts["deferred"]:
        print("Some source windows were deferred by capacity limits. Review progress.csv.")
        return 3
    if counts["paused"]:
        print("Paused at the requested batch limit. Repeat this command to resume.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, IngestionStateError, InsufficientStorageError) as error:
        sys.exit(str(error))
