"""Create the configured temporal/spatial hierarchy from native datasets.

Every product is derived from the standardized native dataset and written as
time partitions through one shared index. Spatial factors are never chained.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import xarray as xr

from polaris.config import get_settings
from storage.hierarchy import normalize_temporal_resolution
from storage.ingest_data.incremental import ingest_batch
from storage.ingest_data.publication import staged_store
from storage.ingest_data.standardize import read_metadata

AGGREGATE_STATISTICS = (
    "polaris_weighted_sum",
    "polaris_weight_sum",
    "polaris_min",
    "polaris_max",
)


def infer_native_temporal_resolution(
    timestamp: xr.DataArray | pd.DatetimeIndex,
    declared_resolution: str,
) -> str:
    """Infer cadence while allowing gaps in a declared regular series."""
    declared = normalize_temporal_resolution(declared_resolution)
    index = pd.DatetimeIndex(timestamp.values)

    if not index.is_monotonic_increasing or not index.is_unique:
        raise ValueError("timestamp must be strictly increasing and unique")

    if len(index) < 2:
        return declared

    nanoseconds = index.to_numpy(dtype="datetime64[ns]").astype(np.int64)
    differences = np.diff(nanoseconds)

    fixed_intervals = {
        "1H": pd.Timedelta(hours=1).value,
        "3H": pd.Timedelta(hours=3).value,
        "1D": pd.Timedelta(days=1).value,
        "1W": pd.Timedelta(days=7).value,
    }

    # Preserve the existing behavior when the data have one exact,
    # recognizable cadence.
    for resolution, interval in fixed_intervals.items():
        if np.all(differences == interval):
            return resolution

    if all(
        current == previous + pd.offsets.MonthBegin(1)
        for previous, current in zip(index[:-1], index[1:])
    ):
        return "1MS"

    if all(
        current == previous + pd.offsets.YearBegin(1)
        for previous, current in zip(index[:-1], index[1:])
    ):
        return "1YS"

    # A series may have missing observations. Accept its declared base
    # cadence when every observed interval remains on that cadence.
    declared_interval = fixed_intervals.get(declared)
    if declared_interval is not None and np.all(differences % declared_interval == 0):
        return declared

    observed = sorted({str(pd.Timedelta(int(value), unit="ns")) for value in differences})
    raise ValueError(
        "Could not infer a supported native time interval. "
        f"Declared {declared_resolution!r}; observed intervals: "
        f"{observed[:10]}"
    )


def add_aggregate_statistics(
    data: xr.Dataset,
    variable: str,
    cell_area: xr.DataArray | None = None,
) -> xr.Dataset:
    """Add statistics used to combine spatial aggregate values correctly."""
    result = data.copy()
    if cell_area is None and "cell_area" in result:
        cell_area = result["cell_area"]
    if cell_area is None:
        latitude, _ = xr.broadcast(result["latitude"], result["longitude"])
        cell_area = np.cos(np.deg2rad(latitude)).clip(min=0)
        cell_area = cell_area.transpose("y", "x")
        cell_area.name = "cell_area"
        cell_area.attrs = {
            "long_name": "relative grid-cell area",
            "units": "relative",
        }

    values = result[variable]
    valid = values.notnull()
    result["polaris_weighted_sum"] = (values * cell_area).where(valid, 0)
    result["polaris_weight_sum"] = cell_area.where(valid, 0).transpose(*values.dims)
    result["polaris_min"] = values
    result["polaris_max"] = values
    for name in ("polaris_weighted_sum", "polaris_min", "polaris_max"):
        result[name].attrs = values.attrs.copy()
    result["polaris_weight_sum"].attrs = {
        "long_name": "sum of valid spatial weights",
        "units": cell_area.attrs.get("units", "1"),
    }
    return result


def aggregate_records(
    records: list[dict],
    *,
    settings=None,
    delete_sources: bool = False,
) -> list[dict]:
    """Aggregate all records before optionally removing the inputs."""
    settings = settings or get_settings()
    with staged_store(settings) as staged:
        written = ingest_batch(records, staged)
        from storage.ingest_data.ingest_data import validate_existing_store

        published = validate_existing_store(staged)
        touched = {r["partition_id"] for r in written}
    if delete_sources:
        for record in records:
            Path(record["file_path"]).unlink()
    return [r for r in published if r["partition_id"] in touched]


def _clear_metadata_atomically(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".partial",
    )
    os.close(descriptor)
    Path(temporary_name).replace(path)


def aggregate_standardized_metadata(*, settings=None) -> list[dict]:
    """Run the hierarchy and consume its standardized inputs on success."""
    settings = settings or get_settings()
    records = read_metadata(settings.standardized_data_)
    written = aggregate_records(records, settings=settings)
    _clear_metadata_atomically(settings.standardized_data_)
    for record in records:
        Path(record["file_path"]).unlink()
    return written
