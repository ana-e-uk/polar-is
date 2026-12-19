"""Write compact time-partitioned products and their shared indexes."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath

import numpy as np
import pandas as pd
import xarray as xr

from polaris.config import get_settings
from storage.catalog import (
    DatasetCatalogRecord,
    ProductIndexRecord,
    stable_128_bit_id,
)
from storage.hierarchy import AGGREGATION_VERSION, DAY_DEFINITION, product_policy, time_ranges
from storage.ingest_data.downloaded_manifest import _write_jsonl_atomically

METADATA_SCHEMA_VERSION = 1


def dataset_variant_identity(record: dict) -> tuple[str, dict]:
    """Return a stable dataset-variant ID and normalized parameters."""
    parameters = record.get("additional_parameters", record.get("additional_params")) or {}
    identity = {
        "repository": record.get("repository", "unknown"),
        "dataset": record["dataset"],
        "additional_parameters": parameters,
    }
    return stable_128_bit_id(identity), dict(parameters)


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _upsert_dataset_record(path: Path, record: DatasetCatalogRecord) -> None:
    """Add a variant or merge another variable into its catalog record."""
    existing = _read_jsonl(path)
    replacement = record.to_dict()
    for index, item in enumerate(existing):
        if item["dataset_variant_id"] != record.dataset_variant_id:
            continue
        for name in ("repository", "dataset", "additional_parameters"):
            if item[name] != replacement[name]:
                raise ValueError(
                    f"Dataset variant {record.dataset_variant_id} has conflicting {name}"
                )
        replacement = {
            **item,
            "variables": {**item.get("variables", {}), **record.variables},
        }
        existing[index] = replacement
        break
    else:
        existing.append(replacement)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_jsonl_atomically(path, existing)


def _time_partition_groups(
    data: xr.Dataset,
    time_unit: str,
) -> list[tuple[str, np.ndarray]]:
    timestamps = pd.DatetimeIndex(data["timestamp"].values)
    labels = (
        timestamps.strftime("%Y-%m")
        if time_unit in {"Source", "Hour", "Day"}
        else timestamps.strftime("%Y")
    )
    return [(label, np.flatnonzero(labels == label)) for label in dict.fromkeys(labels)]


def _chunk_encoding(data: xr.Dataset, target_bytes: int) -> dict:
    """Choose bounded spatial chunks so small regional reads stay small."""
    encoding = {}
    for name, variable in data.data_vars.items():
        if not variable.dims:
            continue
        itemsize = max(1, variable.dtype.itemsize)
        dimension_chunks = {
            dim: min(variable.sizes[dim], 128 if dim == "y" else 256)
            for dim in variable.dims
            if dim != "timestamp"
        }
        spatial_values = np.prod(
            list(dimension_chunks.values()),
            dtype=np.int64,
        )
        time_chunk = max(1, target_bytes // max(1, itemsize * spatial_values))
        chunks = tuple(
            min(variable.sizes[dim], int(time_chunk))
            if dim == "timestamp"
            else dimension_chunks[dim]
            for dim in variable.dims
        )
        encoding[name] = {
            "zlib": True,
            "complevel": 3,
            "shuffle": True,
            "chunksizes": chunks,
        }
    return encoding


def write_netcdf(data, path, target_bytes=4 * 1024 * 1024):
    """Publish only readable files, including when replacing a linked file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".partial.nc")
    try:
        data.to_netcdf(temporary, encoding=_chunk_encoding(data, target_bytes))
        with xr.open_dataset(temporary) as check:
            if check.sizes != data.sizes or set(check.data_vars) != set(data.data_vars):
                raise ValueError(f"Incomplete NetCDF output: {path}")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def variable_metadata(record, previous, settings):
    """Validate immutable scientific properties and extend the retention policy."""
    fields = ("aggregation", "levels", "units", "temporal_resolution", "spatial_resolution")
    metadata = {key: record[key] for key in fields}
    metadata["source_temporal_resolution"] = metadata.pop("temporal_resolution")
    metadata["aggregation_version"] = AGGREGATION_VERSION
    metadata["day_definition"] = DAY_DEFINITION
    native = metadata["source_temporal_resolution"]
    levels = set(product_policy(record, native, settings))
    if previous:
        for key, value in metadata.items():
            if key != "levels" and previous.get(key, value) != value:
                raise ValueError(f"Conflicting {key} for {record['variable']}")
        levels.update(product_policy(previous, native, settings))
    metadata["levels"] = [level.to_dict() for level in sorted(levels)]
    return metadata


def register_variable(record, settings):
    variant_id, parameters = dataset_variant_identity(record)
    variable = record["variable"]
    previous = None
    for row in _read_jsonl(settings.datasets_catalog):
        if row["dataset_variant_id"] == variant_id and variable in row["variables"]:
            previous = row["variables"][variable]
            break
    metadata = variable_metadata(record, previous, settings)
    if metadata == previous:
        return metadata["levels"]
    _upsert_dataset_record(
        settings.datasets_catalog,
        DatasetCatalogRecord(
            variant_id,
            record["repository"],
            record["dataset"],
            parameters,
            {variable: metadata},
            record.get("display_name"),
        ),
    )
    return metadata["levels"]


