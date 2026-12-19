"""Validate, retrieve and ingest an explicit batch into a v1 Polaris store."""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import socket
import sys
from collections import Counter
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import pandas as pd

from polaris.config import Settings, get_settings
from storage.bucket_lookup import read_bucket_lookup
from storage.catalog import (
    DatasetCatalogRecord,
    GridCatalogRecord,
    ProductIndexRecord,
)
from storage.grid_topology import add_grid_topology, canonical_grid
from storage.hierarchy import normalize_temporal_resolution, product_policy
from storage.ingest_data.aggregate_data import (
    aggregate_standardized_metadata,
    infer_native_temporal_resolution,
)
from storage.ingest_data.downloaded_manifest import (
    DownloadedManifestChangedError,
    consume_downloaded_records,
    downloaded_manifest_lock,
)
from storage.ingest_data.incremental import check_cadence, support_index
from storage.ingest_data.product_partitions import dataset_variant_identity, variable_metadata
from storage.ingest_data.standardize import (
    get_standard_var_name,
    inspect_grid,
    open_files,
    sort_lat_lon,
    standardize,
    validate_lat_lon,
)

DISK_SPACE_MULTIPLIER = 2.5
REQUIRED_FIELDS = {
    "file_paths",
    "repository",
    "dataset",
    "variable",
    "spatial_resolution",
    "temporal_resolution",
    "additional_parameters",
}
REQUEST_FIELDS = REQUIRED_FIELDS - {"file_paths"}


class IngestionStateError(RuntimeError):
    """Raised when a previous or incomplete ingestion needs attention."""


class InsufficientStorageError(RuntimeError):
    """Raised when the configured storage filesystem lacks working space."""


def _gibibytes(value: int) -> float:
    return value / 2**30


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"Invalid JSON in {path} at line {line_number}: {error}"
            ) from error
        if not isinstance(record, dict):
            raise ValueError(f"Expected a JSON object in {path} at line {line_number}")
        records.append(record)
    return records


def _normalize_record(record: dict[str, Any]) -> dict[str, Any]:
    result = dict(record)
    if "additional_parameters" not in result and "additional_params" in result:
        result["additional_parameters"] = result.pop("additional_params")
    if "file_paths" in result:
        paths = result["file_paths"]
        if not isinstance(paths, list) or not all(
            isinstance(path, (str, os.PathLike)) for path in paths
        ):
            raise ValueError("file_paths must be a list of path strings")
        result["file_paths"] = [str(path) for path in paths]
    return result


def _normalize_request(record: dict[str, Any]) -> dict[str, Any]:
    result = dict(record)
    if "additional_parameters" not in result and "additional_params" in result:
        result["additional_parameters"] = result.pop("additional_params")
    return result


