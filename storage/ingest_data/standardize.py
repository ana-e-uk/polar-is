"""Standardize locally downloaded NetCDF records.

Input: ``downloaded_data.jsonl``

Output:
- consolidated NetCDFs with standardized units, coordinates, dimensions, variable names, and grid topology. 
- ``standardized_metadata.jsonl`` containing one record per input record
"""
import numpy as np
import xarray as xr
import json
import datetime
import random
import string
from uuid import uuid4
from pathlib import Path
from typing import Any

from polaris.config import get_settings
from storage.catalog import canonical_parameters
from storage.grid_topology import add_grid_topology
from storage.hierarchy import utc_index
from storage.ingest_data.downloaded_manifest import (
    consume_downloaded_records,
    downloaded_manifest_lock,
)


def _units(field):
    return field.attrs.get("units", field.attrs.get("UNITS"))


def _standardize_temperature(field):
    """Normalize absolute temperatures on decoded arrays, before policy checks."""
    names = (str(field.name), str(field.attrs.get("standard_name", "")))
    if not any(
        name == "temperature" or name.endswith("_temperature")
        or name.startswith("ice_temperature_layer_") or name == "temperature_of_snow_layer"
        for name in names
    ):
        return field

    units = str(_units(field)).casefold().replace("°", "").replace("_", "").replace(" ", "")
    celsius = units in {"c", "degc", "degreec", "degreesc", "celsius",
                        "degcelsius", "degreecelsius", "degreescelsius"}
    if not celsius and units not in {"k", "kelvin", "degk", "degreek", "degreesk",
                                    "degreekelvin", "degreeskelvin"}:
        return field

    attrs = dict(field.attrs)
    attrs.pop("UNITS", None)
    attrs["units"] = "K"
    if celsius:
        # xarray has already applied packing and masked fill values. Do not
        # reuse a Celsius scale/offset or integer dtype when serializing kelvin.
        for key in ("valid_min", "valid_max", "valid_range", "actual_range"):
            if key in attrs:
                bounds = np.asarray(attrs[key])
                if key != "actual_range" and bounds.dtype == field.encoding.get("dtype"):
                    bounds = bounds * field.encoding.get("scale_factor", 1) + field.encoding.get("add_offset", 0)
                attrs[key] = bounds + 273.15
        converted = field + 273.15
        converted.encoding = {
            k: field.encoding[k] for k in ("chunksizes", "zlib", "complevel", "shuffle")
            if k in field.encoding
        }
        field = converted
    result = field.copy(deep=False)
    result.attrs = attrs
    return result


def _select_pressure_level(source, variable, level):
    """Select one exact pressure label in hPa, never a positional index."""
    if "pressure_level" not in source.coords or "pressure_level" not in source[variable].dims:
        raise ValueError(f"{variable} has no pressure_level axis")
    axis = source.pressure_level
    units = str(_units(axis)).casefold()
    if units not in {"hpa", "pa", "mbar", "millibar"}:
        raise ValueError(f"Unknown pressure_level units: {_units(axis)!r}")
    label = level * 100 if units == "pa" else level
    if not axis.to_index().is_unique or label not in axis.to_index():
        raise ValueError(f"Expected a unique pressure_level of {level} hPa")
    result = source.sel(pressure_level=label, drop=True)
    # The provider's chunk tuple still includes the removed vertical axis.
    chunks = source[variable].encoding.get("chunksizes")
    if chunks:
        result[variable].encoding["chunksizes"] = tuple(
            size for dim, size in zip(source[variable].dims, chunks, strict=True)
            if dim != "pressure_level"
        )
    return result


def _select_field(source, variable, dataset):
    """Check field identity before combining files can hide conflicting metadata."""
    if variable not in source.data_vars:
        raise ValueError(
            f"Dataset variable {variable!r} was not found. Select one time/y/x variable from {list(source.data_vars)}"
        )
    selected = source[[variable]]
    if dataset == "carra_single_level" and variable == "sp":
        # CARRA parameter 134 is instantaneous surface pressure, distinct from MSL pressure.
        field = selected[variable]
        attrs = field.attrs
        if _units(field) != "Pa":
            raise ValueError(f"Expected CARRA surface pressure in Pa, got {_units(field)!r}")
        if (str(attrs.get("GRIB_paramId", 134)) != "134"
                or attrs.get("GRIB_typeOfLevel", "surface") != "surface"
                or attrs.get("standard_name") in {"air_pressure_at_mean_sea_level", "mean_sea_level_pressure"}):
            raise ValueError("CARRA sp metadata conflicts with surface pressure")
        if "units" not in attrs:
            selected[variable] = field.assign_attrs(units="Pa")
    return selected


