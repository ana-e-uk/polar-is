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
from storage.hierarchy import FREQUENCIES as _XR_FREQUENCY
from storage.hierarchy import (
    complete_period_labels,
    normalize_temporal_resolution,
)
from storage.ingest_data.incremental import ingest_native
from storage.ingest_data.product_partitions import (
    _preserve_compression,
)
from storage.ingest_data.publication import staged_store
from storage.ingest_data.standardize import read_metadata

_RESOLUTION_ORDER = {
    "1H": 0,
    "3H": 1,
    "1D": 2,
    "1W": 3,
    "1MS": 4,
    "1YS": 5,
}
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


def _resample_reduce(
    array: xr.DataArray,
    frequency: str,
    method: str,
) -> xr.DataArray:
    resampler = array.resample(timestamp=_XR_FREQUENCY[frequency])
    try:
        reducer = getattr(resampler, method)
    except AttributeError as error:
        raise ValueError(f"Unsupported temporal reducer: {method!r}") from error
    if method == "sum":
        result = reducer(skipna=True, keep_attrs=True)
        return result.where(array.resample(timestamp=_XR_FREQUENCY[frequency]).count() > 0)
    return reducer(skipna=True, keep_attrs=True)


def temporally_aggregate(
    data: xr.Dataset,
    variable: str,
    native_resolution: str,
    target_resolution: str,
    method: str,
) -> xr.Dataset:
    """Aggregate time and discard target periods without full native coverage."""
    native = normalize_temporal_resolution(native_resolution)
    target = normalize_temporal_resolution(target_resolution)
    if _RESOLUTION_ORDER[target] < _RESOLUTION_ORDER[native]:
        raise ValueError(f"Cannot aggregate {native} data to finer {target} data")
    if target == native:
        return data
    if "timestamp" not in data.dims:
        raise ValueError("Dataset must have a timestamp dimension")

    valid_labels = complete_period_labels(data["timestamp"], native, target)
    scientific = _resample_reduce(data[variable], target, method)
    result = scientific.to_dataset(name=variable)
    has_statistics = all(name in data for name in AGGREGATE_STATISTICS)
    for name, array in data.data_vars.items():
        if name == variable or name in AGGREGATE_STATISTICS:
            continue
        if "timestamp" in array.dims:
            auxiliary = array.resample(timestamp=_XR_FREQUENCY[target])
            if name == "source_count":
                result[name] = auxiliary.max(skipna=True, keep_attrs=True)
            else:
                result[name] = auxiliary.first(keep_attrs=True)
        else:
            result[name] = array
    if has_statistics:
        result["polaris_min"] = (
            data["polaris_min"].resample(timestamp=_XR_FREQUENCY[target]).min(skipna=True)
        )
        result["polaris_max"] = (
            data["polaris_max"].resample(timestamp=_XR_FREQUENCY[target]).max(skipna=True)
        )
        if method == "mean":
            result["polaris_weighted_sum"] = (
                data["polaris_weighted_sum"].resample(timestamp=_XR_FREQUENCY[target]).sum()
            )
            result["polaris_weight_sum"] = (
                data["polaris_weight_sum"].resample(timestamp=_XR_FREQUENCY[target]).sum()
            )
        else:
            valid = scientific.notnull()
            result["polaris_weighted_sum"] = (scientific * data["cell_area"]).where(valid, 0)
            result["polaris_weight_sum"] = data["cell_area"].where(valid, 0)
    for name, coordinate in data.coords.items():
        if name == "timestamp" or name in result.coords:
            continue
        if "timestamp" in coordinate.dims:
            result = result.assign_coords(
                {
                    name: coordinate.resample(timestamp=_XR_FREQUENCY[target]).first(
                        keep_attrs=True
                    )
                }
            )
        else:
            result = result.assign_coords({name: coordinate})
    result = result.sel(timestamp=valid_labels)
    for name in result.data_vars:
        if name in data.data_vars:
            _preserve_compression(data[name], result[name])
    result.attrs = data.attrs.copy()
    return result


def _coarsen_reduce(
    array: xr.DataArray,
    factor: int,
    method: str,
) -> xr.DataArray:
    windows = {dimension: factor for dimension in ("y", "x") if dimension in array.dims}
    if not windows:
        return array
    if method == "first":
        # The first element of windows [0:factor], [factor:2*factor], ...
        # is exactly the strided selection 0, factor, 2*factor, ... . This
        # preserves all non-spatial dimensions and works for NumPy, Dask,
        # numeric, and non-numeric arrays without xarray's reduce callback
        # having to interpret its temporary window axes.
        return array.isel({dimension: slice(0, None, factor) for dimension in windows})
    coarsener = array.coarsen(windows, boundary="pad")
    try:
        reducer = getattr(coarsener, method)
    except AttributeError as error:
        raise ValueError(f"Unsupported spatial reducer: {method!r}") from error
    if method == "sum":
        result = reducer(keep_attrs=True)
        return result.where(array.coarsen(windows, boundary="pad").count() > 0)
    return reducer(keep_attrs=True)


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