def _read_data_to_manage(path: Path) -> list[dict[str, Any]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid JSON in {path}: {error}") from error

    if isinstance(value, dict) and "records" in value:
        value = value["records"]
    elif isinstance(value, dict):
        value = [value]

    if not isinstance(value, list) or not value:
        raise ValueError(f"{path} must contain a non-empty JSON record or record list")
    if not all(isinstance(record, dict) for record in value):
        raise ValueError(f"Every entry in {path} must be a JSON object")
    return [_normalize_request(record) for record in value]


def _record_matches_request(available: dict[str, Any], request: dict[str, Any]) -> bool:
    """Return whether an available record satisfies a pathless request."""
    return all(
        available.get(name) == value
        for name, value in request.items()
        if name not in {"aggregation", "levels", "remote"}
    )


def _validate_request(record: dict[str, Any], number: int) -> None:
    missing = REQUEST_FIELDS - record.keys()
    if missing:
        raise ValueError(f"Data-to-manage record {number} lacks {sorted(missing)}")
    if "file_paths" in record:
        raise ValueError(
            f"data_to_manage.json records must not contain file_paths; record {number} does"
        )
    for name in ("repository", "dataset", "variable", "temporal_resolution"):
        if not isinstance(record[name], str) or not record[name].strip():
            raise ValueError(f"Data-to-manage record {number} has invalid {name!r}")
    if not isinstance(record["additional_parameters"], dict):
        raise ValueError(
            f"Data-to-manage record {number} additional_parameters must be an object"
        )


def select_data_to_manage(
    settings: Settings,
    data_to_manage: Path | None = None,
    *,
    manifest_locked: bool = False,
    policies: dict | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Select downloaded records requested by a pathless batch file.

    Return the selected records and the unselected records that must remain in
    ``downloaded_data.jsonl`` after the selected batch succeeds. If no request
    file exists, select the entire downloaded queue.
    """
    lock = (
        nullcontext()
        if manifest_locked
        else downloaded_manifest_lock(settings.downloaded_data_)
    )
    with lock:
        downloaded = [
            _normalize_record(record) for record in _read_jsonl(settings.downloaded_data_)
        ]
    default_path = settings.products_dir.parent / "data_to_manage.json"
    request_path = Path(data_to_manage) if data_to_manage else default_path

    if not request_path.exists():
        if data_to_manage is not None:
            raise FileNotFoundError(f"Missing data-to-manage file: {request_path}")
        return downloaded, []

    requests = _read_data_to_manage(request_path)
    for number, record in enumerate(downloaded, start=1):
        _validate_record(record, number)
    selected_indices: set[int] = set()
    unavailable: list[str] = []

    for number, request in enumerate(requests, start=1):
        _validate_request(request, number)
        levels = product_policy(
            request, normalize_temporal_resolution(request["temporal_resolution"]), settings
        )
        remote_ids = None
        if "remote" in request:
            from storage.ingest_data.get_remote_data.get_remote_data import (
                plan_requests,
            )

            remote_ids = {part.request_id for part in plan_requests(request, settings)}
        matches = [
            index
            for index, record in enumerate(downloaded)
            if _record_matches_request(record, request)
            and (remote_ids is None or record.get("request_id") in remote_ids)
        ]
        if not matches:
            unavailable.append(
                f"record {number}: {request['repository']}/"
                f"{request['dataset']}/{request['variable']}"
            )
        if policies is not None:
            for i in matches:
                key = tuple(downloaded[i]["file_paths"])
                previous = policies.get(key)
                merged = set(levels)
                if previous and previous["aggregation"] != request["aggregation"]:
                    raise ValueError("Conflicting management policies for the same download")
                if previous:
                    cadence = normalize_temporal_resolution(request["temporal_resolution"])
                    merged.update(product_policy(previous, cadence, settings))
                policies[key] = {
                    "aggregation": request["aggregation"],
                    "levels": [level.to_dict() for level in sorted(merged)],
                }
        selected_indices.update(matches)

    if unavailable:
        details = "; ".join(unavailable)
        raise IngestionStateError(
            "Requested data have not been downloaded: no matching records "
            f"exist in downloaded_data.jsonl ({details}). Specify remote bounds to retrieve missing inputs."
        )

    selected = [record for index, record in enumerate(downloaded) if index in selected_indices]
    remaining = [
        record for index, record in enumerate(downloaded) if index not in selected_indices
    ]
    selected_paths = {
        Path(value).resolve() for record in selected for value in record["file_paths"]
    }
    remaining_paths = {
        Path(value).resolve() for record in remaining for value in record["file_paths"]
    }
    overlap = sorted(str(path) for path in selected_paths & remaining_paths)
    if overlap:
        raise IngestionStateError(
            "Selected and unselected downloaded records share source paths; "
            f"the batch cannot safely consume them: {overlap[:10]}"
        )
    print(
        f"Selected {len(selected)} downloaded record(s) requested by "
        f"{request_path}; {len(remaining)} record(s) will remain queued."
    )
    return selected, remaining


@contextmanager
def _ingestion_lock(settings: Settings):
    """Hold one process-wide ingestion lock for the configured storage root."""
    lock_directory = settings._downloaded.parent
    lock_directory.mkdir(parents=True, exist_ok=True)
    lock_path = lock_directory / "ingest_data.lock"
    token = uuid4().hex
    payload = {
        "token": token,
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        descriptor = os.open(
            lock_path,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o644,
        )
    except FileExistsError as error:
        try:
            details = lock_path.read_text(encoding="utf-8").strip()
        except OSError:
            details = "unreadable lock metadata"
        raise IngestionStateError(
            f"Another ingestion may be running; lock exists at {lock_path}. "
            f"Verify that its process has stopped before removing it. {details}"
        ) from error

    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(payload, file, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
    except BaseException:
        lock_path.unlink(missing_ok=True)
        raise
    try:
        yield lock_path
    finally:
        try:
            current = json.loads(lock_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            current = None
        if isinstance(current, dict) and current.get("token") == token:
            lock_path.unlink(missing_ok=True)


def _resolved_storage_path(storage_root: Path, relative_path: Any) -> Path:
    if not isinstance(relative_path, str) or not relative_path:
        raise IngestionStateError(
            f"Invalid relative path in storage metadata: {relative_path!r}"
        )
    root = storage_root.resolve()
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root):
        raise IngestionStateError(f"Storage metadata path escapes {root}: {relative_path}")
    return path


def validate_existing_store(
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """Validate an existing product index before consuming another batch."""
    settings = settings or get_settings()
    storage_root = settings.products_dir.parent
    index = _read_jsonl(settings.product_index)
    product_files = {
        path.resolve() for path in settings.products_dir.rglob("*") if path.is_file()
    }
    support = _read_jsonl(support_index(settings))
    for item in support:
        if not _resolved_storage_path(storage_root, item["relative_path"]).is_file():
            raise IngestionStateError(f"Missing continuation support for {item['series_id']}")
        if "block_path" in item:
            blocks = _resolved_storage_path(storage_root, item["block_path"])
            if not blocks.is_file() or blocks.stat().st_size != item["block_bytes"]:
                raise IngestionStateError(f"Missing or incomplete window fingerprints: {blocks}")
    if not index and not support:
        catalog_assets = {
            path.resolve()
            for path in (
                settings.datasets_catalog,
                settings.grids_catalog,
                *settings.grids_dir.rglob("*"),
                *settings.bucket_lookup_dir.rglob("*"),
            )
            if path.is_file() and path.stat().st_size > 0
        }
        orphaned_assets = product_files | catalog_assets
        if orphaned_assets:
            raise IngestionStateError(
                "Storage assets exist without a nonempty product index: "
                f"{sorted(str(path) for path in orphaned_assets)[:10]}"
            )
        return []

    datasets = _read_jsonl(settings.datasets_catalog)
    grids = _read_jsonl(settings.grids_catalog)
    if not datasets:
        raise IngestionStateError(
            f"Existing product index has no dataset catalog: {settings.datasets_catalog}"
        )
    if not grids:
        raise IngestionStateError(
            f"Existing product index has no grid catalog: {settings.grids_catalog}"
        )

    try:
        dataset_records = [DatasetCatalogRecord.from_dict(record) for record in datasets]
        grid_records = [GridCatalogRecord.from_dict(record) for record in grids]
        product_records = [ProductIndexRecord.from_dict(record) for record in index]
    except (TypeError, ValueError) as error:
        raise IngestionStateError(
            f"Invalid existing catalog or product-index record: {error}"
        ) from error

    dataset_ids = {record.dataset_variant_id for record in dataset_records}
    grid_ids = {record.grid_id for record in grid_records}
    series_ids = {item["series_id"] for item in support}
    for item in support:
        if (
            dataset_variant_identity(item)[0] not in dataset_ids
            or item["grid_id"] not in grid_ids
        ):
            raise IngestionStateError(
                "Continuation support references an unknown dataset or grid"
            )
    for record in product_records:
        if record.dataset_variant_id not in dataset_ids:
            raise IngestionStateError(
                "Product index references an unknown dataset variant: "
                f"{record.dataset_variant_id}"
            )
        if record.grid_id not in grid_ids:
            raise IngestionStateError(
                f"Product index references an unknown grid: {record.grid_id}"
            )

    indexed_paths = {
        _resolved_storage_path(storage_root, record.relative_path) for record in product_records
    }
    missing = sorted(str(path) for path in indexed_paths if not path.is_file())
    if missing:
        raise IngestionStateError(f"Existing index references missing products: {missing[:10]}")
    orphaned = sorted(str(path) for path in product_files - indexed_paths)
    if orphaned:
        raise IngestionStateError(f"Unindexed product files exist: {orphaned[:10]}")

    for grid in grid_records:
        grid_path = _resolved_storage_path(storage_root, grid.relative_path)
        if not grid_path.is_file():
            raise IngestionStateError(f"Missing canonical grid asset: {grid_path}")
        lookup_path = settings.bucket_lookup_dir / f"{grid.grid_id}.jsonl"
        if not lookup_path.is_file():
            raise IngestionStateError(
                f"Missing bucket lookup for grid {grid.grid_id!r}: {lookup_path}"
            )
        try:
            lookup_records = read_bucket_lookup(lookup_path)
        except (TypeError, ValueError) as error:
            raise IngestionStateError(
                f"Invalid bucket lookup {lookup_path}: {error}"
            ) from error
        if not lookup_records or any(
            record.grid_id != grid.grid_id for record in lookup_records
        ):
            raise IngestionStateError(
                f"Bucket lookup does not describe grid {grid.grid_id}: {lookup_path}"
            )
    if index and any(not row.get("series_id") for row in index):
        raise IngestionStateError("Expected fresh v1 ingestion storage with series metadata")
    if any(row["series_id"] not in series_ids for row in index):
        raise IngestionStateError("Product lacks continuation support")
    return index


def prep_storage(settings: Settings | None = None) -> None:
    """Create configured storage paths and reject unfinished intermediates."""
    settings = settings or get_settings()
    if sys.version_info < (3, 12):
        raise RuntimeError("POLARIS ingestion requires Python 3.12 or newer")

    directories = (
        settings._downloaded,
        settings._standardized,
        settings._query_results,
        settings.catalogs_dir,
        settings.grids_dir,
        settings.bucket_lookup_dir,
        settings.products_dir,
    )
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
    settings.downloaded_data_.touch(exist_ok=True)

    stale: list[Path] = []
    if (
        settings.standardized_data_.exists()
        and settings.standardized_data_.read_text(encoding="utf-8").strip()
    ):
        stale.append(settings.standardized_data_)
    stale.extend(
        path
        for path in settings._standardized.iterdir()
        if path.is_file() and path != settings.standardized_data_
    )
    if stale:
        displayed = ", ".join(str(path) for path in stale[:10])
        raise IngestionStateError(
            "Unfinished standardized ingestion state found. Inspect or "
            f"recover it before starting another batch: {displayed}"
        )

    existing_index = validate_existing_store(settings)
    if existing_index:
        print(
            f"Validated {len(existing_index)} existing product partition(s); "
            "this batch will be incremental."
        )


def _validate_record(record: dict[str, Any], number: int) -> None:
    missing = REQUIRED_FIELDS - record.keys()
    if missing:
        raise ValueError(f"Record {number} lacks {sorted(missing)}")
    for name in ("repository", "dataset", "variable", "temporal_resolution"):
        if not isinstance(record[name], str) or not record[name].strip():
            raise ValueError(f"Record {number} has invalid {name!r}")
    if not isinstance(record["additional_parameters"], dict):
        raise ValueError(f"Record {number} additional_parameters must be an object")
    paths = record["file_paths"]
    if not isinstance(paths, list) or not paths:
        raise ValueError(f"Record {number} must have a non-empty file_paths list")
    if not all(isinstance(path, str) and path for path in paths):
        raise ValueError(f"Record {number} file_paths must contain strings")


def _with_policy(record, settings, policy):
    if not policy and "levels" not in record and "aggregation" not in record:
        variant_id = dataset_variant_identity(record)[0]
        definition = settings.name_docs[record["repository"]][record["dataset"]]
        canonical = definition["variables"][record["variable"]]
        for row in _read_jsonl(settings.datasets_catalog):
            if row["dataset_variant_id"] == variant_id and canonical in row["variables"]:
                saved = row["variables"][canonical]
                policy = {k: saved[k] for k in ("aggregation", "levels")}
                break
    return {**record, **(policy or {})}


def check_data(
    records: list[dict[str, Any]] | None = None,
    settings: Settings | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Validate one ingestion batch and return records plus source bytes."""
    settings = settings or get_settings()
    if records is None:
        records = [
            _normalize_record(record) for record in _read_jsonl(settings.downloaded_data_)
        ]
    if not records:
        raise IngestionStateError(f"No records found in {settings.downloaded_data_}")

    seen: set[Path] = set()
    total_bytes = 0
    known = {
        (row["dataset_variant_id"], name): policy
        for row in _read_jsonl(settings.datasets_catalog)
        for name, policy in row["variables"].items()
    }
    support = _read_jsonl(support_index(settings))
    phases = {
        (dataset_variant_identity(row)[0], row["variable"]): row["phase_seconds"]
        for row in support
    }
    new_times = {}
    record_keys = []

    for number, record in enumerate(records, start=1):
        _validate_record(record, number)
        if (record["repository"], record["dataset"]) == (
            settings.combined_dataset.get("repository"),
            settings.combined_dataset.get("dataset"),
        ):
            raise ValueError("Combined is a derived dataset. Run the combination command.")
        definition = settings.name_docs.get(record["repository"], {}).get(record["dataset"])
        if not definition:
            raise ValueError("Unknown repository or dataset")
        if "additional_parameters" in definition:
            allowed = definition["additional_parameters"]
            params = record["additional_parameters"]
            if set(params) != set(allowed) or any(
                v not in allowed[k] for k, v in params.items()
            ):
                raise ValueError("Specify a valid value for every dataset parameter")
        paths = [Path(value) for value in record["file_paths"]]
        for path in paths:
            if not path.is_absolute():
                raise ValueError(f"Record {number} path is not absolute: {path}")
            if not path.is_file():
                raise FileNotFoundError(f"Missing source file: {path}")
            if not os.access(path, os.R_OK):
                raise PermissionError(f"Source file is not readable: {path}")
            if not record.get("keep_source") and not os.access(path.parent, os.W_OK):
                raise PermissionError(
                    "Source directory is not writable, so ingestion cannot "
                    f"consume the source file: {path.parent}"
                )
            resolved = path.resolve()
            if resolved in seen:
                raise ValueError(f"Source file is listed more than once: {resolved}")
            seen.add(resolved)
            total_bytes += path.stat().st_size

        try:
            with open_files(record["file_paths"], variable=record["variable"]) as source:
                data, grid_info = inspect_grid(source)
                if grid_info["grid_type"] == "rectilinear":
                    data = sort_lat_lon(data)
                elif grid_info["grid_type"] == "curvilinear":
                    data = validate_lat_lon(data)

                data, variable = get_standard_var_name(data, record, settings=settings)
                data, grid_type = add_grid_topology(data, variable, grid_info["grid_type"])
                canonical_grid(data, grid_type)

                cadence = normalize_temporal_resolution(record["temporal_resolution"])
                key = dataset_variant_identity(record)[0], variable
                record_keys.append(key)
                known[key] = variable_metadata(
                    dict(
                        record,
                        variable=variable,
                        temporal_resolution=cadence,
                        units=data[variable].attrs.get("units"),
                    ),
                    known.get(key),
                    settings,
                )
                index = pd.DatetimeIndex(data.timestamp.values)
                phase = check_cadence(index, cadence)
                if key in phases:
                    # A sparse continuation may happen to be spaced like a
                    # coarser series. Its registered cadence and phase win.
                    if phase != phases[key]:
                        raise ValueError("Inconsistent native timestamp alignment")
                else:
                    new_times.setdefault(key, []).append(index)
        except (FileNotFoundError, PermissionError):
            raise
        except Exception as error:
            raise ValueError(
                f"Record {number} failed source validation "
                f"({record['repository']}/{record['dataset']}/"
                f"{record['variable']}): {error}"
            ) from error

        print(f"{number:02d}: {record['dataset']}/{variable} {cadence} {grid_type}")

    for key, pieces in new_times.items():
        # Infer only once, from the union of all shards for a new variable.
        index = pieces[0].append(pieces[1:]).unique().sort_values()
        declared = known[key]["source_temporal_resolution"]
        actual = infer_native_temporal_resolution(index, declared)
        if actual != declared:
            raise ValueError(f"declared cadence {declared} does not match {actual}")

    # A new spatial factor must be compatible with prior local crop edges.
    # Otherwise separate padded fragments would claim the same coarsened cell.
    grids = {row["grid_id"]: row for row in _read_jsonl(settings.grids_catalog)}
    requested = set(record_keys)
    for row in support:
        key = dataset_variant_identity(row)[0], row["variable"]
        if key not in requested or row["levels"] == known[key]["levels"]:
            continue
        grid = grids[row["grid_id"]]
        levels = product_policy(known[key], row["temporal_resolution"], settings)
        factor = math.lcm(*(level.coarseness_factor for level in levels))
        for axis, size in zip(("y", "x"), row["shape"], strict=True):
            start = row[f"grid_{axis}_start"]
            stop = start + size
            if start % factor or (stop != grid[f"shape_{axis}"] and stop % factor):
                raise ValueError("Stored crop boundaries are not aligned to the requested level")

    # Earlier shards must also materialize levels requested by a later shard.
    records = [
        dict(record, levels=known[key]["levels"])
        for record, key in zip(records, record_keys, strict=True)
    ]
    print(f"PASS: {len(records)} record(s), {_gibibytes(total_bytes):.2f} GiB raw input")
    return records, total_bytes


def check_disk_capacity(
    input_bytes: int,
    settings: Settings | None = None,
    multiplier: float = DISK_SPACE_MULTIPLIER,
    *,
    disk_usage: Callable[[Path], Any] | None = None,
) -> tuple[int, int]:
    """Require working space on the filesystem containing ``storage/data``."""
    settings = settings or get_settings()
    if input_bytes < 0:
        raise ValueError("input_bytes must not be negative")
    if not math.isfinite(multiplier) or multiplier <= 0:
        raise ValueError("disk-space multiplier must be finite and positive")

    storage_root = settings.products_dir.parent
    storage_root.mkdir(parents=True, exist_ok=True)
    usage = (disk_usage or shutil.disk_usage)(storage_root)
    required = math.ceil(input_bytes * multiplier)
    if usage.free < required:
        raise InsufficientStorageError(
            f"Insufficient free space on {storage_root}: "
            f"{_gibibytes(usage.free):.2f} GiB free, "
            f"{_gibibytes(required):.2f} GiB required "
            f"({multiplier:g}x raw input)"
        )
    print(
        f"PASS: {_gibibytes(usage.free):.2f} GiB free; {_gibibytes(required):.2f} GiB required"
    )
    return required, usage.free


def verify_standardize(
    expected_records: int,
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """Verify that standardization produced one readable path per record."""
    settings = settings or get_settings()
    records = _read_jsonl(settings.standardized_data_)
    if len(records) != expected_records:
        raise IngestionStateError(
            f"Expected {expected_records} standardized records, found {len(records)}"
        )
    missing = [
        record.get("file_path", "<missing file_path>")
        for record in records
        if not record.get("file_path") or not Path(record["file_path"]).is_file()
    ]
    if missing:
        raise IngestionStateError(f"Missing standardized files: {missing[:20]}")
    return records


def verify_aggregate(
    settings: Settings | None = None,
    written_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify catalogs, all indexed product paths, and intermediate cleanup."""
    settings = settings or get_settings()
    index = validate_existing_store(settings)
    if not index and not _read_jsonl(support_index(settings)):
        raise IngestionStateError("No product or continuation support was written")

    storage_root = settings.products_dir.parent
    paths = [
        _resolved_storage_path(storage_root, record.get("relative_path")) for record in index
    ]
    if written_records:
        missing_new = [
            str(_resolved_storage_path(storage_root, record.get("relative_path")))
            for record in written_records
            if not _resolved_storage_path(storage_root, record.get("relative_path")).is_file()
        ]
        if missing_new:
            raise IngestionStateError(
                f"New product records reference missing files: {missing_new[:20]}"
            )

    if (
        settings.standardized_data_.exists()
        and settings.standardized_data_.read_text(encoding="utf-8").strip()
    ):
        raise IngestionStateError(
            f"Standardized metadata was not consumed: {settings.standardized_data_}"
        )
    leftovers = [
        path
        for path in settings._standardized.iterdir()
        if path.is_file() and path != settings.standardized_data_
    ]
    if leftovers:
        raise IngestionStateError(
            f"Standardized files remain after aggregation: {leftovers[:20]}"
        )

    counts = Counter(
        (record["temporal_resolution"], record["coarseness_factor"]) for record in index
    )
    total_bytes = sum(path.stat().st_size for path in paths)
    result = {
        "partitions": len(index),
        "new_partitions": len(written_records or ()),
        "product_bytes": total_bytes,
        "product_counts": dict(counts),
    }
    print(f"PASS: {len(index)} indexed product partition(s)")
    print(f"Product size: {_gibibytes(total_bytes):.2f} GiB")
    for key, count in sorted(counts.items()):
        print(f"{key}: {count}")
    return result


def _finish_ingestion(settings):
    """Publish and verify the source batch before attempting derived products."""
    from storage.ingest_data.combine_data import combine_published

    written = aggregate_standardized_metadata(settings=settings)
    result = verify_aggregate(settings, written)
    try:
        combined = combine_published(settings)
    except Exception as error:
        error.add_note(
            "Source ingestion succeeded. After correcting the combination error, "
            "retry with python -m storage.ingest_data.combine_data."
        )
        raise
    # Tightening the coverage threshold may only withdraw products.
    if combined or (
        settings.combined_dataset.get("enabled")
        and len(_read_jsonl(settings.product_index)) != result["partitions"]
    ):
        result = verify_aggregate(settings, written + combined)
    return {**result, "combined_partitions": len(combined)}


def _ingest_data_unlocked(
    *,
    settings: Settings | None = None,
    data_to_manage: Path | None = None,
    downloaded_manifest: Path | None = None,
    disk_space_multiplier: float = DISK_SPACE_MULTIPLIER,
) -> dict[str, Any]:
    """Validate, standardize, aggregate, and verify one local data batch."""
    settings = settings or get_settings()
    print("Preparing POLARIS storage...")
    prep_storage(settings)
    if downloaded_manifest:
        if not Path(downloaded_manifest).is_file():
            raise FileNotFoundError(f"Missing external manifest: {downloaded_manifest}")
        from storage.ingest_data.downloaded_manifest import append_downloaded_record

        queued = _read_jsonl(settings.downloaded_data_)
        for raw in _read_jsonl(Path(downloaded_manifest)):
            row = {**_normalize_record(raw), "keep_source": True}
            if row not in queued:
                append_downloaded_record(settings.downloaded_data_, row)
                queued.append(row)

    request_path = (
        Path(data_to_manage)
        if data_to_manage
        else settings.products_dir.parent / "data_to_manage.json"
    )
    if request_path.exists():
        requests = _read_data_to_manage(request_path)
        for i, request in enumerate(requests, 1):
            _validate_request(request, i)
            product_policy(
                request, normalize_temporal_resolution(request["temporal_resolution"]), settings
            )
        remote = [r for r in requests if "remote" in r]
        if remote:
            from storage.ingest_data.get_remote_data.get_remote_data import (
                retrieve_requests,
            )

            retrieve_requests(remote, settings)

    policies = {}
    with downloaded_manifest_lock(settings.downloaded_data_):
        records, _ = select_data_to_manage(
            settings,
            data_to_manage,
            manifest_locked=True,
            policies=policies,
        )
        selected = records
        records = [
            _with_policy(r, settings, policies.get(tuple(r["file_paths"]))) for r in records
        ]

        print("Checking source data...")
        records, input_bytes = check_data(records, settings)
        check_disk_capacity(input_bytes, settings, disk_space_multiplier)

        print("Standardizing source data...")
        standardize(
            records,
            settings._standardized,
            settings.standardized_data_,
            settings=settings,
        )
        standardized_records = verify_standardize(len(records), settings)
        try:
            remaining_downloads = consume_downloaded_records(
                settings.downloaded_data_,
                selected,
                normalize=_normalize_record,
                manifest_locked=True,
            )
        except DownloadedManifestChangedError as error:
            raise IngestionStateError(
                "downloaded_data.jsonl changed after this batch was selected. "
                "Its current contents were preserved; inspect them together "
                f"with the standardized checkpoint before recovery. {error}"
            ) from error
    print(
        f"PASS: {len(standardized_records)} standardized file(s); "
        f"{len(remaining_downloads)} downloaded record(s) remain queued"
    )

    print("Building POLARIS products and catalogs...")
    result = _finish_ingestion(settings)
    return {
        "input_records": len(records),
        "input_bytes": input_bytes,
        **result,
    }


def ingest_data(
    *,
    settings: Settings | None = None,
    data_to_manage: Path | None = None,
    downloaded_manifest: Path | None = None,
    disk_space_multiplier: float = DISK_SPACE_MULTIPLIER,
) -> dict[str, Any]:
    """Run one mutually exclusive local ingestion batch."""
    settings = settings or get_settings()
    with _ingestion_lock(settings):
        return _ingest_data_unlocked(
            settings=settings,
            data_to_manage=data_to_manage,
            downloaded_manifest=downloaded_manifest,
            disk_space_multiplier=disk_space_multiplier,
        )


def resume_aggregation(*, settings=None):
    """Retry an interrupted aggregation from its verified standardized checkpoint."""
    settings = settings or get_settings()
    with _ingestion_lock(settings):
        validate_existing_store(settings)
        checkpoint = _read_jsonl(settings.standardized_data_)
        if not checkpoint:
            raise IngestionStateError("No standardized checkpoint to resume")
        verify_standardize(len(checkpoint), settings)
        return _finish_ingestion(settings)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate and ingest one local POLARIS data batch."
    )
    parser.add_argument(
        "--data-to-manage",
        type=Path,
        help=(
            "Optional pathless JSON batch-request path. By default, "
            "storage/data/data_to_manage.json is used when it exists."
        ),
    )
    parser.add_argument(
        "--disk-space-multiplier",
        type=float,
        default=DISK_SPACE_MULTIPLIER,
        help=("Required free storage as a multiple of raw input bytes (default: 2.5)."),
    )
    parser.add_argument(
        "--downloaded-manifest",
        type=Path,
        help="Import existing local files without consuming the originals.",
    )
    parser.add_argument(
        "--resume", action="store_true", help="Retry a standardized checkpoint."
    )
    arguments = parser.parse_args(argv)
    if arguments.resume:
        if arguments.data_to_manage or arguments.downloaded_manifest:
            parser.error("--resume cannot select new inputs")
        resume_aggregation()
        return 0
    ingest_data(
        data_to_manage=arguments.data_to_manage,
        downloaded_manifest=arguments.downloaded_manifest,
        disk_space_multiplier=arguments.disk_space_multiplier,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
