"""Write compact time-partitioned products and their shared indexes."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath

import numpy as np
import pandas as pd
import xarray as xr

from storage.catalog import (
    DatasetCatalogRecord,
    ProductIndexRecord,
    stable_128_bit_id,
)
from storage.hierarchy import (
    AGGREGATION_VERSION,
    DAY_DEFINITION,
    expected_counts,
    partition_periods,
    product_policy,
    time_ranges,
    union_levels,
)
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
    labels = partition_periods(timestamps, time_unit).astype(str)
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
    fields = ("aggregation", "units", "temporal_resolution", "spatial_resolution")
    metadata = {key: record[key] for key in fields}
    metadata["source_temporal_resolution"] = metadata.pop("temporal_resolution")
    metadata["aggregation_version"] = AGGREGATION_VERSION
    metadata["day_definition"] = DAY_DEFINITION
    native = metadata["source_temporal_resolution"]
    levels = set(product_policy(record, native, settings))
    if previous:
        for key, value in metadata.items():
            if previous.get(key, value) != value:
                raise ValueError(f"Conflicting {key} for {record['variable']}")
        levels.update(product_policy(dict(previous, combined=record.get("combined")), native, settings))
    metadata["levels"] = [level.to_dict() for level in union_levels(levels)]
    return metadata


def register_variable(record, settings):
    """Persist the union of requested storage levels for this variant and variable."""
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


def _merge_cells(part, path, previous, expected, record, factor, replace, existing_only):
    """Replace peers and promote incomplete estimates only with complete cells."""
    old = xr.load_dataset(path)
    offsets = {
        axis: (previous[f"grid_{axis}_start"] - record[f"grid_{axis}_start"]) // factor
        for axis in ("y", "x")
    }
    spans = {d: slice(i, i + old.sizes[d]) for d, i in offsets.items()}
    if "polaris_covered_count" not in old:
        old["polaris_covered_count"] = expected.isel(spans).expand_dims(timestamp=old.timestamp)
    old = old.assign_coords({d: np.arange(s.start, s.stop) for d, s in spans.items()})
    part = part.assign_coords({d: np.arange(part.sizes[d]) for d in spans})
    fills = {
        name: 0 for name in part
        if name.startswith("polaris_") and name not in ("polaris_min", "polaris_max")
    }
    old, part = xr.align(old, part, join="outer", fill_value=fills)
    take = part.polaris_covered_count > 0
    if existing_only:
        take &= old.polaris_covered_count > 0
    if not replace:
        full = expected.assign_coords(y=part.y, x=part.x)
        take &= (old.polaris_covered_count == 0) | (
            (old.polaris_covered_count < full) & (part.polaris_covered_count == full)
        )
    if not take.any().item():
        return None
    merged = part.where(take, old)
    if merged.equals(old):
        return None
    return merged.drop_vars(["y", "x"])


def _compact_product(part, expected, record, factor):
    """Trim empty borders and omit counts when every stored cell is fully covered."""
    covered = part.polaris_covered_count.values > 0
    times = np.flatnonzero(covered.any(axis=(1, 2)))
    if not times.size:
        return None
    bounds, spans = {}, {}
    for axis, indices, size in zip(
        ("y", "x"),
        (covered.any(axis=(0, 2)), covered.any(axis=(0, 1))),
        record["shape"],
        strict=True,
    ):
        positions = np.flatnonzero(indices)
        first, stop = int(positions[0]), int(positions[-1]) + 1
        origin = record[f"grid_{axis}_start"]
        bounds[f"grid_{axis}_start"] = origin + first * factor
        bounds[f"grid_{axis}_stop"] = origin + min(size, stop * factor)
        spans[axis] = slice(first, stop)
    part = part.isel(timestamp=times, **spans)
    if (part.polaris_covered_count == expected.isel(spans)).all().item():
        part = part.drop_vars("polaris_covered_count")
    return part, bounds


def write_product_partitions(data, record, level, settings, *, existing_only=False):
    """Publish stable tile and calendar identities independently for each level."""
    variant_id, _ = dataset_variant_identity(record)
    variable = record["variable"]
    grid_id = record["grid_id"]
    time_unit = level.time_unit
    temporal_resolution = level.resolution(record["temporal_resolution"])
    coarseness_factor = level.coarseness_factor
    expected = expected_counts(record["shape"], coarseness_factor)
    replace = coarseness_factor == 1 and temporal_resolution == record["temporal_resolution"]
    stored = data.drop_vars([c for c in data.coords if c != "timestamp"])
    existing = {row["partition_id"]: row for row in _read_jsonl(settings.product_index)}
    written = []
    removed = False
    for label, indices in _time_partition_groups(stored, time_unit):
        identity = dict(
            series_id=record["series_id"],
            tile=[record["grid_y_start"], record["grid_x_start"]],
            level=time_unit,
            factor=coarseness_factor,
            period=label,
            version=AGGREGATION_VERSION,
        )
        pid = stable_128_bit_id(identity)
        if existing_only and pid not in existing:
            continue
        part = stored.isel(timestamp=indices).load()
        relative = PurePosixPath(
            "products",
            variant_id,
            variable,
            time_unit,
            f"coarsen_{coarseness_factor}",
            f"{label}_{pid}.nc",
        ).as_posix()
        path = settings.products_dir.parent / relative
        if pid in existing and not record.get("combined"):
            part = _merge_cells(
                part, path, existing[pid], expected, record, coarseness_factor, replace, existing_only
            )
            if part is None:
                continue
        compact = _compact_product(part, expected, record, coarseness_factor)
        if compact is None:
            if pid in existing and record.get("combined"):
                path.unlink()
                del existing[pid]
                removed = True
            continue
        part, bounds = compact
        part.attrs = dict(
            grid_id=grid_id,
            **bounds,
            aggregation=record["aggregation"],
            aggregation_version=AGGREGATION_VERSION,
            day_definition=DAY_DEFINITION,
            extrema_scope="native_observations",
            coarseness_factor=coarseness_factor,
        )
        for name in part.data_vars:
            if name not in (
                "source_count", "polaris_weight_sum", "polaris_count", "polaris_covered_count"
            ):
                part[name].attrs = {"units": record["units"]} if record["units"] else {}
        part.timestamp.encoding.clear()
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
            **bounds,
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
    if written or removed:
        _write_jsonl_atomically(
            settings.product_index, sorted(existing.values(), key=lambda r: r["partition_id"])
        )
    return written


def timestamp_string(value) -> str:
    """Return a metadata timestamp at second precision."""
    return np.datetime_as_string(np.datetime64(value), unit="s")
