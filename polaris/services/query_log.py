"""Record demand once for every submitted query, including admission failures."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4


QUERY_CLIENTS = frozenset({"api", "cli", "interface"})


def normalize_query_client(value: str | None) -> str:
    """Return a known query origin, defaulting unlabelled clients to the API."""
    client = (value or "api").strip().lower()
    return client if client in QUERY_CLIENTS else "api"


def append_query_log(
    path: Path,
    *,
    job_id: str,
    client: str,
    owner: str,
    outputs: tuple[str, ...],
    query: dict[str, Any],
    accepted: bool = True,
    local_only: bool = False,
    submitted_at: datetime | None = None,
) -> None:
    """Append one complete JSON record using a single operating-system write."""
    timestamp = submitted_at or datetime.now(timezone.utc)
    record = {
        "job_id": job_id,
        "accepted": accepted,
        "submitted_at": timestamp.astimezone(timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "client": normalize_query_client(client),
        "owner": owner,
        "outputs": list(outputs),
        "query": query,
    }
    if local_only:
        record["local_only"] = True
    line = (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode(
        "utf-8"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o640)
    try:
        written = os.write(descriptor, line)
        if written != len(line):
            raise OSError(f"Incomplete query-log write: {written} of {len(line)} bytes")
    finally:
        os.close(descriptor)


def log_rejected_request(settings, body, *, owner, client):
    """Keep the attempted query even when no job could be created."""
    body = body if isinstance(body, dict) else {}
    query = body.get("query")
    outputs = body.get("outputs")
    append_query_log(
        settings.query_log, job_id=uuid4().hex, owner=owner, client=client, accepted=False,
        local_only=body.get("local_only") is True,
        query=query if isinstance(query, dict) else {},
        outputs=tuple(outputs) if isinstance(outputs, (list, tuple)) else (),
    )
