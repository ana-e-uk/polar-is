"""Concurrency-safe helpers for the downloaded-data work queue."""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, nullcontext
import fcntl
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Callable, Iterator


class DownloadedManifestChangedError(RuntimeError):
    """Raised when records selected earlier no longer exist in the queue."""


@contextmanager
def downloaded_manifest_lock(path: Path) -> Iterator[None]:
    """Serialize readers and writers that participate in queue management."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """Read one record at a time so long query logs need no in-memory copy."""
    if not path.exists():
        return
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(
                    f"Invalid JSON in {path} at line {line_number}: {error}"
                ) from error
            if not isinstance(record, dict):
                raise ValueError(
                    f"Expected a JSON object in {path} at line {line_number}"
                )
            yield record


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return list(iter_jsonl(path))


def _write_jsonl_atomically(
    path: Path, records: list[dict[str, Any]]
) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".partial",
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        with temporary.open("w", encoding="utf-8") as file:
            for record in records:
                json.dump(record, file, sort_keys=True)
                file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _record_key(record: dict[str, Any]) -> str:
    return json.dumps(
        record,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def append_downloaded_record(path: Path, record: dict[str, Any]) -> None:
    """Append one record without racing a queue rewrite."""
    with downloaded_manifest_lock(path):
        with path.open("a", encoding="utf-8") as file:
            json.dump(record, file)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())


def consume_downloaded_records(
    path: Path,
    consumed: list[dict[str, Any]],
    *,
    normalize: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    manifest_locked: bool = False,
) -> list[dict[str, Any]]:
    """Atomically remove exact record occurrences and preserve newer rows."""
    normalize = normalize or (lambda record: record)
    wanted = Counter(_record_key(normalize(record)) for record in consumed)

    lock = nullcontext() if manifest_locked else downloaded_manifest_lock(path)
    with lock:
        current = _read_jsonl(path)
        remaining: list[dict[str, Any]] = []
        for record in current:
            key = _record_key(normalize(record))
            if wanted[key]:
                wanted[key] -= 1
            else:
                remaining.append(record)

        missing = sum(wanted.values())
        if missing:
            raise DownloadedManifestChangedError(
                f"{missing} selected downloaded record(s) disappeared or "
                "changed before they could be consumed"
            )

        _write_jsonl_atomically(path, remaining)
        return remaining