def write_product_partitions(
    data,
    record,
    *,
    grid_id,
    grid_shape,
    time_unit,
    temporal_resolution,
    coarseness_factor,
    settings=None,
):
    """Upsert observations into fixed calendar partitions at a canonical offset."""
    settings = settings or get_settings()
    variant_id, _ = dataset_variant_identity(record)
    variable = record["variable"]
    y, x = record.get("grid_y_start", 0), record.get("grid_x_start", 0)
    stored = data.drop_vars([c for c in data.coords if c != "timestamp"])
    stored.attrs = dict(
        grid_id=grid_id,
        grid_y_start=y,
        grid_x_start=x,
        aggregation=record["aggregation"],
        aggregation_version=AGGREGATION_VERSION,
        day_definition=DAY_DEFINITION,
        extrema_scope="native_observations",
        coarseness_factor=coarseness_factor,
    )
    for name in stored.data_vars:
        if name not in (
            "source_count",
            "polaris_weight_sum",
            "polaris_count",
            "polaris_covered",
        ):
            stored[name].attrs = {"units": record["units"]} if record["units"] else {}
    existing = {row["partition_id"]: row for row in _read_jsonl(settings.product_index)}
    written = []
    for label, indices in _time_partition_groups(stored, time_unit):
        part = stored.isel(timestamp=indices)
        identity = dict(
            series_id=record["series_id"],
            level=time_unit,
            factor=coarseness_factor,
            period=label,
            version=AGGREGATION_VERSION,
        )
        pid = stable_128_bit_id(identity)
        relative = PurePosixPath(
            "products",
            variant_id,
            variable,
            time_unit,
            f"coarsen_{coarseness_factor}",
            f"{label}_{pid}.nc",
        ).as_posix()
        path = settings.products_dir.parent / relative
        # Source products may arrive in sub-month batches. All other outputs
        # are complete replacements rebuilt from the corresponding support.
        if pid in existing and time_unit in ("Source", "Hour"):
            with xr.open_dataset(path, chunks={}) as old:
                keep = ~old.get_index("timestamp").isin(part.timestamp.values)
                part = xr.concat(
                    [old.isel(timestamp=keep), part], dim="timestamp", join="exact"
                ).sortby("timestamp")
                # Re-encode time from the new coordinates (a first shard can
                # have been encoded in whole days, later shards in hours).
                part.timestamp.encoding.clear()
                write_netcdf(part, path)
        else:
            write_netcdf(part, path)
        with path.open("rb") as stream:
            revision = hashlib.file_digest(stream, "sha256").hexdigest()
        timestamps = part.timestamp.values
        row = ProductIndexRecord(
            partition_id=pid,
            dataset_variant_id=variant_id,
            variable=variable,
            grid_id=grid_id,
            temporal_resolution=time_unit,
            coarseness_factor=coarseness_factor,
            time_start=timestamp_string(timestamps[0]),
            time_end=timestamp_string(timestamps[-1]),
            grid_y_start=y,
            grid_x_start=x,
            grid_y_stop=y + grid_shape[0],
            grid_x_stop=x + grid_shape[1],
            relative_path=relative,
            aggregation=record["aggregation"],
            series_id=record["series_id"],
            revision=revision,
            size_bytes=path.stat().st_size,
            cadence=temporal_resolution,
            time_ranges=time_ranges(timestamps, temporal_resolution),
            statistics=sorted(part.data_vars),
        ).to_dict()
        existing[pid] = row
        written.append(row)
    if written:
        _write_jsonl_atomically(
            settings.product_index, sorted(existing.values(), key=lambda r: r["partition_id"])
        )
    return written


def _preserve_compression(source: xr.DataArray, target: xr.DataArray) -> None:
    """Copy compatible NetCDF compression settings to an output variable."""
    for key in ("zlib", "complevel", "shuffle", "fletcher32", "chunksizes", "contiguous"):
        target.encoding.pop(key, None)
    if not source.encoding.get("zlib", False):
        return
    target.encoding["zlib"] = True
    for key in ("complevel", "shuffle", "fletcher32"):
        if key in source.encoding:
            target.encoding[key] = source.encoding[key]
    chunks = source.encoding.get("chunksizes")
    if chunks is not None and len(chunks) == target.ndim:
        target.encoding["chunksizes"] = tuple(
            min(int(chunk), target.sizes[dimension])
            for chunk, dimension in zip(chunks, target.dims)
        )


def timestamp_string(value) -> str:
    """Return a metadata timestamp at second precision."""
    return np.datetime_as_string(np.datetime64(value), unit="s")
