"""Read-only source inspection and isolated NetCDF preparation for initialization."""

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from polaris.config import get_settings
from storage.grid_topology import CARRA_DOMAINS, canonical_grid_id
from storage.ingest_data.estimate import _source_window
from storage.ingest_data.standardize import open_files, prepare_source
from storage.ingest_data.windows import Window
from storage.initialize.source import inspect_source, stage_slice


def record(path, **kwargs):
    return dict(dict(
        repository="copernicusclimatedatastore", dataset="era5_single_level",
        variable="2m_temperature", spatial_resolution=.25, temporal_resolution="1H",
        file_paths=[str(path)], additional_parameters={}, aggregation="average",
    ), **kwargs)


def prepared(row):
    with open_files(row["file_paths"], variable=row["variable"], dataset=row["dataset"]) as files:
        data, field, kind = prepare_source(files, record=row)
        grid, window = _source_window(data, dict(row, grid_type=kind))
        return data[field].load(), canonical_grid_id(grid), window


def test_packed_era_alias_sorted_axes_and_exact_subset(tmp_path):
    path = tmp_path / "raw.nc"
    dates = pd.date_range("2025-01-01", periods=5, freq="h")
    values = np.arange(45.).reshape(5, 3, 3)
    values[3, 2, 0] = np.nan
    xr.Dataset(
        {"t2m": (("valid_time", "lat", "lon"), values, {"units": "Celsius"}),
         "unused": (("lat", "lon"), np.zeros((3, 3)))},
        coords={"valid_time": dates, "lat": [61., 60.75, 60.5], "lon": [-1., -.75, -.5]},
    ).to_netcdf(path, encoding={"t2m": {"dtype": "int16", "scale_factor": .1, "_FillValue": -9999}})
    original = path.read_bytes()
    src = inspect_source(record(path), get_settings())
    assert src.window == Window(602, 1436, 605, 1439)
    assert src.canonical == "2m_temperature" and src.record["variable"] == "t2m"
    assert src.units == "K" and src.phase_seconds == 0
    assert src.input_bytes == len(original)
    window = Window(602, 1436, 604, 1438)
    part = stage_slice(src, dates[[1, 3]], window, tmp_path / "local")
    assert part["keep_source"] is True
    assert "grid_template" not in part
    data, grid_id, crop = prepared(part)
    assert (grid_id, crop) == (src.grid_id, window)
    assert data.timestamp.to_index().equals(dates[[1, 3]])
    np.testing.assert_array_equal(data.values, values[[1, 3], :0:-1, :2] + 273.15)
    assert path.read_bytes() == original
    with pytest.raises(ValueError, match="outside source"):
        stage_slice(src, dates, Window(0, 0, 2, 2), tmp_path)
    with pytest.raises(ValueError, match="subset"):
        stage_slice(src, dates + pd.Timedelta(days=5), window, tmp_path)
    path.write_bytes(original + b"changed")
    with pytest.raises(ValueError, match="changed"):
        stage_slice(src, dates, window, tmp_path)


@pytest.mark.parametrize("pixel_coordinates", [False, True])
def test_projected_pressure_crop_preserves_axis_grid_and_offsets(tmp_path, monkeypatch, pixel_coordinates):
    monkeypatch.setitem(CARRA_DOMAINS, "east", (3, 4))
    path = tmp_path / "carra.nc"
    attrs = dict(units="K", GRIB_gridType="lambert", GRIB_Latin1InDegrees=80.,
                 GRIB_Latin2InDegrees=80., GRIB_LoVInDegrees=326., GRIB_LaDInDegrees=80.,
                 GRIB_DxInMetres=2500., GRIB_DyInMetres=2500., GRIB_jScansPositively=1,
                 GRIB_latitudeOfFirstGridPointInDegrees=70.135,
                 GRIB_longitudeOfFirstGridPointInDegrees=340.592)
    dates = pd.date_range("2015-01-01", periods=3, freq="3h")
    values = np.arange(72.).reshape(3, 2, 3, 4)
    yy, xx = np.indices((3, 4))
    xr.Dataset(
        {"t": (("time", "pressure_level", "y", "x"), values, attrs)},
        coords={"time": dates, "pressure_level": ("pressure_level", [7000, 5000], {"units": "Pa"}),
                "latitude": (("y", "x"), 70.135 + yy * .02),
                "longitude": (("y", "x"), 340.592 + xx * .03),
                **({"x": np.arange(4), "y": np.arange(3)} if pixel_coordinates else {})},
    ).to_netcdf(path)
    row = record(path, dataset="carra_pressure_level", variable="t", spatial_resolution=2.5,
                 temporal_resolution="3H", additional_parameters={"pressure_level": "50", "region": "east"})
    src = inspect_source(row, get_settings())
    window = Window(1, 1, 3, 4)
    part = stage_slice(src, dates[1:], window, tmp_path / "stage")
    data, grid_id, crop = prepared(part)
    assert (grid_id, crop) == (src.grid_id, window)
    np.testing.assert_allclose(data.projection_x, src.grid.projection_x[1:])
    np.testing.assert_allclose(data.projection_y, src.grid.projection_y[1:])
    assert data.crs.attrs["grid_mapping_name"] == "lambert_conformal_conic"
    np.testing.assert_array_equal(data.values, values[1:, 1, 1:, 1:])
    with pytest.raises(ValueError, match="unique pressure_level"):
        inspect_source(dict(row, additional_parameters={"pressure_level": 10, "region": "east"}), get_settings())


