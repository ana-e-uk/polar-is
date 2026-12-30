"""Local data selectors, temperature normalization and independent retention policies."""

import json

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from polaris.config import get_settings
from storage.grid_topology import CARRA_DOMAINS
from storage.ingest_data import ingest_data as driver
from storage.ingest_data.standardize import prepare_source, standardize

CDS = "copernicusclimatedatastore"


def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv("POLARIS_DATA_ROOT", str(tmp_path / "data"))
    # Read the overridden config without changing the other tests' cached settings.
    return get_settings.__wrapped__()


def test_local_fields_sharing_one_file_can_have_separate_policies(tmp_path, monkeypatch):
    settings = isolated_store(tmp_path, monkeypatch)
    rows = [dict(repository=CDS, dataset="carra_pressure_level", variable=v,
                 spatial_resolution=2.5, temporal_resolution="3H",
                 additional_parameters={"region": "east", "pressure_level": level})
            for v, level in [("t", 70), ("z", 70), ("t", 50), ("ccl", 10)]]
    settings.downloaded_data_.parent.mkdir(parents=True)
    settings.downloaded_data_.write_text("".join(
        json.dumps(dict(row, file_paths=[str(tmp_path / "carra.nc")], keep_source=True)) + "\n"
        for row in rows
    ))
    policy = tmp_path / "manage.json"
    policy.write_text(json.dumps([
        dict(row, aggregation="average", levels=[{"space": "source", "time": time}])
        for row, time in zip(rows[:3], ("source", "day", "month"), strict=True)
    ]))
    policies = {}
    selected, remaining = driver.select_data_to_manage(settings, policy, policies=policies)
    assert [r["variable"] for r in remaining] == ["ccl"]
    assert [policies[driver._policy_key(r)]["levels"][0]["time"] for r in selected] == [
        "source", "day", "month"
    ]


def test_pressure_fields_are_independent_and_only_selected_data_is_written(tmp_path, monkeypatch):
    settings = isolated_store(tmp_path, monkeypatch)
    assert settings.product_index == tmp_path / "data" / "metadata.jsonl"
    assert settings.combined_dataset["cache_dir"] == tmp_path / "data" / "regridding"
    path = tmp_path / "carra.nc"
    levels = [10, 20, 30, 50, 70]
    dims = ("valid_time", "pressure_level", "latitude", "longitude")
    fields = {"ccl": "%", "z": "m**2 s**-2", "t": "K"}
    sample = np.broadcast_to(np.array(levels)[None, :, None, None], (2, 5, 2, 2))
    xr.Dataset(
        {name: (dims, sample + i * 100, {"units": unit})
         for i, (name, unit) in enumerate(fields.items())},
        coords={"valid_time": pd.date_range("2015-01-01", periods=2, freq="3h"),
                "pressure_level": ("pressure_level", levels, {"units": "hPa"}),
                "latitude": [70., 71.], "longitude": [10., 11.]},
    ).to_netcdf(path, encoding={v: {"chunksizes": (1, 1, 2, 2)} for v in fields})
    # A tiny rectangular test grid exercises the real batch driver and catalog.
    monkeypatch.setitem(CARRA_DOMAINS, "east", (2, 2))
    rows = [dict(repository=CDS, dataset="carra_pressure_level", variable=v,
                 spatial_resolution=2.5, temporal_resolution="3H",
                 additional_parameters={"region": "east", "pressure_level": p})
            for p in levels for v in fields]
    manifest = tmp_path / "local.jsonl"
    manifest.write_text("".join(json.dumps(dict(r, file_paths=[str(path)])) + "\n" for r in rows))
    policy = tmp_path / "manage.json"
    policy.write_text(json.dumps([
        dict(r, aggregation="average", levels=[{"space": "source", "time": "source"}])
        for r in rows
    ]))
    result = driver.ingest_data(settings=settings, data_to_manage=policy,
                                downloaded_manifest=manifest)
    assert result["input_records"] == 15
    assert result["input_bytes"] == path.stat().st_size
    catalog = {r["dataset_variant_id"]: r for r in driver._read_jsonl(settings.datasets_catalog)}
    assert len(catalog) == 5
    stored = driver.validate_existing_store(settings)
    assert len(stored) == 15
    for part in stored:
        variant = catalog[part["dataset_variant_id"]]
        assert set(variant["variables"]) == {"cloud_cover", "geopotential", "temperature"}
        level = variant["additional_parameters"]["pressure_level"]
        name = part["variable"]
        delta = {"cloud_cover": 0, "geopotential": 100, "temperature": 200}[name]
        with xr.open_dataset(settings.products_dir.parent / part["relative_path"]) as ds:
            assert set(ds.data_vars) == {name}
            assert "pressure_level" not in ds.dims
            np.testing.assert_array_equal(ds[name], level + delta)


@pytest.mark.parametrize("units", ["degree_Celsius", "Celsius", "degC", "°C", "C"])
def test_decoded_temperatures_become_kelvin_without_changing_missing_values(tmp_path, units):
    path = tmp_path / "tg.nc"
    source = xr.Dataset(
        {"tg": (("time", "lat", "lon"), [[[-2., np.nan], [0., 25.]]],
                {"units": units, "valid_range": np.array([-2., 35.])}),
         "unused": (("time", "lat", "lon"), np.ones((1, 2, 2)))},
        coords={"time": [np.datetime64("2015-01-01")], "lat": [1., 2.], "lon": [-0.05, 0.05]},
    )
    source.to_netcdf(path, encoding={"tg": {"dtype": "int16", "scale_factor": 0.01,
                                            "_FillValue": -9999, "zlib": True}})
    record = dict(repository=CDS, dataset="eobs_daily", variable="tg",
                  file_paths=[str(path)], keep_source=True)
    meta = tmp_path / "metadata.jsonl"
    standardize([record], tmp_path / "stage", meta)
    with xr.open_dataset(json.loads(meta.read_text())["file_path"]) as ds:
        assert "unused" not in ds
        assert ds.mean_air_temperature.attrs["units"] == "K"
        np.testing.assert_allclose(ds.longitude, [-0.05, 0.05])
        np.testing.assert_allclose(ds.longitude_bounds, [[-0.1, 0.], [0., 0.1]])
        np.testing.assert_allclose(ds.mean_air_temperature, source.tg + 273.15)
        np.testing.assert_allclose(ds.mean_air_temperature.attrs["valid_range"], [271.15, 308.15])
        assert ds.mean_air_temperature.encoding["zlib"]
    assert path.exists()


def test_uppercase_kelvin_units_and_missing_pressure_label():
    data = xr.Dataset(
        {"SST": (("time", "lat", "lon"), [[[282.]]], {"UNITS": "K"})},
        coords={"time": [np.datetime64("2018-01-01")], "lat": [1.], "lon": [2.]},
    )
    result, name, _ = prepare_source(
        data, record=dict(repository="noaancei", dataset="emsst", variable="SST"))
    assert result[name].item() == 282.
    assert result[name].attrs == {"units": "K"}
    assert data.SST.attrs == {"UNITS": "K"}

    record = dict(repository=CDS, dataset="carra_pressure_level", variable="t",
                  additional_parameters={"region": "east", "pressure_level": 10})
    pressure = data.rename({"SST": "t"}).expand_dims(pressure_level=[7000])
    pressure.pressure_level.attrs["units"] = "Pa"
    with pytest.raises(ValueError, match="10 hPa"):
        prepare_source(pressure, record=record)