def open_files(file_paths: list[str], *, variable: str, dataset: str | None = None) -> xr.Dataset:
    """Open and combine NetCDF files.

    Files are combined using their coordinates by concatenating
    adjacent time ranges. The data remain lazy until a later operation
    requires them to be read.
    """
    # Once xarray concatenates the files, only one set of variable attributes
    # survives. Check each input while its own units are still available.
    units = set()

    def validate(source):
        source = _select_field(source, variable, dataset)
        units.add(_units(source[variable]))
        if len(units) != 1:
            raise ValueError(f"Inconsistent units for {variable} across source files")
        return source

    return xr.open_mfdataset(
        file_paths,
        combine="by_coords",
        preprocess=validate,
        join="exact",
        parallel=False,
        data_vars="all",
    )

def _coord_role(name, coord):
    name_lower = name.lower()
    standard_name = coord.attrs.get("standard_name", "").lower()
    axis = coord.attrs.get("axis", "").upper()
    units = coord.attrs.get("units", "").lower()
    calendar = coord.attrs.get("calendar", "").lower()

    if standard_name == "latitude" or units in {
        "degrees_north", "degree_north"
    }:
        return "latitude"
    
    if standard_name == "longitude" or units in {
        "degrees_east", "degree_east"
    }:
        return "longitude"

    if standard_name == "projection_y_coordinate" or axis == "Y":
        return "y"

    if standard_name == "projection_x_coordinate" or axis == "X":
        return "x"

    if standard_name == "time" or axis == "T" or calendar or name_lower in {
        "time", 
        "timestamp", 
        "datetime", 
        "valid_time", 
        "forecast_time", 
        "forecast_reference_time",
    }:
        return "time"

    # Last-resort name-based guesses
    if name_lower in {"lat", "latitude"}:
        return "latitude"

    if name_lower in {"lon", "longitude", "long"}:
        return "longitude"

    if name_lower in {"x"}:
        return "x"

    if name_lower in {"y"}:
        return "y"

    return None

def inspect_grid(ds: xr.Dataset) -> tuple[xr.Dataset, dict]:
    roles = {}

    for name, coord in ds.coords.items():
        role = _coord_role(name, coord)

        if role is not None:
            if role in roles:
                raise ValueError(
                    f"Multiple coordinates detected for role {role}: "
                    f"{roles[role]!r} and {name!r}"
                )
            roles[role] = name

    dimension_candidates = {
        "time": {"time", 
                 "timestamp", 
                 "datetime", 
                 "valid_time", 
                 "forecast_time", 
                 "forecast_reference_time"},
        "y": {"y"},
        "x":{"x"},
    }

    for dim_name in ds.dims:
        name_lower = dim_name.lower()

        for role, candidates in dimension_candidates.items():
            if role not in roles and name_lower in candidates:
                roles[role] = dim_name

    if "time" not in roles:
        raise ValueError("Could not identify the time dimension")

    time_name = roles["time"]

    if time_name in ds.coords:
        time_coord = ds[time_name]  # NOTE: Is this necessary?

        if time_coord.ndim != 1:
            raise ValueError("The time coordinate must be one-dimensional")

        time_dim = time_coord.dims[0]
    else:
        time_dim = time_name

    has_lat_lon = "latitude" in roles and "longitude" in roles
    has_xy = "x" in roles and "y" in roles

    has_projection_metadata = False

    if has_xy:
        x_standard_name = ds[roles["x"]].attrs.get(
            "standard_name", ""
        ).lower()

        y_standard_name = ds[roles["y"]].attrs.get(
            "standard_name", ""
        ).lower()

        has_projection_metadata = (
            x_standard_name == "projection_x_coordinate"
            or y_standard_name == "projection_y_coordinate"
            or any(
                "grid_mapping" in variable.attrs
                for variable in ds.data_vars.values()
            )
        )

    if has_xy and has_projection_metadata:
        x_name = roles["x"]
        y_name = roles["y"]

        x_coord = ds[x_name]
        y_coord = ds[y_name]

        if x_coord.ndim != 1 or y_coord.ndim != 1:
            raise ValueError(
                "Projected x and y coordinates must be one-dimensional"
            )
        
        grid_type = "projected"
        y_dim = y_coord.dims[0]
        x_dim = x_coord.dims[0]

    elif has_lat_lon:
        latitude_name = roles["latitude"]
        longitude_name = roles["longitude"]

        latitude = ds[latitude_name]
        longitude = ds[longitude_name]

        if latitude.ndim == 1 and longitude.ndim == 1:
            grid_type = "rectilinear"
            y_dim = latitude.dims[0]
            x_dim = longitude.dims[0]

        elif (
            latitude.ndim == 2
            and longitude.ndim == 2
            and latitude.dims == longitude.dims
        ):
            grid_type = "curvilinear"
            y_dim, x_dim = latitude.dims

        else:
            raise ValueError(
                "Unsupported latitude/longitude coordinate structure"
            )

    else:
        raise ValueError(
            "Could not identify latitude/longitude or projected x/y"
            f"coordinates. Coordinates found: {list(ds.coords)}"
        )

    if len({time_dim, y_dim, x_dim}) != 3:
        raise ValueError(
            "Time, y, and x must be three distinct dimensions"
        )

    # Rename dimensions
    dimension_rename = {
        time_dim: "timestamp",
        y_dim: "y",
        x_dim: "x",
    }

    dimension_rename = {
        old: new
        for old, new in dimension_rename.items()
        if old != new
    }

    ds = ds.rename_dims(dimension_rename)

    # Rename coordinate variables
    coordinate_rename = {}

    if time_name in ds.variables:
        coordinate_rename[time_name] = "timestamp"

    if has_lat_lon:
        coordinate_rename[roles["latitude"]] = "latitude"
        coordinate_rename[roles["longitude"]] = "longitude"

    if grid_type == "projected":
        coordinate_rename[roles["y"]] = "projection_y"
        coordinate_rename[roles["x"]] = "projection_x"

    coordinate_rename = {
        old: new
        for old, new in coordinate_rename.items()
        if old != new
    }

    ds = ds.rename_vars(coordinate_rename)

    return ds, {"grid_type": grid_type}

