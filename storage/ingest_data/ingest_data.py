"""Validate and run the complete local POLARIS ingestion pipeline.

The driver consumes local source files listed in ``downloaded_data.jsonl``.
An optional, pathless ``data_to_manage.json`` selects the current batch; it
does not download missing data.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shutil
import socket
import sys
from typing import Any, Callable
from uuid import uuid4

from polaris.config import Settings, get_settings
from storage.bucket_lookup import read_bucket_lookup
from storage.catalog import (
    DatasetCatalogRecord,
    GridCatalogRecord,
    ProductIndexRecord,
)
from storage.grid_topology import add_grid_topology, canonical_grid
from storage.ingest_data.downloaded_manifest import (
    DownloadedManifestChangedError,
    consume_downloaded_records,
    downloaded_manifest_lock,
)
from storage.ingest_data.aggregate_data import (
    aggregate_standardized_metadata,
    infer_native_temporal_resolution,
    normalize_temporal_resolution,
    product_policy,
)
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
    for line_number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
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
        records.append(record)
    return records


def _normalize_record(record: dict[str, Any]) -> dict[str, Any]:
    result = dict(record)
    if (
        "additional_parameters" not in result
        and "additional_params" in result
    ):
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
    if (
        "additional_parameters" not in result
        and "additional_params" in result
    ):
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
        raise ValueError(
            f"{path} must contain a non-empty JSON record or record list"
        )
    if not all(isinstance(record, dict) for record in value):
        raise ValueError(f"Every entry in {path} must be a JSON object")
    return [_normalize_request(record) for record in value]


def _record_matches_request(
    available: dict[str, Any], request: dict[str, Any]
) -> bool:
    """Return whether an available record satisfies a pathless request."""
    return all(
        available.get(name) == value
        for name, value in request.items()
    )


def _validate_request(record: dict[str, Any], number: int) -> None:
    missing = REQUEST_FIELDS - record.keys()
    if missing:
        raise ValueError(
            f"Data-to-manage record {number} lacks {sorted(missing)}"
        )
    if "file_paths" in record:
        raise ValueError(
            "data_to_manage.json records must not contain file_paths; "
            f"record {number} does"
        )
    for name in ("repository", "dataset", "variable", "temporal_resolution"):
        if not isinstance(record[name], str) or not record[name].strip():
            raise ValueError(
                f"Data-to-manage record {number} has invalid {name!r}"
            )
    if not isinstance(record["additional_parameters"], dict):
        raise ValueError(
            f"Data-to-manage record {number} additional_parameters "
            "must be an object"
        )


def select_data_to_manage(
    settings: Settings,
    data_to_manage: Path | None = None,
    *,
    manifest_locked: bool = False,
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
            _normalize_record(record)
            for record in _read_jsonl(settings.downloaded_data_)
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
        matches = [
            index
            for index, record in enumerate(downloaded)
            if _record_matches_request(record, request)
        ]
        if not matches:
            unavailable.append(
                f"record {number}: {request['repository']}/"
                f"{request['dataset']}/{request['variable']}"
            )
        selected_indices.update(matches)

    if unavailable:
        details = "; ".join(unavailable)
        raise IngestionStateError(
            "Requested data have not been downloaded: no matching records "
            f"exist in downloaded_data.jsonl ({details}). Automatic remote "
            "retrieval is not implemented."
        )

    selected = [
        record
        for index, record in enumerate(downloaded)
        if index in selected_indices
    ]
    remaining = [
        record
        for index, record in enumerate(downloaded)
        if index not in selected_indices
    ]
    selected_paths = {
        Path(value).resolve()
        for record in selected
        for value in record["file_paths"]
    }
    remaining_paths = {
        Path(value).resolve()
        for record in remaining
        for value in record["file_paths"]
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
        raise IngestionStateError(
            f"Storage metadata path escapes {root}: {relative_path}"
        )
    return path


def validate_existing_store(
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """Validate an existing product index before consuming another batch."""
    settings = settings or get_settings()
    storage_root = settings.products_dir.parent
    index = _read_jsonl(settings.product_index)
    product_files = {
        path.resolve()
        for path in settings.products_dir.rglob("*")
        if path.is_file()
    }
    if not index:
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
            "Existing product index has no dataset catalog: "
            f"{settings.datasets_catalog}"
        )
    if not grids:
        raise IngestionStateError(
            f"Existing product index has no grid catalog: {settings.grids_catalog}"
        )

    try:
        dataset_records = [
            DatasetCatalogRecord.from_dict(record) for record in datasets
        ]
        grid_records = [GridCatalogRecord.from_dict(record) for record in grids]
        product_records = [
            ProductIndexRecord.from_dict(record) for record in index
        ]
    except (TypeError, ValueError) as error:
        raise IngestionStateError(
            f"Invalid existing catalog or product-index record: {error}"
        ) from error

    dataset_ids = {record.dataset_variant_id for record in dataset_records}
    grid_ids = {record.grid_id for record in grid_records}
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
        _resolved_storage_path(storage_root, record.relative_path)
        for record in product_records
    }
    missing = sorted(str(path) for path in indexed_paths if not path.is_file())
    if missing:
        raise IngestionStateError(
            f"Existing index references missing products: {missing[:10]}"
        )
    orphaned = sorted(str(path) for path in product_files - indexed_paths)
    if orphaned:
        raise IngestionStateError(
            f"Unindexed product files exist: {orphaned[:10]}"
        )

    for grid in grid_records:
        grid_path = _resolved_storage_path(
            storage_root, grid.relative_path
        )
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
        raise ValueError(
            f"Record {number} additional_parameters must be an object"
        )
    paths = record["file_paths"]
    if not isinstance(paths, list) or not paths:
        raise ValueError(f"Record {number} must have a non-empty file_paths list")
    if not all(isinstance(path, str) and path for path in paths):
        raise ValueError(f"Record {number} file_paths must contain strings")


def _check_combined_prerequisites(
    records: list[dict[str, Any]],
    canonical_variables: set[str],
    settings: Settings,
) -> None:
    configuration = settings.combined_dataset
    if not configuration.get("enabled", False) or not records:
        return
    combined_variables = set(configuration.get("variables", ()))
    if not combined_variables & canonical_variables:
        return
    if not any(
        record["repository"] == configuration.get("target_repository")
        and record["dataset"] == configuration.get("target_dataset")
        for record in records
    ):
        raise ValueError(
            "Combined generation requires its target-grid dataset in the "
            "current ingestion batch: "
            f"{configuration.get('target_repository')}/"
            f"{configuration.get('target_dataset')}"
        )

    from storage.ingest_data.combine_data import _load_xesmf

    _load_xesmf()


def check_data(
    records: list[dict[str, Any]] | None = None,
    settings: Settings | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Validate one ingestion batch and return records plus source bytes."""
    settings = settings or get_settings()
    if records is None:
        records = [
            _normalize_record(record)
            for record in _read_jsonl(settings.downloaded_data_)
        ]
    if not records:
        raise IngestionStateError(
            f"No records found in {settings.downloaded_data_}"
        )

    seen: set[Path] = set()
    total_bytes = 0
    canonical_variables: set[str] = set()

    for number, record in enumerate(records, start=1):
        _validate_record(record, number)
        paths = [Path(value) for value in record["file_paths"]]
        for path in paths:
            if not path.is_absolute():
                raise ValueError(f"Record {number} path is not absolute: {path}")
            if not path.is_file():
                raise FileNotFoundError(f"Missing source file: {path}")
            if not os.access(path, os.R_OK):
                raise PermissionError(f"Source file is not readable: {path}")
            if not os.access(path.parent, os.W_OK):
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
            with open_files([str(path) for path in paths]) as source:
                data, grid_info = inspect_grid(source)
                if grid_info["grid_type"] == "rectilinear":
                    data = sort_lat_lon(data)
                elif grid_info["grid_type"] == "curvilinear":
                    data = validate_lat_lon(data)

                data, variable = get_standard_var_name(
                    data, record, settings=settings
                )
                data, grid_type = add_grid_topology(
                    data, variable, grid_info["grid_type"]
                )
                canonical_grid(data, grid_type)

                cadence = infer_native_temporal_resolution(
                    data["timestamp"], record["temporal_resolution"]
                )
                declared = normalize_temporal_resolution(
                    record["temporal_resolution"]
                )
                if cadence != declared:
                    raise ValueError(
                        f"declared cadence {declared} does not match {cadence}"
                    )
                product_policy(cadence)
                methods = settings.aggregation_methods.get(variable)
                if not methods or not {"temporal", "spatial"} <= methods.keys():
                    raise ValueError(
                        f"Missing aggregation methods for {variable!r}"
                    )
        except (FileNotFoundError, PermissionError):
            raise
        except Exception as error:
            raise ValueError(
                f"Record {number} failed source validation "
                f"({record['repository']}/{record['dataset']}/"
                f"{record['variable']}): {error}"
            ) from error

        canonical_variables.add(variable)
        print(
            f"{number:02d}: {record['dataset']}/{variable} "
            f"{cadence} {grid_type}"
        )

    _check_combined_prerequisites(records, canonical_variables, settings)
    print(
        f"PASS: {len(records)} record(s), "
        f"{_gibibytes(total_bytes):.2f} GiB raw input"
    )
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
        f"PASS: {_gibibytes(usage.free):.2f} GiB free; "
        f"{_gibibytes(required):.2f} GiB required"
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
            f"Expected {expected_records} standardized records, "
            f"found {len(records)}"
        )
    missing = [
        record.get("file_path", "<missing file_path>")
        for record in records
        if not record.get("file_path")
        or not Path(record["file_path"]).is_file()
    ]
    if missing:
        raise IngestionStateError(
            f"Missing standardized files: {missing[:20]}"
        )
    return records


