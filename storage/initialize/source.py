"""Inspect mounted NetCDF sources and materialize only the requested batch."""

from dataclasses import dataclass
from pathlib import Path

import dask
import numpy as np
import pandas as pd
import xarray as xr

from polaris.config import Settings
from storage.bucket_lookup import bucket_windows
from storage.catalog import BucketWindowRecord
from storage.grid_topology import canonical_grid_id
from storage.hierarchy import normalize_temporal_resolution, product_policy, utc_index
from storage.ingest_data.aggregate_data import infer_native_temporal_resolution
from storage.ingest_data.estimate import _source_window
from storage.ingest_data.incremental import check_cadence
from storage.ingest_data.ingest_data import _normalize_record, _validate_record
from storage.ingest_data.product_partitions import write_netcdf
from storage.ingest_data.standardize import prepare_source
from storage.ingest_data.windows import Window


@dataclass(frozen=True)
class Source:
    """Describe a selected field in the original dataset's grid and UTC coordinates."""

    record: dict
    canonical: str
    grid: xr.Dataset
    grid_id: str
    window: Window
    times: pd.DatetimeIndex
    units: str
    buckets: list[BucketWindowRecord]
    revision: str
    input_bytes: int
    itemsize: int
    phase_seconds: int
    settings: Settings


def _revision(path):
    status = path.stat()
    return f"{status.st_size}:{status.st_mtime_ns}", status.st_size


def _select_alias(ds, requested, aliases):
    """Accept an alternate spelling only when it selects a single configured field."""
    canonical = aliases.get(requested, requested)
    matches = [v for v in ds.data_vars if aliases.get(v) == canonical]
    if requested in matches:
        return requested
    if len(matches) != 1:
        raise ValueError(f"Expected one source field for {requested!r}, found {matches}")
    return matches[0]


def _check_geometry(data, definition, resolution):
    """Check the native coordinate spacing against the configured physical grid."""
    grid = definition["grid"]
    if resolution not in grid["resolution"]:
        raise ValueError(f"Unsupported spatial resolution {resolution}")
    if grid["type"] == "rectilinear":
        axes = ("latitude", "longitude")
        steps = [float(x) for x in str(resolution).split(" x ")]
        if len(steps) == 1:
            steps *= 2
    else:
        axes = ("projection_y", "projection_x")
        steps = [float(resolution) * 1000] * 2
    for axis, step in zip(axes, steps, strict=True):
        if axis not in data or data[axis].ndim != 1:
            raise ValueError(f"Missing native {axis} axis")
        delta = np.diff(data[axis].values)
        if delta.size and not np.allclose(delta, np.copysign(step, delta[0]), rtol=2e-5, atol=2e-5):
            raise ValueError(f"Unexpected {axis} spacing for resolution {resolution}")


def _check_field(raw, field):
    """Check physical units after normalization and any supplied 2 m height labels."""
    units = field.attrs.get("units") or field.attrs.get("UNITS")
    expected = {"2m_temperature": "K", "sea_surface_temperature": "K", "surface_pressure": "Pa"}
    if not units or units != expected.get(field.name, units):
        raise ValueError(f"Unexpected or missing units for {field.name}: {units!r}")
    if field.name == "2m_temperature":
        for name in ("height", "heightAboveGround", "height_above_ground"):
            if name in raw.coords and not np.allclose(raw[name].values, 2):
                raise ValueError(f"{raw.name} is not at 2 m")
        if (raw.attrs.get("GRIB_typeOfLevel") == "heightAboveGround"
                and float(raw.attrs.get("GRIB_level", 2)) != 2):
            raise ValueError(f"{raw.name} is not at 2 m")
    return units