def validate_lat_lon(ds, *, longitude_origin=0):
    lon = ds["longitude"]
    # Keep regional grids crossing Greenwich contiguous for cell bounds and area.
    if longitude_origin == 0:
        ds = ds.assign_coords(longitude=lon % 360)
    elif not ((lon >= longitude_origin) & (lon < longitude_origin + 360)).all():
        ds = ds.assign_coords(longitude=(lon - longitude_origin) % 360 + longitude_origin)

    lon = ds["longitude"]
    if lon.ndim == 1 and lon.to_index().has_duplicates:
        raise ValueError(
            "Longitude conversion produced duplicate coordinates"
        )
    
    lat = ds["latitude"]

    lat_min = lat.min().compute().item()
    lat_max = lat.max().compute().item()

    if lat_min < -90 or lat_max > 90:
        raise ValueError(
            f"Latitude values must be between -90 and 90; "
            f"found {lat_min} to {lat_max}"
        )
    
    return ds

def sort_lat_lon(ds, lat_name="latitude", lon_name="longitude", *, longitude_origin=0):
    ds = validate_lat_lon(ds, longitude_origin=longitude_origin)

    lat= ds[lat_name]
    if lat.ndim == 1 and lat[0] > lat[-1]:
        ds = ds.sortby(lat_name)

    lon = ds[lon_name]
    if lon.ndim == 1:
        ds = ds.sortby(lon_name)
    
    return ds

def unique_output_path(
    directory: Path,
    unique_type="uuid",
    extension="nc",
    max_attempts=10,
):

    directory.mkdir(parents=True, exist_ok=True)

    for _ in range(max_attempts):

        if unique_type == "uuid":
            fn = f"{uuid4().hex}.{extension}"
        
        elif unique_type == "time":
            time_stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            fn = f"{time_stamp}.{extension}"
    
        elif unique_type == "random":
            rand_str = "".join(random.choices(string.ascii_letters + string.digits, k=4))
            now = datetime.datetime.now()
            ts = f"{now.day:02d}{now.microsecond:06d}"
            fn = f"{ts}_{rand_str}.{extension}"

        else:
            raise ValueError(
                f"Unsupported unique path type: {unique_type!r}"
            )

        path = directory / fn
        if not path.exists():
            return path
    
    raise ValueError(
        f"Could not generate a unique output path after {max_attempts} attempts."
    )

def get_standard_var_name(
    ds: xr.Dataset, record: dict[str, Any], *, settings=None
) -> tuple[xr.Dataset, str]:
    """Rename a dataset's scientific variable to its configured standard name."""
    settings = settings or get_settings()
    name_in_dataset = record["variable"]

    try:
        standard_var_name = settings.name_docs[record["repository"]][
            record["dataset"]
        ]["variables"][name_in_dataset]
    except KeyError as error:
        raise ValueError(
            "No standard variable mapping for "
            f"{record['repository']}/{record['dataset']}/{name_in_dataset}"
        ) from error

    if name_in_dataset not in ds.data_vars:
        raise ValueError(
            f"Dataset variable {name_in_dataset!r} was not found; "
            f"available data variables: {list(ds.data_vars)}"
        )

    if name_in_dataset != standard_var_name:
        if standard_var_name in ds.variables:
            raise ValueError(
                f"Cannot rename {name_in_dataset!r} to {standard_var_name!r}: "
                "the standard name already exists in the dataset"
            )
        ds = ds.rename_vars({name_in_dataset: standard_var_name})

    return ds, standard_var_name


