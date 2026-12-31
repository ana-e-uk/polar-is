"""Exercise the provider boundary without credentials or network calls."""

import json
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from test_ingest_data import _settings, _write_jsonl

from polaris.config import get_settings
from tests.catalog_fixtures import read_datasets, read_grids, read_products
from storage.grid_topology import era5_template
from storage.hierarchy import default_levels
from storage.ingest_data.estimate import estimate_ingestion
from storage.ingest_data.get_remote_data.get_remote_data import (
    describe_requests,
    plan_requests,
    retrieve_requests,
)
from storage.ingest_data.ingest_data import ingest_data, prep_storage
from storage.ingest_data.downloaded_manifest import _read_jsonl


def remote(**updates):
    record = dict(
        repository="copernicusclimatedatastore",
        dataset="era5_single_level",
        variable="t2m",
        temporal_resolution="1H",
        spatial_resolution=0.25,
        aggregation="average",
        levels=[{"space": "coarsen-2", "time": "day"}],
        additional_parameters={},
        remote=dict(start="2020-02-29", end="2020-03-01", coordinates=[10, 10.25, 20, 20.25]),
    )
    return {**record, **updates}


@pytest.mark.parametrize("days", [1, 365])
def test_storage_approval_uses_actual_grid_and_final_calendar_products(tmp_path, monkeypatch, days):
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2026-12", freq="M"))
    settings = _settings(tmp_path)
    settings.name_docs = get_settings().name_docs
    dates = pd.date_range("2025-01-01", periods=days * 24, freq="h")
    policy = remote(levels=default_levels(), remote=dict(start="2025-01-01", end=str(dates[-1].date())))
    requests = describe_requests([policy], settings)
    local = estimate_ingestion(54_312_192, era5_template(), dates, "1H", policy, settings=settings)
    assert len(requests) == (1 if days == 1 else 12)
    assert sum(r["storage_bytes"] for r in requests) == local["estimated_added_bytes"]
    assert sum(r["observations"] for r in requests) == 721 * 1440 * len(dates)
    if days == 1:
        assert requests[0]["storage_bytes"] < requests[0]["download_bytes"]
    else:
        assert sum(v["labels"] for v in local["levels"] if v["time"] == "year") == 2


def test_provider_calendar_seam_footprint_and_carra():
    settings = get_settings()
    record = remote()
    record["remote"]["coordinates"] = [-0.25, 0.25, 20, 20.25]
    planned = plan_requests(record, settings)
    assert len(planned) == 4
    assert [p.parameters["day"] for p in planned] == [["29"], ["29"], ["01"], ["01"]]
    assert planned[0].parameters["area"] == [20.25, 0, 20, 0.25]
    assert planned[1].parameters["area"] == [20.25, 359.75, 20, 359.75]
    assert planned[0].parameters["variable"] == ["2m_temperature"]
    request = remote(
        dataset="carra_height",
        variable="t",
        temporal_resolution="3H",
        spatial_resolution=2.5,
        additional_parameters={"height": "15m", "region": "west"},
        remote={"start": "2020-12-31", "end": "2021-01-01"},
    )
    first, second = plan_requests(request, settings)
    assert first.collection == "reanalysis-carra-height-levels"
    assert first.parameters["height_level"] == ["15_m"]
    assert first.parameters["domain"] == "west_domain"
    assert first.parameters["variable"] == ["temperature"]
    assert len(first.parameters["time"]) == 8
    assert second.parameters["year"] == ["2021"]
    with pytest.raises(ValueError, match="adapter"):
        plan_requests(remote(repository="noaancei"), settings)
    with pytest.raises(ValueError, match="parameter"):
        plan_requests(dict(request, additional_parameters={}), settings)


