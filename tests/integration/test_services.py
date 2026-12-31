"""Use real local ERA5 responses at the provider boundary, with no external transfers."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
import sys
import time
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
import xarray as xr

from api.command_line.cli import PolarIsCLI
from api.command_line.client import PolarIsClient
from api.interface.app import api_settings, app
from polaris.services.acquisition import plan_download
from polaris.services.job_service import job_service
from polaris.services.query_log import append_query_log
from polaris.services.query_monitor import apply_plan, propose
from tests.catalog_fixtures import read_datasets, read_products
from storage.ingest_data.downloaded_manifest import _read_jsonl
from storage.limits import storage_bytes
from storage.query_data.executor import execute_query
from .local_data import CDS, ERA, check, ingest, levels, query, record, reference, source_path, store


class Archive:
    """Stand in for cdsapi.retrieve and return just the requested days and area."""

    def __init__(self):
        self.calls = []
        self.fail_at = None

    def retrieve(self, collection, params):
        self.calls.append(params)
        if self.fail_at == len(self.calls):
            raise RuntimeError("interrupted local transfer")
        north, west, south, east = params["area"]
        assert params["variable"] in ("2m_temperature", ["2m_temperature"])
        assert len(params["time"]) == 24
        with xr.open_dataset(source_path(ERA)) as src:
            time_index = src.get_index("valid_time")
            dates = time_index.strftime("%Y-%m-%d")
            requested = [f"{params['year'][0]}-{params['month'][0]}-{d}" for d in params["day"]]
            subset = src.sel(latitude=slice(north, south), longitude=slice(west, east))
            data = subset.isel(valid_time=dates.isin(requested)).load()
        return Mock(download=data.drop_encoding().to_netcdf)


@pytest.fixture
def service(tmp_path, monkeypatch):
    s, archive = store(tmp_path / "data"), Archive()
    monkeypatch.setenv("POLARIS_ACCESS_MODE", "anonymous")
    monkeypatch.setitem(sys.modules, "cdsapi", Mock(Client=lambda: archive))
    monkeypatch.setitem(app.dependency_overrides, api_settings, lambda: s)
    job_service.clear()
    # Avoid application startup cleanup against a developer's own store.
    client = TestClient(app)
    try:
        yield client, s, archive
    finally:
        client.close()
        job_service.clear()


def wait(client, job_id):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        job = client.get(f"/api/v1/jobs/{job_id}").json()
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(.025)
    pytest.fail("Timed out waiting for the local job")


def submit(client, q, outputs=("plot-json", "netcdf")):
    response = client.post("/api/v1/jobs", json=dict(query=q, outputs=outputs))
    assert response.status_code == 202, response.text
    return wait(client, response.json()["job_id"])


def decide(client, job, choice, expected="completed"):
    assert job["status"] == "awaiting_approval", job
    response = client.post(job["status_url"] + "/decision",
                           json=dict(proposal_id=job["proposal"]["id"], decision=choice))
    assert response.status_code == 202, response.text
    done = wait(client, job["job_id"])
    assert done["status"] == expected, done.get("error")
    return done


def test_decisions_only_missing_data_and_expiry(service, era):
    client, s, archive = service
    q = query(function="timeseries")
    means = reference(era, 8).reshape(3, 24).mean(1)
    first = submit(client, q)
    assert not archive.calls
    day = decide(client, first, "download")
    check(day["result"]["groups"][0]["data"]["values"], means[:1])
    assert len(archive.calls) == 1
    assert client.get("/api/catalog").json()["repositories"]
    assert client.get("/api/availability").json()["rows"]
    two = dict(q, time_end="2025-01-02")
    partial = decide(client, submit(client, two), "decline")
    values = partial["result"]["groups"][0]["data"]["values"]
    check(values[0], means[0])
    assert values[1] is None and partial["result"]["warnings"]
    fine = query(function="timeseries", time_unit="Hour", time_end="2025-01-01T01")
    estimate = decide(client, submit(client, fine), "estimate")
    group = estimate["result"]["groups"][0]
    assert group["coverage"]["estimated"] == [1, 1]
    check(group["data"]["values"], means[0])
    assert len(archive.calls) == 1
    exact = decide(client, submit(client, fine), "download")
    check(exact["result"]["groups"][0]["data"]["values"], reference(era, 8)[:2].ravel())
    assert read_datasets(s)[0]["variables"]["2m_temperature"]["levels"] == levels(
        (1, "day"), (1, "source"))
    pending = submit(client, two, ("plot-json", "png", "netcdf"))
    assert pending["proposal"]["records"][0]["remote"]["start"] == "2025-01-02"
    result = decide(client, pending, "download")
    assert [p["day"] for p in archive.calls] == [["01"], ["01"], ["02"]]
    group = result["groups"][0]
    assert client.get(group["png_url"]).content.startswith(b"\x89PNG\r\n\x1a\n")
    assert client.get(group["plot_json_url"]).status_code == 200
    with xr.open_dataset(BytesIO(client.get(group["data_url"]).content)) as data:
        check(data["2m_temperature"], means[:2])
    assert submit(client, two)["status"] == "completed"
    assert len(archive.calls) == 3 and len(_read_jsonl(s.query_log)) == 6
    with patch("polaris.services.job_service._now", return_value=datetime.now(timezone.utc)
               + timedelta(days=10)):
        job_service.cleanup_expired()
    assert client.get(group["data_url"]).status_code == 404
    assert not (s._query_results / "jobs" / result["job_id"]).exists()
    check(execute_query(two, s).groups[0].data["2m_temperature"], means[:2])


def test_failed_shard_is_resumed(service):
    client, s, archive = service
    q = query(function="timeseries", time_start="2025-01-31", time_end="2025-02-01")
    archive.fail_at = 2
    decide(client, submit(client, q), "download", "failed")
    assert len(_read_jsonl(s.downloaded_data_)) == 1
    retry = submit(client, q)
    assert retry["proposal"]["requests"][0]["queued"]
    done = decide(client, retry, "download")
    assert np.isfinite(done["result"]["groups"][0]["data"]["values"]).all()
    assert [p["day"] for p in archive.calls] == [["31"], ["01"], ["01"]]
    assert not _read_jsonl(s.downloaded_data_)


def test_monitor_approval_and_limits(service, tmp_path, era):
    _, s, archive = service
    day = era.isel(valid_time=slice(24))
    ingest(s, record(tmp_path / "first.nc", day, policy=levels((1, "hour"), (1, "day"))))
    now = datetime.now(timezone.utc)
    for age, unit in [(90, "Hour"), (0, "Day")]:
        append_query_log(s.query_log, job_id=str(age), owner="test", query=query(time_unit=unit),
                         outputs=("netcdf",), submitted_at=now-timedelta(days=age), client="api")
    before = s.catalog_db.read_bytes()
    s.access.update(total_storage_bytes=(storage_bytes(s)-1)*4//3)
    plan = propose(s, now=now)
    assert plan["queries"] == 2
    assert plan["remove"][0]["score"] == .125 and plan["retain"][0]["score"] == 1
    with pytest.raises(ValueError, match="approval"):
        apply_plan(plan, None, s)
    assert before == s.catalog_db.read_bytes()
    apply_plan(plan, plan["id"], s)
    assert [row["temporal_resolution"] for row in read_products(s)] == ["Day"]
    check(execute_query(query(), s).groups[0].data["2m_temperature"], reference(day).mean(0)[None])
    s.access.update(total_storage_bytes=1_000_000_000, download_limit_percent=0)
    assert propose(s)["deferred"]
    s.access.update(download_limit_percent=10)
    plan = propose(s)
    assert plan["download"] and not archive.calls
    assert apply_plan(plan, plan["id"], s)["transferred_bytes"] > 0
    assert len(archive.calls) == 1
    check(execute_query(query(time_unit="Hour"), s).groups[0].data["2m_temperature"], reference(day))


def test_historical_native_download_is_explicit_and_reusable(service, tmp_path, era, monkeypatch):
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2026-12", freq="M"))
    client, s, archive = service
    ingest(s, record(tmp_path / "history.nc", era))
    hourly = query(function="timeseries", time_unit="Hour")
    # The full 8 x 8 region can use factor 4. A 2 x 2 corner needs native values.
    assert submit(client, hourly)["status"] == "completed"
    coarse = plan_download(query(time_unit="Hour", coarseness_factor=4,
                                 time_start="2025-01-04", time_end="2025-01-04"), s)
    levels = coarse["records"][0]["levels"]
    assert levels.count({"space": "coarsen-4", "time": "source"}) == 1
    assert not any(level["time"] == "hour" for level in levels)
    assert [level["years"] for level in levels if "years" in level] == [["rolling-year"]]
    across_years = plan_download(dict(hourly, time_start="2024-12-31"), s)
    record_to_add, = across_years["records"]
    assert record_to_add["remote"]["start"] == record_to_add["remote"]["end"] == "2024-12-31"
    assert [v["years"] for v in record_to_add["levels"] if "years" in v] == [["rolling-year", 2024, 2025]]
    corner = dict(hourly, region=dict(west=10, east=10.25, south=52, north=52.25))
    pending = submit(client, corner)
    assert not archive.calls
    result = decide(client, pending, "download")
    check(result["result"]["groups"][0]["data"]["values"], reference(era, 2)[:24, 0, 0])
    saved = read_datasets(s)[0]["variables"]["2m_temperature"]["levels"]
    assert [v["years"] for v in saved if "years" in v] == [["rolling-year", 2025]]
    assert submit(client, corner)["status"] == "completed"
    assert len(archive.calls) == 1


def test_default_native_years_survive_approval_and_retirement(service, tmp_path, era, current_2025):
    _, s, archive = service
    ingest(s, record(tmp_path / "sample.nc", era))
    old = query(time_unit="Hour", time_start="2022-01-01", time_end="2022-01-01")
    proposal = plan_download(old, s)
    levels_requested = proposal["records"][0]["levels"]
    assert [v["years"] for v in levels_requested if "years" in v] == [["rolling-year", 2022]]
    recent = query(time_unit="Hour", time_start="2025-01-04", time_end="2025-01-04")
    requested = plan_download(recent, s)["records"][0]["levels"]
    assert [v["years"] for v in requested if "years" in v] == [["rolling-year"]]
    assert not archive.calls
    # Keep the two coarse levels in use so the monitor retires the native level.
    for i, (unit, factor) in enumerate([("Source", 4), ("Day", 2)]):
        append_query_log(s.query_log, job_id=str(i), owner="test",
                         query=query(time_unit=unit, coarseness_factor=factor),
                         outputs=("netcdf",), submitted_at=datetime.now(timezone.utc), client="api")
    s.access.update(total_storage_bytes=(storage_bytes(s)-1)*4//3)
    plan = propose(s)
    assert plan["remove"][0]["level"]["years"] == ["rolling-year"]
    apply_plan(plan, plan["id"], s)
    retained = read_datasets(s)[0]["variables"]["2m_temperature"]["levels"]
    assert not any("years" in level for level in retained)


def test_cli_download_and_plot(service, tmp_path, era, monkeypatch, capsys):
    client, s, archive = service
    ingest(s, record(tmp_path / "input.nc", era))

    def local_request(request, timeout):
        response = client.request(request.method, request.full_url, headers=dict(request.header_items()),
                                  content=request.data)
        response.raise_for_status()
        return BytesIO(response.content)

    monkeypatch.setattr("api.command_line.client.urlopen", local_request)
    shell = PolarIsCLI(PolarIsClient("http://testserver"), tmp_path / "exports")
    shell.onecmd(f"data_object temp {CDS} {ERA} 2m_temperature "
                 "2025-01-01 2025-01-03 Day 52 53.75 10 11.75 1 mean")
    shell.onecmd("download temp")
    assert s.name_docs[CDS][ERA]["citation"] in capsys.readouterr().out
    shell.onecmd("plot temp timeseries")
    assert s.name_docs[CDS][ERA]["citation"] in capsys.readouterr().out
    with xr.open_dataset(next(shell.output_directory.glob("*.nc"))) as result:
        check(result["2m_temperature"], reference(era).reshape(3, 24, 8, 8).mean(1))
    assert next(shell.output_directory.glob("*.png")).read_bytes().startswith(b"\x89PNG")
    assert not archive.calls
    assert [r["client"] for r in _read_jsonl(s.query_log)] == ["cli", "cli"]


def test_coarse_interior_downloads_only_missing_edge(service, tmp_path, era):
    client, s, archive = service
    day = era.isel(valid_time=slice(24))
    partial = day.isel(longitude=slice(6))
    ingest(s, record(tmp_path / "left.nc", partial, policy=levels((2, "day"))))
    q = query(function="timeseries")
    pending = submit(client, q)
    assert not archive.calls
    complete = decide(client, pending, "download")
    assert [p["area"] for p in archive.calls] == [[53.75, 11.5, 52, 11.75]]
    check(complete["result"]["groups"][0]["data"]["values"], reference(day, 8).mean())
    assert submit(client, q)["status"] == "completed"
    assert len(archive.calls) == 1