def remove_singleton_source_coordinates(ds: xr.Dataset) -> xr.Dataset:
    """Move technical singleton coordinates to provenance attributes."""
    result = ds
    retained = {
        "timestamp",
        "y",
        "x",
        "latitude",
        "longitude",
        "projection_y",
        "projection_x",
        "crs",
    }
    for name in tuple(result.coords):
        coordinate = result[name]
        if name in retained or coordinate.size != 1:
            continue
        value = coordinate.values.reshape(-1)[0]
        if isinstance(value, np.generic):
            value = value.item()
        result.attrs[f"polaris_source_coordinate_{name}"] = value
        result = result.drop_vars(name)
    # An auxiliary coordinate may use the only timestamp of a correction.
    # Remove only singleton provider axes, including those without coordinates.
    extra = [d for d, n in result.sizes.items() if n == 1 and d not in retained]
    return result.squeeze(extra, drop=True)


def prepare_source(source, *, record=None, variable=None, settings=None, metadata_only=False):
    """Normalize the same axes, singleton dimensions and grid for inspection and ingestion."""
    selector = record or {}
    variable = selector.get("variable", variable)
    if variable is not None:
        source = _select_field(source, variable, selector.get("dataset"))
        level = canonical_parameters(selector.get("additional_parameters", {})).get("pressure_level")
        if level is not None:
            source = _select_pressure_level(source, variable, level)
    data, info = inspect_grid(source)
    labels = data.timestamp.to_index()
    if isinstance(labels, xr.CFTimeIndex) or getattr(labels, "tz", None) is not None:
        data = data.assign_coords(timestamp=utc_index(labels))
    kind = info["grid_type"]
    if kind == "rectilinear":
        names = (settings or get_settings()).name_docs
        datasets = names.get(selector.get("repository"), {})
        grid = datasets.get(selector.get("dataset"), {}).get("grid", {})
        data = sort_lat_lon(data, longitude_origin=grid.get("longitude_origin", 0))
    elif kind == "curvilinear":
        data = validate_lat_lon(data)
    data = remove_singleton_source_coordinates(data)
    if record is not None and not metadata_only:
        data, variable = get_standard_var_name(data, record, settings=settings)
    fields = [v for v in data.data_vars if set(data[v].dims) == {"timestamp", "y", "x"}]
    if variable is None and len(fields) == 1:
        variable = fields[0]
    if variable not in fields:
        raise ValueError(f"Select one time/y/x variable from {fields}")
    if not metadata_only:
        data[variable] = _standardize_temperature(data[variable])
    data, kind = add_grid_topology(data, variable, kind)
    return data, variable, kind


def read_metadata(path: Path) -> list[dict[str, Any]]:
    """Read all metadata records."""

    with path.open("r", encoding="utf-8") as file:
        return [
            json.loads(line)
            for line in file
            if line.strip()
        ]

def write_metadata(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    with path.open("a", encoding="utf-8") as file:
        for record in records:
            json.dump(record, file)
            file.write("\n")

def standardize(records, tmp_dir, metadata_output, *, settings=None) -> None:

    settings = settings or get_settings()

    standardized_metadata = []
    source_paths = set()
    retained = {Path(path).resolve() for r in records if r.get("keep_source")
                for path in r["file_paths"]}

    for record in records:
        file_paths = record["file_paths"]
        if not record.get("keep_source"):
            source_paths.update(file_paths)

        # Read in all files in list
        with open_files(file_paths, variable=record["variable"], dataset=record["dataset"]) as data:

            data, standard_var_name, grid_type = prepare_source(data, record=record, settings=settings)
            # Save info of new file
            output_path = unique_output_path(directory=tmp_dir, unique_type="time")
            data.to_netcdf(output_path)

        standardized_record = {
            **record,
            "file_path": str(output_path),
            "grid_type": grid_type,
        }
        standardized_record.pop("file_paths")
        standardized_record["variable"] = standard_var_name
        standardized_metadata.append(standardized_record)


    write_metadata(metadata_output, standardized_metadata)

    # Delete source files once consolidated and standardized data is saved.
    for path in source_paths:
        if Path(path).resolve() not in retained:
            Path(path).unlink()

if __name__ == "__main__":

    settings = get_settings()
    data_to_add = settings.downloaded_data_
    tmp_dir = settings._standardized
    metadata_output = settings.standardized_data_

    with downloaded_manifest_lock(data_to_add):
        records = read_metadata(data_to_add)
        standardize(records, tmp_dir, metadata_output)
        consume_downloaded_records(
            data_to_add,
            records,
            manifest_locked=True,
        )
