"""Record committed source work in the catalog and operator metrics in an append-only CSV."""

from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import os

from storage.catalog_store import open_catalog


COLUMNS = (
    "event_type phase batch_id status jsonl_line archive_path_514 mounted_path_513 "
    "source_revision dataset canonical_variable selectors grid_id native_window "
    "start_utc stop_utc_exclusive policy resolved_native_year estimated_source_seconds "
    "estimated_managed_source_bytes phase_reserved_combined_and_weights_bytes "
    "estimated_peak_scratch_bytes quota_free_before filesystem_free_before catalog_bytes_before "
    "managed_bytes_before actual_wall_seconds extraction_seconds actual_source_seconds actual_combination_seconds "
    "peak_scratch_bytes managed_bytes_after storage_delta_bytes catalog_bytes_after "
    "quota_free_after filesystem_free_after combined_partitions source_status "
    "combination_status verification_status updated_utc last_error"
).split()


def record_publication(staged, batch_id, phase):
    """Publish the batch identity atomically with its partitions, even if CSV logging fails."""
    with open_catalog(staged, write=True) as catalog:
        catalog.db.execute("""CREATE TABLE IF NOT EXISTS initialization_batches (
            batch_id TEXT PRIMARY KEY, phase INTEGER NOT NULL) WITHOUT ROWID""")
        catalog.db.execute("INSERT INTO initialization_batches VALUES (?, ?)", (batch_id, phase))


def committed(settings):
    """Reject unrelated managed data instead of guessing coverage from tile envelopes."""
    with open_catalog(settings) as catalog:
        if catalog.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='initialization_batches'"
        ).fetchone():
            return dict(catalog.db.execute("SELECT batch_id, phase FROM initialization_batches"))
        if catalog.has_support() or catalog.partition_count():
            raise ValueError("Initialization requires a fresh store or a previous initialization run")
        return {}


class Progress:
    """Keep only the latest status for each stable batch and phase in memory."""

    def __init__(self, root):
        self.path = root / "initialization" / "progress.csv"
        self.latest = {}
        self.dirty = set()
        self.last = None
        self.year = None
        self.measured = defaultdict(Counter)
        if self.path.is_file():
            with self.path.open(encoding="utf-8", newline="") as stream:
                rows = csv.DictReader(stream)
                if rows.fieldnames != COLUMNS:
                    raise ValueError(f"Unexpected progress header in {self.path}")
                for row in rows:
                    if row["last_error"] is None or None in row:
                        raise ValueError(f"Incomplete progress record in {self.path}")
                    self._observe(row)

    def _observe(self, row):
        phase = int(row["phase"])
        if row["status"] == "published":
            totals = self.measured[row["dataset"], row["grid_id"]]
            for field in ("actual_wall_seconds", "estimated_source_seconds", "storage_delta_bytes",
                          "estimated_managed_source_bytes"):
                totals[field] += float(row.get(field) or 0)
        if row.get("resolved_native_year"):
            self.year = int(row["resolved_native_year"])
        if row["event_type"] == "phase_combination" and row["status"] == "verified":
            self.dirty.discard(phase)
        elif row["status"] in {"published", "reconciled"} or row["event_type"] == "phase_combination":
            self.dirty.add(phase)
        self.latest[row["batch_id"]] = row["status"]
        self.last = row

    def append(self, event, status, **extra):
        """Flush each transition before carrying on with the next operation."""
        row = dict(event, **extra, status=status, updated_utc=datetime.now(timezone.utc).isoformat())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, COLUMNS)
            if not stream.tell():
                writer.writeheader()
            writer.writerow(row)
            stream.flush()
            os.fsync(stream.fileno())
        self._observe(row)

    def report(self):
        if not self.last:
            print("No initialization events.")
            return
        print("Latest states:", dict(Counter(self.latest.values())))
        print("Phases awaiting combination:", sorted(self.dirty))
        for (dataset, grid), costs in self.measured.items():
            print(f"{dataset} grid {grid[:8]} source actual / estimate: "
                  f"{costs['actual_wall_seconds']:.1f} / {costs['estimated_source_seconds']:.1f} s, "
                  f"{costs['storage_delta_bytes']/1e9:.4f} / "
                  f"{costs['estimated_managed_source_bytes']/1e9:.4f} GB")
        print("Last event:", {k: v for k, v in self.last.items() if v})
        print("Progress:", self.path)