class FakeCDS:
    def __init__(self, fail_at=None, incomplete=False):
        self.calls = []
        self.fail_at = fail_at
        self.incomplete = incomplete

    def retrieve(self, collection, params):
        self.calls.append((collection, params))
        if len(self.calls) == self.fail_at:
            raise RuntimeError("download interrupted")
        start = "-".join(params[k][0] for k in ("year", "month", "day"))
        hours = 24 * len(params["day"]) - int(self.incomplete)
        times = pd.date_range(start, periods=hours, freq="h")
        north, west, south, east = params.get("area", (20.25, 10, 20, 10.25))
        latitude = np.arange(north, south-.125, -.25)
        longitude = np.arange(west, east+.125, .25)
        ds = xr.Dataset(
            {
                "t2m": (
                    ("valid_time", "latitude", "longitude"),
                    np.ones((hours, len(latitude), len(longitude))),
                    {"units": "K"},
                )
            },
            coords={
                "valid_time": times,
                "latitude": latitude,
                "longitude": longitude,
            },
        )
        return Mock(download=ds.to_netcdf)


def test_remote_first_ingestion_and_idempotent_retry_after_interruption(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    settings.name_docs = get_settings().name_docs
    record = remote()
    request = tmp_path / "requests.json"
    request.write_text(json.dumps([record, record]))
    client = FakeCDS(fail_at=2)
    monkeypatch.setitem(__import__("sys").modules, "cdsapi", Mock(Client=lambda: client))
    with pytest.raises(RuntimeError, match="interrupted"):
        ingest_data(settings=settings, data_to_manage=request)
    queued = _read_jsonl(settings.downloaded_data_)
    assert len(queued) == 1
    unrelated = dict(queued[0], request_id="other", file_paths=[str(tmp_path / "other.nc")])
    _write_jsonl(settings.downloaded_data_, queued + [unrelated])
    result = ingest_data(settings=settings, data_to_manage=request)
    assert result["input_records"] == 2
    assert len(client.calls) == 3
    assert _read_jsonl(settings.downloaded_data_) == [unrelated]
    index = read_products(settings)
    assert len(index) == 2
    assert len({row["grid_id"] for row in index}) == 1
    assert all(r["grid_y_start"] == 440 and r["grid_x_start"] == 40 for r in index)
    assert all(r["grid_y_stop"] == 442 and r["grid_x_stop"] == 42 for r in index)


def test_incomplete_download_is_never_queued(tmp_path):
    settings = _settings(tmp_path)
    settings.name_docs = get_settings().name_docs
    prep_storage(settings)
    with pytest.raises(ValueError, match="Incomplete time coverage"):
        retrieve_requests([remote()], settings, client=FakeCDS(incomplete=True))
    assert _read_jsonl(settings.downloaded_data_) == []
    assert not list(settings._downloaded.glob("*.nc"))


def test_missing_global_era5_coverage_is_not_queued(tmp_path):
    settings = _settings(tmp_path)
    settings.name_docs = get_settings().name_docs
    prep_storage(settings)
    record = remote(remote={"start": "2020-02-29", "end": "2020-02-29"})
    with pytest.raises(ValueError, match="Incomplete latitude coverage"):
        retrieve_requests([record], settings, client=FakeCDS())
    assert not _read_jsonl(settings.downloaded_data_)


def test_carra_grib_analysis_handoff(tmp_path, monkeypatch):
    """The GRIB decoder boundary is mocked, the NetCDF pipeline runs in full."""
    from storage.grid_topology import CARRA_DOMAINS
    monkeypatch.setitem(CARRA_DOMAINS, "west", (2, 2, *CARRA_DOMAINS["west"][2:]))
    settings = _settings(tmp_path)
    settings.name_docs = get_settings().name_docs
    request = remote(
        dataset="carra_height",
        variable="temperature",
        temporal_resolution="3H",
        spatial_resolution=2.5,
        additional_parameters={"height": "15m", "region": "west"},
        remote={"start": "2020-02-29", "end": "2020-02-29"},
    )
    times = pd.date_range("2020-02-29", periods=8, freq="3h")
    attrs = {
        "units": "K",
        "GRIB_gridType": "lambert",
        "GRIB_Latin1InDegrees": 80.0,
        "GRIB_Latin2InDegrees": 80.0,
        "GRIB_LoVInDegrees": 326.0,
        "GRIB_LaDInDegrees": 80.0,
        "GRIB_DxInMetres": 2500.0,
        "GRIB_DyInMetres": 2500.0,
        "GRIB_iScansNegatively": 0,
        "GRIB_jScansPositively": 1,
        "GRIB_latitudeOfFirstGridPointInDegrees": 70.135,
        "GRIB_longitudeOfFirstGridPointInDegrees": 340.592,
    }
    source = xr.Dataset(
        {"t": (("time", "y", "x"), np.full((8, 2, 2), 270.0), attrs)},
        coords={
            "time": times,
            "valid_time": ("time", times),
            "latitude": (("y", "x"), np.full((2, 2), 70.135)),
            "longitude": (("y", "x"), np.full((2, 2), 340.592)),
            "heightAboveGround": 15.0,
        },
    )
    opener = xr.open_dataset

    def open_raw(path, **options):
        if options.get("engine") == "cfgrib":
            return source
        return opener(path, **options)

    monkeypatch.setattr(xr, "open_dataset", open_raw)
    payload = b"mock provider GRIB file"
    client = Mock()
    client.retrieve.return_value.download.side_effect = lambda name: Path(name).write_bytes(payload)
    monkeypatch.setitem(__import__("sys").modules, "cdsapi", Mock(Client=lambda: client))
    path = tmp_path / "carra.json"
    path.write_text(json.dumps(request))
    assert ingest_data(settings=settings, data_to_manage=path)["new_partitions"] == 1
    assert read_grids(settings)[0]["grid_type"] == "projected"
    assert read_products(settings)[0]["variable"] == "temperature"
    assert _read_jsonl(settings.products_dir.parent / "transfers.jsonl")[0]["bytes"] == len(payload)


def test_shifted_era5_download_extends_policy_and_preserves_daily_totals(tmp_path, monkeypatch):
    """Extend the daily footprint while adding hours only for the second request."""
    settings = _settings(tmp_path)
    settings.name_docs = get_settings().name_docs
    request = tmp_path / "requests.json"
    client = Mock()

    def retrieve(collection, params):
        north, west, south, east = params["area"]
        latitude = np.arange(north, south - 0.01, -0.25)
        longitude = np.arange(west, east + 0.01, 0.25)
        timestamps = pd.date_range("2020-01-01", periods=24, freq="h")
        assert params["time"] == [f"{hour:02d}:00" for hour in range(24)]
        assert params["variable"] == ["total_precipitation"]
        data = xr.Dataset(
            {"tp": (("valid_time", "latitude", "longitude"),
                    np.ones((24, len(latitude), len(longitude))), {"units": "m"})},
            coords={"valid_time": timestamps, "latitude": latitude, "longitude": longitude},
        )
        return Mock(download=data.to_netcdf)

    client.retrieve.side_effect = retrieve
    monkeypatch.setitem(__import__("sys").modules, "cdsapi", Mock(Client=lambda: client))
    day = {"space": "source", "time": "day"}
    hour = {"space": "source", "time": "hour"}
    for west, levels in [(10, [day]), (11, [hour, day])]:
        selection = dict(start="2020-01-01", end="2020-01-01",
                         coordinates=[west, west + 1.25, 20, 20.25])
        request.write_text(json.dumps([
            remote(remote=selection, variable="tp", aggregation="accumulated", levels=[level])
            for level in levels
        ]))
        ingest_data(settings=settings, data_to_manage=request)
    assert client.retrieve.call_count == 2
    rows = read_products(settings)
    assert read_datasets(settings)[0]["variables"]["total_precipitation"][
        "levels"
    ] == [day, dict(hour, time="source")]
    assert {(r["grid_x_start"], r["grid_x_stop"], r["temporal_resolution"]) for r in rows} == {
        (40, 50, "Day"), (44, 50, "Source"),
    }
    for row in rows:
        with xr.open_dataset(settings.products_dir.parent / row["relative_path"]) as product:
            if row["temporal_resolution"] == "Day":
                np.testing.assert_allclose(product.polaris_sum, 24)
            else:
                assert product.sizes["timestamp"] == 24
                np.testing.assert_allclose(product.total_precipitation, 1)
