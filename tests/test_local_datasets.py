"""Local data selectors, scientific field checks and independent retention policies."""

import json

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from polaris.config import get_settings
from tests.catalog_fixtures import read_datasets
from storage.grid_topology import CARRA_DOMAINS
from storage.ingest_data import ingest_data as driver
from storage.ingest_data.incremental import combination_parameters
from storage.ingest_data.product_partitions import dataset_variant_identity
from storage.ingest_data.standardize import prepare_source, standardize
from storage.query_data.executor import execute_query

CDS = "copernicusclimatedatastore"


def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv("POLARIS_DATA_ROOT", str(tmp_path / "data"))
    # Read the overridden config without changing the other tests' cached settings.
    return get_settings.__wrapped__()


def test_carra_surface_pressure_uses_average_and_preserves_pa(tmp_path, monkeypatch):
    settings = isolated_store(tmp_path, monkeypatch)
    monkeypatch.setitem(CARRA_DOMAINS, "east", (2, 2))
    dataset = "carra_single_level"
    source = tmp_path / "pressure.nc"
    values = np.broadcast_to(100000 + 20. * np.arange(8)[:, None, None], (8, 2, 2))
    xr.Dataset(
        {"sp": (("time", "latitude", "longitude"), values,
                {"units": "Pa", "GRIB_paramId": 134, "standard_name": "surface_air_pressure"})},
        coords={"time": pd.date_range("2025-01-01", periods=8, freq="3h"),
                "latitude": [70., 71.], "longitude": [10., 11.]},
    ).to_netcdf(source)
    defaults = settings.access["aggregation"][dataset]
    assert "surface_pressure" in defaults["average"]
    row = dict(repository=CDS, dataset=dataset, variable="sp", temporal_resolution="3H",
               spatial_resolution=2.5, additional_parameters={"region": "east"})
    manifest = tmp_path / "local.jsonl"
    manifest.write_text(json.dumps(dict(row, file_paths=[str(source)])) + "\n")
    policy = tmp_path / "manage.json"
    policy.write_text(json.dumps(dict(row, aggregation="average",
                                      levels=[{"space": "source", "time": "day"}])))
    driver.ingest_data(settings=settings, data_to_manage=policy, downloaded_manifest=manifest)
    query = dict(repository=CDS, dataset=dataset, variable="surface_pressure",
                 additional_parameters={"region": "east"}, region=dict(west=9, east=12, south=69, north=72),
                 time_start="2025-01-01", time_end="2025-01-01", time_unit="Day",
                 coarseness_factor=1, function="timeseries", aggregation_method="mean")
    result, = execute_query(query, settings).groups
    assert result.data.surface_pressure.attrs["units"] == "Pa"
    np.testing.assert_allclose(result.data.surface_pressure, [100070.])


@pytest.mark.parametrize("bad_attrs", [
    {"units": "hPa"}, {"units": "Pa", "GRIB_paramId": 151},
    {"units": "Pa", "standard_name": "air_pressure_at_mean_sea_level"},
])
def test_carra_surface_pressure_checks_each_input_before_merge(tmp_path, monkeypatch, bad_attrs):
    settings = isolated_store(tmp_path, monkeypatch)
    paths = []
    for day, attrs in enumerate(({"units": "Pa"}, bad_attrs), 1):
        path = tmp_path / f"{day}.nc"
        xr.Dataset(
            {"sp": (("time", "latitude", "longitude"), np.ones((8, 2, 2)), attrs)},
            coords={"time": pd.date_range(f"2025-01-{day:02d}", periods=8, freq="3h"),
                    "latitude": [70., 71.], "longitude": [10., 11.]},
        ).to_netcdf(path)
        paths.append(str(path))
    row = dict(repository=CDS, dataset="carra_single_level", variable="sp",
               temporal_resolution="3H", spatial_resolution=2.5, additional_parameters={"region": "east"},
               file_paths=paths, keep_source=True, aggregation="average")
    with pytest.raises(ValueError, match="surface pressure"):
        driver.check_data([row], settings)
    assert not settings.catalog_db.exists()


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
    assert settings.catalog_db == tmp_path / "data" / "catalog.sqlite"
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
    catalog = {r["dataset_variant_id"]: r for r in read_datasets(settings)}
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


def test_equivalent_pressure_selectors_share_one_continuation_and_query(tmp_path, monkeypatch):
    settings = isolated_store(tmp_path, monkeypatch)
    monkeypatch.setitem(CARRA_DOMAINS, "east", (2, 2))
    base = dict(repository=CDS, dataset="carra_pressure_level", variable="t",
                temporal_resolution="3H", spatial_resolution=2.5)
    policy = tmp_path / "manage.json"
    policy.write_text(json.dumps(dict(
        base, additional_parameters={"region": "east", "pressure_level": "70"},
        aggregation="average", levels=[{"space": "source", "time": "source"}],
    )))
    manifest = tmp_path / "local.jsonl"
    for day, pressure in enumerate((70, 70.0), 1):
        path = tmp_path / f"day-{day}.nc"
        xr.Dataset(
            {"t": (("time", "pressure_level", "latitude", "longitude"),
                   np.full((8, 1, 2, 2), 270. + day), {"units": "K"})},
            coords={"time": pd.date_range(f"2025-01-{day:02d}", periods=8, freq="3h"),
                    "pressure_level": ("pressure_level", [7000], {"units": "Pa"}),
                    "latitude": [70., 71.], "longitude": [10., 11.]},
        ).to_netcdf(path)
        row = dict(base, file_paths=[str(path)],
                   additional_parameters={"region": "east", "pressure_level": pressure})
        manifest.write_text(json.dumps(row) + "\n")
        driver.ingest_data(settings=settings, data_to_manage=policy, downloaded_manifest=manifest)
    variant, = read_datasets(settings)
    assert len(driver.validate_existing_store(settings)) == 1
    for pressure in (70, 70.0, "70", "70.0"):
        query = dict(repository=CDS, dataset=base["dataset"], variable="temperature",
                     additional_parameters={"region": "east", "pressure_level": pressure},
                     time_start="2025-01-01", time_end="2025-01-02", time_unit="Source",
                     coarseness_factor=1, region=dict(west=9, east=12, south=69, north=72),
                     function="timeseries", aggregation_method="mean")
        assert dataset_variant_identity(query)[0] == variant["dataset_variant_id"]
        assert json.dumps(combination_parameters(query)) == '{"pressure_level": 70}'
        result, = execute_query(query, settings).groups
        np.testing.assert_allclose(result.data.temperature, np.repeat([271., 272.], 8))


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