def inspect_source(record: dict, settings: Settings) -> Source:
    """Validate one local selector and its coordinates without reading observation values."""
    record = _normalize_record(record)
    _validate_record(record, 1)
    if "remote" in record or len(record["file_paths"]) != 1:
        raise ValueError("Each initialization selection requires one local file")
    path = Path(record["file_paths"][0])
    if not path.is_absolute() or not path.is_file():
        raise ValueError(f"Expected an absolute path to a readable source file: {path}")
    revision, size = _revision(path)
    definition = settings.name_docs[record["repository"]][record["dataset"]]
    params = record["additional_parameters"]
    allowed = definition.get("additional_parameters", {})
    if params.keys() != allowed.keys() or any(v not in allowed[k] for k, v in params.items()):
        raise ValueError(f"Unsupported parameters for {record['dataset']}: {params}")
    cadence = normalize_temporal_resolution(record["temporal_resolution"])
    if cadence not in definition["temporal_sampling"]:
        raise ValueError(f"Unsupported cadence {cadence} for {record['dataset']}")
    record.update(keep_source=True, temporal_resolution=cadence)
    record["levels"] = [level.to_dict() for level in product_policy(record, cadence, settings)]
    with xr.open_dataset(path, chunks="auto") as ds:
        alias = _select_alias(ds, record["variable"], definition["variables"])
        record["variable"] = alias
        data, canonical, kind = prepare_source(ds, record=record, settings=settings)
        units = _check_field(ds[alias], data[canonical])
        times = utc_index(data.timestamp)
        phase = check_cadence(times, cadence)
        if infer_native_temporal_resolution(times, cadence) != cadence:
            raise ValueError(f"Source timestamps disagree with declared cadence {cadence}")
        _check_geometry(data, definition, record["spatial_resolution"])
        grid, window = _source_window(data, dict(record, grid_type=kind))
        grid.load()
        itemsize = data[canonical].dtype.itemsize
    grid_id = canonical_grid_id(grid)
    buckets = bucket_windows(grid, grid_id, settings.container_grid)
    return Source(record, canonical, grid, grid_id, window, times, units, buckets,
                  revision, size, itemsize, phase, settings)


def stage_slice(source: Source, times, window: Window, directory: Path) -> dict:
    """Write a bounded local slice and retain its original grid indices and selectors."""
    path = Path(source.record["file_paths"][0])
    if _revision(path)[0] != source.revision:
        raise ValueError(f"Source changed since inspection: {path}")
    if source.window.intersection(window) != window:
        raise ValueError("Requested slice is outside source coverage")
    times = utc_index(times)
    indices = source.times.get_indexer(times)
    if not len(indices) or np.any(indices < 0) or np.any(np.diff(indices) <= 0):
        raise ValueError("Expected a nonempty ordered subset of source timestamps")
    if indices[-1] - indices[0] + 1 == len(indices):
        indices = slice(indices[0], indices[-1] + 1)
    y, x = window.slices(source.window)
    record = source.record.copy()
    alias = record["variable"]
    directory = Path(directory).resolve()
    output = directory / "slice.nc"
    if output.exists():
        raise FileExistsError(output)
    need_template = window != source.window and record["dataset"] != "era5_single_level"
    with dask.config.set(scheduler="single-threaded"), xr.open_dataset(path, chunks="auto") as ds:
        data, _, kind = prepare_source(ds, record=record, settings=source.settings)
        field = data[source.canonical].isel(timestamp=indices, y=y, x=x).rename(alias)
        field.attrs["units"] = source.units
        # Normalization selects one pressure label. Keep that axis for ingestion's selector.
        if "pressure_level" in record["additional_parameters"]:
            level = record["additional_parameters"]["pressure_level"]
            field = field.expand_dims(pressure_level=[level])
            field.pressure_level.attrs["units"] = "hPa"
        if kind == "projected":
            # Keep the selected projection axes. The original GRIB origin is for the full grid.
            field.attrs.pop("GRIB_gridType", None)
            # Provider pixel labels can otherwise masquerade as a second pair of projected axes.
            labels = [name for name in ("x", "y") if name in field.coords]
            if labels:
                field = field.drop_vars(labels)
                need_template = True
        # Store decoded values exactly once, without reapplying source packing or chunk shapes.
        write_netcdf(field.to_dataset().drop_encoding(), output)
    if need_template:
        template = directory / "grid.nc"
        if template.exists():
            raise FileExistsError(template)
        write_netcdf(source.grid.drop_encoding(), template)
        record.update(grid_template=str(template), grid_y_start=window.y, grid_x_start=window.x)
    if _revision(path)[0] != source.revision:
        raise ValueError(f"Source changed during extraction: {path}")
    return dict(record, file_paths=[str(output)])