def verify_aggregate(
    settings: Settings | None = None,
    written_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify catalogs, all indexed product paths, and intermediate cleanup."""
    settings = settings or get_settings()
    index = validate_existing_store(settings)
    if not index:
        raise IngestionStateError("The product index is empty")

    storage_root = settings.products_dir.parent
    paths = [
        _resolved_storage_path(storage_root, record.get("relative_path"))
        for record in index
    ]
    if written_records:
        missing_new = [
            str(
                _resolved_storage_path(
                    storage_root, record.get("relative_path")
                )
            )
            for record in written_records
            if not _resolved_storage_path(
                storage_root, record.get("relative_path")
            ).is_file()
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
        (record["temporal_resolution"], record["coarseness_factor"])
        for record in index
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


def _ingest_data_unlocked(
    *,
    settings: Settings | None = None,
    data_to_manage: Path | None = None,
    disk_space_multiplier: float = DISK_SPACE_MULTIPLIER,
) -> dict[str, Any]:
    """Validate, standardize, aggregate, and verify one local data batch."""
    settings = settings or get_settings()
    print("Preparing POLARIS storage...")
    prep_storage(settings)
    with downloaded_manifest_lock(settings.downloaded_data_):
        records, _ = select_data_to_manage(
            settings,
            data_to_manage,
            manifest_locked=True,
        )

        print("Checking source data...")
        records, input_bytes = check_data(records, settings)
        check_disk_capacity(input_bytes, settings, disk_space_multiplier)

        print(
            "Standardizing source data. Successfully standardized source "
            "paths will be deleted."
        )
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
                records,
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
    written = aggregate_standardized_metadata(settings=settings)
    result = verify_aggregate(settings, written)
    return {
        "input_records": len(records),
        "input_bytes": input_bytes,
        **result,
    }


def ingest_data(
    *,
    settings: Settings | None = None,
    data_to_manage: Path | None = None,
    disk_space_multiplier: float = DISK_SPACE_MULTIPLIER,
) -> dict[str, Any]:
    """Run one mutually exclusive local ingestion batch."""
    settings = settings or get_settings()
    with _ingestion_lock(settings):
        return _ingest_data_unlocked(
            settings=settings,
            data_to_manage=data_to_manage,
            disk_space_multiplier=disk_space_multiplier,
        )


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
        help=(
            "Required free storage as a multiple of raw input bytes "
            "(default: 2.5)."
        ),
    )
    arguments = parser.parse_args(argv)
    ingest_data(
        data_to_manage=arguments.data_to_manage,
        disk_space_multiplier=arguments.disk_space_multiplier,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