def test_inspection_does_not_load_observations_or_accept_conflicting_cadence(tmp_path, monkeypatch):
    path = tmp_path / "sea.nc"
    dates = pd.date_range("2020-01-01 01:30", periods=5, freq="3h").delete(2)
    xr.Dataset(
        {"sea_surface_temperature": (("time", "lat", "lon"), np.zeros((4, 2, 2)), {"units": "degC"})},
        coords={"time": dates, "lat": [55., 55.25], "lon": [1, 1.25]},
    ).to_netcdf(path)
    row = record(path, repository="noaancei", dataset="whoi_cdr",
                 variable="sea_surface_temperature", temporal_resolution="3H")
    from xarray.backends.h5netcdf_ import H5NetCDFArrayWrapper
    original = xr.open_dataset
    monkeypatch.setattr(xr, "open_dataset", lambda *args, **kw: original(*args, engine="h5netcdf", **kw))
    read = H5NetCDFArrayWrapper.__getitem__

    def metadata_only(self, key):
        assert self.variable_name != "sea_surface_temperature"
        return read(self, key)

    monkeypatch.setattr(H5NetCDFArrayWrapper, "__getitem__", metadata_only)
    src = inspect_source(row, get_settings())
    assert src.times.equals(dates) and src.phase_seconds == 5400
    for attrs in (dict(temporal_resolution="1H"), dict(additional_parameters={"height": 10}),
                  dict(spatial_resolution=0.5), dict(variable="unknown"), dict(remote={})):
        with pytest.raises(ValueError):
            inspect_source(dict(row, **attrs), get_settings())


def test_signed_longitude_crop_retains_original_domain(tmp_path):
    path = tmp_path / "eobs.nc"
    dates = pd.date_range("2024-02-28", periods=3)
    xr.Dataset(
        {"tg": (("time", "lat", "lon"), np.zeros((3, 2, 3)), {"units": "Celsius"})},
        coords={"time": dates, "lat": [55., 55.1], "lon": [-.1, 0., .1]},
    ).to_netcdf(path)
    row = record(path, dataset="eobs_daily", variable="tg", spatial_resolution=.1,
                 temporal_resolution="1D")
    src = inspect_source(row, get_settings())
    subset = Window(0, 0, 1, 2)
    part = stage_slice(src, dates[1:2], subset, tmp_path / "local")
    data, grid_id, crop = prepared(part)
    assert (grid_id, crop) == (src.grid_id, subset)
    np.testing.assert_allclose(data.longitude, [-.1, 0.])
    np.testing.assert_allclose(data, 273.15)


def test_conflicting_height_rejected(tmp_path):
    path = tmp_path / "t2m.nc"
    xr.Dataset(
        {"t2m": (("time", "latitude", "longitude"), np.ones((2, 2, 2)), {"units": "K"})},
        coords={"time": pd.date_range("2025-01-01", periods=2, freq="h"),
                "latitude": [61., 61.25], "longitude": [10., 10.25], "height": 15.},
    ).to_netcdf(path)
    with pytest.raises(ValueError, match="not at 2 m"):
        inspect_source(record(path), get_settings())