def _circularly_coarsen_longitude(
    longitude: xr.DataArray,
    factor: int,
) -> xr.DataArray:
    radians = np.deg2rad(longitude)
    sine = _coarsen_reduce(np.sin(radians), factor, "mean")
    cosine = _coarsen_reduce(np.cos(radians), factor, "mean")
    result = np.rad2deg(np.arctan2(sine, cosine)) % 360
    result.attrs = longitude.attrs.copy()
    result.name = longitude.name
    return result


def _auxiliary_spatial_method(name: str, array: xr.DataArray) -> str:
    if name == "source_count":
        return "max"
    standard_name = str(array.attrs.get("standard_name", "")).lower()
    if standard_name == "cell_area" or "cell_area" in name.lower():
        return "sum"
    if "flag_values" in array.attrs or "flag_masks" in array.attrs:
        return "first"
    return "mean" if np.issubdtype(array.dtype, np.number) else "first"


def _coarsen_axis_bounds(
    bounds: xr.DataArray,
    dimension: str,
    factor: int,
) -> xr.DataArray:
    """Keep the outside edges of each coarsened rectilinear cell."""
    lower = _coarsen_reduce(bounds.isel(bounds=0), factor, "min")
    upper = _coarsen_reduce(bounds.isel(bounds=1), factor, "max")
    result = xr.concat([lower, upper], dim="bounds").transpose(dimension, "bounds")
    result = result.assign_coords(bounds=[0, 1])
    result.attrs = bounds.attrs.copy()
    return result


def spatially_aggregate(
    data: xr.Dataset,
    variable: str,
    factor: int,
    method: str,
) -> xr.Dataset:
    """Coarsen native y/x cells without reprojection, using padded edges."""
    if factor == 1:
        return data
    if factor < 1:
        raise ValueError("Spatial coarsening factor must be positive")

    has_statistics = all(name in data for name in AGGREGATE_STATISTICS)
    if method == "mean" and has_statistics:
        weighted_sum = _coarsen_reduce(data["polaris_weighted_sum"], factor, "sum")
        weight_sum = _coarsen_reduce(data["polaris_weight_sum"], factor, "sum")
        scientific = (weighted_sum / weight_sum).where(weight_sum > 0)
        scientific.attrs = data[variable].attrs.copy()
    else:
        scientific = _coarsen_reduce(data[variable], factor, method)
    result = scientific.to_dataset(name=variable)
    for name, array in data.data_vars.items():
        if name == variable or name in AGGREGATE_STATISTICS:
            continue
        if name in {"latitude_bounds", "longitude_bounds"}:
            continue
        if not ({"y", "x"} & set(array.dims)):
            result[name] = array
            continue
        auxiliary_method = _auxiliary_spatial_method(name, array)
        result[name] = _coarsen_reduce(
            array,
            factor,
            auxiliary_method,
        )
        if name == "source_count":
            result[name] = result[name].astype(array.dtype)

    if has_statistics:
        result["polaris_weighted_sum"] = _coarsen_reduce(
            data["polaris_weighted_sum"], factor, "sum"
        )
        result["polaris_weight_sum"] = _coarsen_reduce(
            data["polaris_weight_sum"], factor, "sum"
        )
        result["polaris_min"] = _coarsen_reduce(data["polaris_min"], factor, "min")
        result["polaris_max"] = _coarsen_reduce(data["polaris_max"], factor, "max")

    if "latitude" in data.coords:
        result = result.assign_coords(
            latitude=_coarsen_reduce(data["latitude"], factor, "mean")
        )
    if "longitude" in data.coords:
        result = result.assign_coords(
            longitude=_circularly_coarsen_longitude(data["longitude"], factor)
        )
    if "latitude_bounds" in data:
        result["latitude_bounds"] = _coarsen_axis_bounds(data["latitude_bounds"], "y", factor)
    if "longitude_bounds" in data:
        result["longitude_bounds"] = _coarsen_axis_bounds(data["longitude_bounds"], "x", factor)
    for name, coordinate in data.coords.items():
        if name in {"latitude", "longitude"} or name in result.coords:
            continue
        if {"y", "x"} & set(coordinate.dims):
            method_for_coordinate = (
                "mean" if np.issubdtype(coordinate.dtype, np.number) else "first"
            )
            result = result.assign_coords(
                {name: _coarsen_reduce(coordinate, factor, method_for_coordinate)}
            )
        else:
            result = result.assign_coords({name: coordinate})
    for name in result.data_vars:
        if name in data.data_vars:
            _preserve_compression(data[name], result[name])
    result.attrs = data.attrs.copy()
    result.attrs["polaris_coarseness_factor"] = factor
    return result


def aggregate_record(record: dict, *, settings=None) -> list[dict]:
    """Process a standardized record within the caller's staged store."""
    settings = settings or get_settings()
    with xr.open_dataset(record["file_path"], chunks={"timestamp": 24}) as native:
        return ingest_native(record, native, settings)


def aggregate_records(
    records: list[dict],
    *,
    settings=None,
    delete_sources: bool = False,
) -> list[dict]:
    """Aggregate all records; optionally remove sources after total success."""
    settings = settings or get_settings()
    written = []
    with staged_store(settings) as staged:
        for record in records:
            written.extend(aggregate_record(record, settings=staged))
        from storage.ingest_data.ingest_data import validate_existing_store

        # A later rectangle in this batch may have split an earlier product.
        # Report only its final, published children.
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
