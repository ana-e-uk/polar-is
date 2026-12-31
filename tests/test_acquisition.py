"""Approval, provider retry and administrator storage-policy regressions."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import sys
import time
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest
from test_access import settings_for_access, query, DATES
from test_ingestion_v1 import batch, levels, products
from test_remote_ingestion import FakeCDS

from api.interface.app import api_settings, app
from polaris.config import get_settings
from polaris.services.acquisition import acquire, plan_download
from polaris.services.job_service import job_service
from polaris.services.query_log import append_query_log
from polaris.services.query_monitor import apply_plan, propose
from tests.catalog_fixtures import read_datasets, read_products, read_support
from storage.ingest_data.downloaded_manifest import _read_jsonl
from storage.limits import storage_budget, storage_bytes
from storage.query_data.executor import execute_query


def remote_settings(tmp_path):
    base = get_settings()
    return replace(settings_for_access(tmp_path), name_docs=base.name_docs, access=dict(base.access),
                   combined_dataset=dict(base.combined_dataset, cache_dir=tmp_path / "cache"))


def remote_query(**changes):
    return query(**dict(dict(repository="copernicusclimatedatastore", dataset="era5_single_level",
                             variable="2m_temperature", time_unit="Day",
                             region=dict(west=10, east=10.25, south=20, north=20.25)), **changes))


def wait(client, job_id):
    for _ in range(500):
        job = client.get(f"/api/v1/jobs/{job_id}").json()
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(.02)
    pytest.fail("Timed out waiting for a job state change")


@pytest.fixture
def service(tmp_path, monkeypatch):
    settings = remote_settings(tmp_path)
    cds = FakeCDS()
    monkeypatch.setitem(sys.modules, "cdsapi", Mock(Client=lambda: cds))
    monkeypatch.setenv("POLARIS_ACCESS_MODE", "anonymous")
    app.dependency_overrides[api_settings] = lambda: settings
    job_service.clear()
    try:
        yield TestClient(app), settings, cds
    finally:
        app.dependency_overrides.clear()
        job_service.clear()


def submit(client, q):
    response = client.post("/api/v1/jobs", json=dict(query=q, outputs=["plot-json", "netcdf"]))
    assert response.status_code == 202, response.text
    return wait(client, response.json()["job_id"])


def decide(client, job, choice):
    response = client.post(job["status_url"] + "/decision",
                           json=dict(proposal_id=job["proposal"]["id"], decision=choice))
    assert response.status_code == 202, response.text
    return wait(client, job["job_id"])


def test_approve_decline_estimate_and_extend_policy(service):
    client, settings, cds = service
    job = submit(client, remote_query())
    assert job["status"] == "awaiting_approval", job
    assert not cds.calls
    assert job["proposal"]["download_bytes"] > 0
    assert client.post(job["status_url"] + "/decision",
                       json=dict(proposal_id="other", decision="download")).status_code == 409
    completed = decide(client, job, "download")
    assert completed["status"] == "completed", completed
    assert completed["result"]["groups"][0]["data"]["values"] == [1]
    assert len(cds.calls) == 1
    assert client.post(job["status_url"] + "/decision", json=dict(
        proposal_id=job["proposal"]["id"], decision="download")).status_code == 409
    q = remote_query(time_unit="Hour", time_end="2020-01-01T01")
    pending = submit(client, q)
    assert len(pending["proposal"]["requests"][0]["parameters"]["time"]) == 24
    assert decide(client, pending, "decline")["result"]["groups"] == []
    approx = decide(client, submit(client, q), "estimate")
    assert approx["result"]["groups"][0]["coverage"]["estimated"] == [1, 1]
    assert len(cds.calls) == 1
    finer = decide(client, submit(client, q), "download")
    assert finer["status"] == "completed", finer
    assert finer["result"]["groups"][0]["data"]["values"] == [1, 1]
    assert len(cds.calls) == 2
    assert [entry["accepted"] for entry in _read_jsonl(settings.query_log)] == [True] * 4
    variable = read_datasets(settings)[0]["variables"]["2m_temperature"]
    assert variable["levels"] == levels((1, "day"), (1, "source"))


def test_rejected_queries_logged_once_and_scored_when_plannable(service, monkeypatch):
    client, settings, _ = service
    q = remote_query()
    headers = {"X-Polaris-Client": "cli"}
    for data in (
        dict(query=q, outputs=[]),  # rejected by the API schema
        dict(query=dict(q, function="unknown"), outputs=["netcdf"]),
        dict(query=q, outputs=["invalid"]),
    ):
        assert client.post("/api/v1/jobs", headers=headers, json=data).status_code == 422
    monkeypatch.setattr(job_service, "max_active_jobs", 0)
    assert client.post("/api/v1/jobs", headers=headers, json=dict(query=q, outputs=["netcdf"])).status_code == 429
    entries = _read_jsonl(settings.query_log)
    assert len({row["job_id"] for row in entries}) == len(entries) == 4
    for row in entries:
        assert row["accepted"] is False
        assert (row["client"], row["owner"]) == ("cli", "anonymous")
        assert row["query"]["variable"] == q["variable"]
    now = datetime.fromisoformat(entries[0]["submitted_at"])
    plan = propose(settings, now=now)
    assert plan["queries"] == 4 and plan["ignored"] == 1
    assert plan["download"][0]["score"] == 3
    monkeypatch.setenv("POLARIS_MAX_PLANNING_CELLS", "1")
    limited = propose(settings, now=now)
    assert limited["queries"] == limited["ignored"] == 4


def test_monitor_counts_local_demand_without_proposing_remote_data(service, monkeypatch):
    from polaris.services import query_monitor

    client, settings, _ = service
    q = remote_query(time_end="2020-01-02")
    acquire(remote_query(), plan_download(remote_query(), settings), settings)
    monkeypatch.setattr(job_service, "max_active_jobs", 0)
    body = dict(query=q, outputs=["netcdf"])
    for _ in range(2):
        assert client.post("/api/v1/jobs", json=dict(body, local_only=True)).status_code == 429
    now = datetime.fromisoformat(_read_jsonl(settings.query_log)[0]["submitted_at"])
    planner = Mock(wraps=query_monitor._bounded_plan)
    monkeypatch.setattr(query_monitor, "_bounded_plan", planner)
    plan = propose(settings, now=now)
    assert planner.call_count == 1 and plan["queries"] == 2
    assert not plan["download"]
    assert any(item["score"] == 2 for item in plan["retain"])

    assert client.post("/api/v1/jobs", json=body).status_code == 429
    plan = propose(settings, now=now)
    assert planner.call_count == 2 and plan["queries"] == 3
    assert plan["download"][0]["score"] == 1


def test_failed_acquisition_reuses_verified_shard_and_replans(service):
    client, settings, cds = service
    q = remote_query(time_start="2020-01-31", time_end="2020-02-01")
    cds.fail_at = 2
    failed = decide(client, submit(client, q), "download")
    assert failed["status"] == "failed"
    assert len(_read_jsonl(settings.downloaded_data_)) == 1
    retry = submit(client, q)
    assert retry["proposal"]["requests"][0]["queued"]
    done = decide(client, retry, "download")
    assert done["status"] == "completed", done
    assert len(cds.calls) == 3
    assert not _read_jsonl(settings.downloaded_data_)
    assert done["result"]["groups"][0]["data"]["values"] == [1, 1]


def test_missing_region_decline_retains_available_values(service):
    client, settings, cds = service
    q = remote_query()
    acquire(q, plan_download(q, settings), settings)
    pending = submit(client, remote_query(time_end="2020-01-02"))
    assert pending["proposal"]["missing"] == 4
    assert pending["proposal"]["records"][0]["remote"]["start"] == "2020-01-02"
    partial = decide(client, pending, "decline")
    assert partial["result"]["groups"][0]["data"]["values"] == [1, None]
    assert partial["result"]["warnings"]
    assert len(cds.calls) == 1


def log(settings, q, when):
    settings.query_log.parent.mkdir(exist_ok=True, parents=True)
    append_query_log(settings.query_log, job_id=str(when), owner="test", query=q,
                     outputs=("netcdf",), submitted_at=when, client="api")


def test_monitor_weights_all_history_and_retires_only_approved_levels(tmp_path):
    settings = settings_for_access(tmp_path)
    policy = levels((1, "hour"), (1, "day"))
    for dataset in ["a", "b"]:
        batch(settings, tmp_path / dataset, DATES, 2, policy, dataset=dataset)
    before = products(settings)
    original = read_support(settings)
    now = datetime.now(timezone.utc)
    log(settings, query(time_unit="Day"), now-timedelta(days=90))
    log(settings, query(), now)
    total = (storage_bytes(settings) - 1) * 4 // 3
    settings = replace(settings, access=dict(settings.access, total_storage_bytes=total))
    plan = propose(settings, now=now)
    assert plan["queries"] == 2
    assert sorted(i["score"] for i in plan["retain"] if i["score"]) == [0.125, 1.]
    assert len(plan["remove"]) == 1
    projected = plan["storage_bytes"] - plan["remove"][0]["bytes"]
    assert plan["limits"]["current_data_bytes"] == projected
    assert plan["limits"]["download_limit_bytes"] == (total - projected) // 10
    assert not plan["remove"][0]["protected"]
    assert products(settings) == before
    with pytest.raises(ValueError, match="approval"):
        apply_plan(plan, None, settings)
    with pytest.raises(ValueError, match="changed"):
        apply_plan(dict(plan, remove=[]), plan["id"], settings)
    assert products(settings) == before
    apply_plan(json.loads(json.dumps(plan)), plan["id"], settings)
    after = products(settings)
    assert before.keys() - after.keys() == set(plan["remove"][0]["partitions"])
    support = read_support(settings)
    assert [r["revision"] for r in support] == [r["revision"] for r in original]
    assert all(not row["stale"] for row in after.values())
    assert any(r.get("combined") for r in support)
    row = next(r for r in read_datasets(settings)
               if r["dataset_variant_id"] == plan["remove"][0]["variant"])
    assert plan["remove"][0]["level"] not in row["variables"]["temp"]["levels"]


def test_monitor_budget_and_download_approval(service):
    _, settings, cds = service
    now = datetime.now(timezone.utc)
    q = remote_query()
    log(settings, q, now)
    assert propose(settings)["executable"]
    settings.access.update(total_storage_bytes=100_000_000, download_limit_percent=0)
    limited = propose(settings)
    assert limited["deferred"] and not limited["download"]
    assert not plan_download(q, settings)["unavailable_reason"]
    settings.access["download_limit_percent"] = 0.1
    plan = propose(settings)
    assert plan["executable"] and plan["download"]
    assert not cds.calls
    log(settings, q, now-timedelta(days=15))
    with pytest.raises(ValueError, match="changed"):
        apply_plan(plan, plan["id"], settings)
    assert not cds.calls
    plan = propose(settings)
    outcome = apply_plan(plan, plan["id"], settings)
    assert outcome["transferred_bytes"] > 0
    assert len(cds.calls) == 1
    assert not propose(settings)["download"]
    assert execute_query(q, settings).groups[0].data["2m_temperature"].item() == 1


def test_pending_decision_is_owned_and_can_be_cancelled(service):
    from polaris.services.job_service import JobAccessDenied

    client, settings, cds = service
    job = submit(client, remote_query())
    with pytest.raises(JobAccessDenied):
        job_service.decide(job["job_id"], "another-user", job["proposal"]["id"], "download", settings)
    client.delete(job["status_url"])
    assert wait(client, job["job_id"])["status"] == "cancelled"
    response = client.post(job["status_url"] + "/decision", json=dict(
        proposal_id=job["proposal"]["id"], decision="download",
    ))
    assert response.status_code == 409
    assert not cds.calls


def test_command_line_wait_requires_explicit_decision():
    from api.command_line.client import PolarIsClient

    client = PolarIsClient("http://localhost")
    pending = dict(status="awaiting_approval", proposal=dict(id="p"))
    client.get_job = Mock(side_effect=[pending, pending, dict(status="completed")])
    client.decide = Mock()
    assert client.wait_for_job("j") == pending
    client.decide.assert_not_called()
    assert client.wait_for_job("j", on_approval=lambda p: "decline")["status"] == "completed"
    client.decide.assert_called_once_with("j", "p", "decline")


def test_combined_requires_explicit_contributors_and_native_cadence(service):
    _, settings, cds = service
    q = remote_query(repository="polaris", dataset="combined")
    blocked = plan_download(q, settings)
    assert not blocked["records"] and "authorized" in blocked["unavailable_reason"]
    settings.access["combined_sources"] = [
        dict(repository="copernicusclimatedatastore", dataset="era5_single_level")
    ]
    plan = plan_download(q, settings)
    assert not plan["records"] and "two" in plan["unavailable_reason"]
    assert not plan_download(dict(q, time_unit="Hour"), settings)["records"]
    assert not cds.calls


def test_storage_budget_blocks_transfer_and_staged_publication(service):
    from storage.catalog_store import open_catalog
    from storage.ingest_data.publication import staged_store

    _, settings, cds = service
    settings.access.update(total_storage_bytes=100_000_000, storage_limit_percent=0)
    q = remote_query()
    log(settings, q, datetime.now(timezone.utc))
    assert propose(settings)["deferred"]
    with pytest.raises(ValueError, match="Storage limit"):
        acquire(q, plan_download(q, settings), settings)
    assert not cds.calls
    with pytest.raises(ValueError, match="before publication"):
        with staged_store(settings) as staged:
            with open_catalog(staged, write=True):
                pass
    assert not settings.catalog_db.exists()


def test_review_reports_expanded_provider_scope_and_uses_variable_policy(service):
    _, settings, cds = service
    q = remote_query(variable="total_precipitation", time_unit="Hour", time_end="2020-01-01T01")
    plan = plan_download(q, settings)
    assert plan["records"][0]["aggregation"] == "accumulated"
    assert "24 samples/day" in plan["review"][-1]
    assert "lat 20 to 20.25" in plan["review"][-1]
    assert plan["records"][0]["levels"] == levels((1, "source"))
    q = remote_query(dataset="carra_height", variable="temperature",
                     region=dict(west=-43, east=-42, south=67, north=68),
                     additional_parameters={"height": "30m", "region": "west"})
    plan = plan_download(q, settings)
    assert "west_domain at 30 m" in plan["review"][-1]
    assert plan["requests"][0]["parameters"]["domain"] == "west_domain"
    assert not cds.calls


def test_verified_payload_overrun_stops_next_shard_and_retry_reuses_file(service, monkeypatch):
    from storage.ingest_data.get_remote_data.repo_copernicusclimatedatastore import executor

    _, settings, cds = service
    original = executor.run

    def oversized(*args, **kwargs):
        original(*args, **kwargs)
        return 250_000

    monkeypatch.setattr(executor, "run", oversized)
    q = remote_query(time_start="2020-01-31", time_end="2020-02-01")
    settings.access.update(total_storage_bytes=100_000_000, query_download_limit_percent=0.2)
    with pytest.raises(ValueError, match="remains queued"):
        acquire(q, plan_download(q, settings), settings)
    assert len(cds.calls) == 1
    assert _read_jsonl(settings.products_dir.parent / "transfers.jsonl")[0]["bytes"] == 250_000
    assert len(_read_jsonl(settings.downloaded_data_)) == 1
    assert not read_products(settings)
    monkeypatch.setattr(executor, "run", original)
    retry = plan_download(q, settings)
    assert retry["limits"]["download_limit_bytes"] == 200_000
    assert retry["requests"][0]["download_bytes"] == 0
    assert acquire(q, retry, settings)["transferred_bytes"] < 200_000
    assert len(cds.calls) == 2


def test_approval_rejects_changed_request_scope(service):
    _, settings, cds = service
    original = plan_download(remote_query(), settings)
    changed = remote_query(time_end="2020-01-02")
    with pytest.raises(ValueError, match="proposal changed"):
        acquire(changed, original, settings)
    assert not cds.calls


def test_default_limits_use_data_volume_capacity_and_only_managed_bytes(tmp_path, monkeypatch):
    settings = remote_settings(tmp_path)
    usage = Mock(return_value=Mock(total=1_000, free=123))
    monkeypatch.setattr("storage.limits.shutil.disk_usage", usage)
    root = settings.products_dir.parent
    assert not root.exists()
    empty = storage_budget(settings)
    usage.assert_called_once_with(tmp_path.resolve())
    assert not root.exists()
    assert empty.total_storage_bytes == 1_000
    assert empty.storage_limit_bytes == 750
    assert empty.download_limit_bytes == 100
    settings.products_dir.mkdir(parents=True)
    (settings.products_dir / "example.nc").write_bytes(b"x" * 200)
    (root / "transfers.jsonl").write_text('{"bytes": 1200}\n')
    budget = storage_budget(settings)
    assert usage.call_args.args == (root.resolve(),)
    assert budget.current_data_bytes == 200
    assert budget.storage_limit_bytes == 750
    assert budget.download_limit_bytes == 80
    assert budget.blocking_reason(80, 550) is None
    assert "Storage limit" in budget.blocking_reason(80, 551)
    assert "Download limit" in budget.blocking_reason(81, 550)


def test_configurable_capacity_and_fractional_limits(tmp_path, monkeypatch):
    settings = remote_settings(tmp_path)
    settings.access.update(total_storage_bytes=1_001, storage_limit_percent=50,
                           download_limit_percent=12.5)
    monkeypatch.setattr("storage.limits.shutil.disk_usage", Mock(side_effect=AssertionError))
    budget = storage_budget(settings, used=200)
    assert budget.storage_limit_bytes == 500
    assert budget.download_limit_bytes == 100
    assert storage_budget(settings, used=2_000).download_limit_bytes == 0
    settings.access.update(storage_bytes=400, download_bytes=25)
    assert storage_budget(settings).storage_limit_bytes == 400
    assert storage_budget(settings).download_limit_bytes == 25


@pytest.mark.parametrize("key,value", [
    ("total_storage_bytes", 0), ("total_storage_bytes", True),
    ("storage_limit_percent", 101), ("storage_limit_percent", float("nan")),
    ("query_download_limit_percent", -1), ("query_download_limit_percent", "10"),
    ("query_download_limit_percent", False), ("download_bytes", -1),
])
def test_invalid_limits_rejected_before_acquisition(service, key, value):
    _, settings, cds = service
    settings.access[key] = value
    with pytest.raises(ValueError, match=key):
        plan_download(remote_query(), settings)
    assert not cds.calls


def test_budget_rechecked_after_approval_and_before_download(service):
    client, settings, cds = service
    settings.access.update(total_storage_bytes=100_000_000, query_download_limit_percent=0.1)
    q = remote_query()
    pending = submit(client, q)
    assert pending["proposal"]["limits"]["download_limit_bytes"] == 100_000
    assert pending["proposal"]["unavailable_reason"] is None
    cache = settings.combined_dataset["cache_dir"]
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / "weights").open("wb") as stream:
        stream.truncate(35_000_000)
    failed = decide(client, pending, "download")
    assert failed["status"] == "failed"
    assert "Download limit" in failed["error"]["message"]
    reviewed = submit(client, q)
    assert reviewed["proposal"]["limits"]["download_limit_bytes"] == 65_000
    assert "Download limit" in reviewed["proposal"]["unavailable_reason"]
    response = client.post(reviewed["status_url"] + "/decision", json=dict(
        proposal_id=reviewed["proposal"]["id"], decision="download",
    ))
    assert response.status_code == 409
    assert decide(client, reviewed, "decline")["status"] == "completed"
    assert not cds.calls


def test_download_limit_tracks_each_batch_independently_of_history(service):
    _, settings, cds = service
    settings.access["total_storage_bytes"] = 100_000_000
    first = remote_query()
    acquire(first, plan_download(first, settings), settings)
    used = storage_bytes(settings)
    assert used > 0
    second = remote_query(time_start="2020-01-02", time_end="2020-01-02")
    review = plan_download(second, settings)
    assert review["limits"]["download_limit_bytes"] == (100_000_000 - used) // 5
    log(settings, second, datetime.now(timezone.utc))
    plan = propose(settings)
    assert plan["limits"]["download_limit_bytes"] == (100_000_000 - used) // 10
    assert plan["projected_transfer_bytes"] == review["download_bytes"]
    outcome = apply_plan(plan, plan["id"], settings)
    assert len(cds.calls) == 2
    ledger = _read_jsonl(settings.products_dir.parent / "transfers.jsonl")
    assert outcome["transferred_bytes"] == ledger[1]["bytes"]


def test_monitor_downloads_share_one_allowance_in_priority_order(service):
    _, settings, cds = service
    settings.access.update(total_storage_bytes=100_000_000, download_limit_percent=0.1)
    now = datetime.now(timezone.utc)
    first = remote_query()
    second = remote_query(time_start="2020-01-02", time_end="2020-01-02")
    log(settings, first, now - timedelta(days=30))
    log(settings, second, now)
    plan = propose(settings, now=now)
    assert plan["limits"]["download_limit_bytes"] == 100_000
    assert len(plan["download"]) == len(plan["deferred"]) == 1
    assert plan["download"][0]["start"].startswith("2020-01-02")
    assert plan["deferred"][0]["start"].startswith("2020-01-01")
    assert plan["projected_transfer_bytes"] <= 100_000
    assert not cds.calls


def test_actual_size_can_block_the_next_file_before_it_starts(service, monkeypatch):
    from storage.ingest_data.get_remote_data.repo_copernicusclimatedatastore import executor

    _, settings, cds = service
    settings.access.update(total_storage_bytes=100_000_000, query_download_limit_percent=0.2)
    original = executor.run

    def larger_first_file(*args, **kwargs):
        original(*args, **kwargs)
        return 150_000

    monkeypatch.setattr(executor, "run", larger_first_file)
    q = remote_query(time_start="2020-01-31", time_end="2020-02-01")
    proposal = plan_download(q, settings)
    assert proposal["download_bytes"] < 200_000
    with pytest.raises(ValueError, match="next provider file"):
        acquire(q, proposal, settings)
    assert len(cds.calls) == 1
    assert len(_read_jsonl(settings.downloaded_data_)) == 1


def seed_regional_era(settings, root, *, west=10., hours=DATES, unit="day"):
    """Build a local Stage 1 ERA5 registration without a global template."""
    import numpy as np
    import xarray as xr
    from test_ingestion_windows import ingest
    from test_remote_ingestion import remote

    path = root / "local.nc"
    xr.Dataset(
        {"t2m": (("time", "latitude", "longitude"), np.ones((len(hours), 2, 2)), {"units": "K"})},
        coords=dict(time=hours, latitude=[20., 20.25], longitude=[west, west+.25]),
    ).to_netcdf(path)
    record = remote(levels=levels((1, unit)), file_paths=[str(path)])
    del record["remote"]
    ingest(settings, root, record)


def test_acquire_against_regional_stage_one_grid(service, tmp_path):
    client, settings, cds = service
    seed_regional_era(settings, tmp_path)
    grid = read_support(settings)[0]["grid_id"]
    job = submit(client, remote_query(time_unit="Hour"))
    assert job["proposal"]["requests"][0]["grid_id"] == grid
    done = decide(client, job, "download")
    assert done["status"] == "completed", done
    assert done["result"]["groups"][0]["data"]["values"] == [1] * 24
    assert {r["grid_id"] for r in read_products(settings)} == {grid}
    assert len(cds.calls) == 1
    other = remote_query(region=dict(west=11, east=12, south=20, north=20.25))
    review = plan_download(other, settings)
    assert review["requests"][0]["grid_id"] == grid
    assert review["requests"][0]["observations"] == 10 * 24


def test_incompatible_provider_grid_blocked_before_transfer(service, tmp_path):
    _, settings, cds = service
    with pytest.raises(ValueError, match="canonical grid"):
        seed_regional_era(settings, tmp_path, west=10.1)
    assert not cds.calls


def test_cold_acquisition_selects_requested_centers_and_full_native_footprint(service):
    _, settings, cds = service
    q = remote_query(region=dict(west=10.12, east=10.13, south=20.12, north=20.13))
    assert plan_download(q, settings) is None
    q.update(coarseness_factor=2)
    review = plan_download(q, settings)
    assert review["requests"][0]["parameters"]["area"] == [20.25, 10, 20, 10.25]
    assert review["requests"][0]["observations"] == 96
    acquire(q, review, settings)
    assert len(cds.calls) == 1
    assert plan_download(q, settings) is None
    out = execute_query(q, settings).groups[0]
    assert out.data.spatial_coverage_percent.item() == 100


def test_disconnected_gaps_exclude_stored_coarse_interior_and_replan(service):
    from polaris.services.query_service import estimate_query

    _, settings, cds = service
    seed = remote_query()
    acquire(seed, plan_download(seed, settings), settings)
    q = remote_query(time_unit="Hour", function="heatmap",
                     region=dict(west=9.5, east=10.75, south=20, north=20.25))
    review = plan_download(q, settings)
    assert [r["parameters"]["area"] for r in review["requests"]] == [
        [20.25, 9.5, 20, 9.75], [20.25, 10.5, 20, 10.75],
    ]
    estimate = estimate_query(q, settings)
    assert estimate.stored_values == 4
    assert estimate.provider_values == 8 * 24
    assert estimate.download_bytes == 2 * (4 * 24 * 8 + 65536)
    acquire(q, review, settings)
    assert len(cds.calls) == 3
    assert plan_download(q, settings) is None
    assert execute_query(q, settings).groups[0].data["2m_temperature"].shape == (2, 6)


def test_estimate_calendar_expansion_and_download_only_missing_days(service, monkeypatch):
    from polaris.services.query_service import estimate_query, validate_job_request

    _, settings, cds = service
    q = remote_query(time_unit="Year", time_end="2020-01-01")
    cold = estimate_query(q, settings)
    assert cold.result_values == 1
    assert cold.provider_values == 366 * 24 * 4
    assert cold.download_bytes == cold.provider_values * 8 + 12 * 65536
    monkeypatch.setenv("POLARIS_MAX_INPUT_VALUES", str(cold.input_values - 1))
    assert validate_job_request(q, ["netcdf"], settings) == ("netcdf",)
    assert not cds.calls
    seed = remote_query(time_start="2020-01-02", time_end="2020-01-02")
    acquire(seed, plan_download(seed, settings), settings)
    after = estimate_query(q, settings)
    assert after.stored_values == 4
    assert after.provider_values == 365 * 24 * 4
    days = [day for r in plan_download(q, settings)["requests"]
            if r["parameters"]["month"] == ["01"] for day in r["parameters"]["day"]]
    assert len(days) == 30 and "02" not in days
    assert validate_job_request(q, ["netcdf"], settings) == ("netcdf",)


def test_monitor_charges_shared_transfer_once_and_unions_retention_levels(service):
    _, settings, cds = service
    settings.access.update(total_storage_bytes=100_000_000, download_limit_percent=0.1)
    now = datetime.now(timezone.utc)
    for unit in ("Day", "Hour"):
        log(settings, remote_query(time_unit=unit), now)
    plan = propose(settings, now=now)
    assert len(plan["download"]) == 2 and not plan["deferred"]
    assert len(plan["requests"]) == len(plan["records"]) == 1
    assert plan["projected_transfer_bytes"] == 96 * 8 + 65536
    assert plan["records"][0]["levels"] == levels((1, "day"), (1, "source"))
    assert plan["projected_bytes"] - plan["storage_bytes"] == plan["requests"][0]["storage_bytes"]
    assert plan["requests"][0]["storage_bytes"] > plan_download(remote_query(), settings)["storage_bytes"]
    apply_plan(plan, plan["id"], settings)
    assert len(cds.calls) == 1
    assert {r["temporal_resolution"] for r in read_products(settings)} == {"Day", "Source"}
    assert not propose(settings)["download"]


def test_seam_and_single_row_acquisition_contains_no_extra_cells(service):
    client, settings, cds = service
    q = remote_query(region=dict(west=-.25, east=.25, south=20, north=20.01))
    plan = plan_download(q, settings)
    areas = [r["parameters"]["area"] for r in plan["requests"]]
    assert areas == [[20, 0, 20, .25], [20, 359.75, 20, 359.75]]
    assert sum(r["observations"] for r in plan["requests"]) == 3 * 24
    assert client.get("/api/availability").json()["rows"] == []
    acquire(q, plan, settings)
    row, = client.get("/api/availability").json()["rows"]
    assert row["region"] == dict(west=-.25, east=.25, south=20, north=20)
    assert len(cds.calls) == 2
    assert plan_download(q, settings) is None
    assert execute_query(q, settings).groups[0].data["2m_temperature"].item() == 1


def test_work_limit_rechecked_under_lock_before_transfer(service, monkeypatch):
    client, _, cds = service
    job = submit(client, remote_query(time_unit="Hour", time_end="2020-01-01T01"))
    assert job["status"] == "awaiting_approval"
    monkeypatch.setenv("POLARIS_MAX_RESULT_VALUES", "1")
    failed = decide(client, job, "download")
    assert failed["status"] == "failed"
    assert "result values" in failed["error"]["message"]
    assert not cds.calls


def test_monitor_accounts_for_second_level_even_with_no_extra_transfer(service):
    _, settings, cds = service
    now = datetime.now(timezone.utc)
    log(settings, remote_query(), now)
    log(settings, remote_query(time_unit="Hour"), now-timedelta(days=5))
    settings.access["storage_bytes"] = storage_bytes(settings) + plan_download(remote_query(), settings)["storage_bytes"]
    plan = propose(settings, now=now)
    assert len(plan["download"]) == len(plan["deferred"]) == 1
    assert plan["records"][0]["levels"] == levels((1, "day"))
    assert plan["projected_bytes"] == settings.access["storage_bytes"]
    assert not cds.calls


def test_outside_regional_domain_returns_empty_without_approval(service):
    client, settings, cds = service
    for region in ("east", "west"):
        q = remote_query(dataset="carra_height", variable="temperature",
                         additional_parameters={"height": "15m", "region": region})
        assert plan_download(q, settings) is None
        job = submit(client, q)
        assert job["status"] == "completed" and not job["result"]["groups"]
    assert not cds.calls


def test_expensive_download_preserves_local_and_estimated_answers(service, tmp_path, monkeypatch):
    client, settings, cds = service
    seed_regional_era(settings, tmp_path)
    settings.access["query_download_limit_percent"] = 0
    monkeypatch.setenv("POLARIS_MAX_INPUT_VALUES", "8")
    q = remote_query(time_unit="Hour", time_end="2020-01-01T01")
    job = submit(client, q)
    assert job["status"] == "awaiting_approval"
    assert "Download limit" in job["proposal"]["unavailable_reason"]
    estimated = decide(client, job, "estimate")
    assert estimated["result"]["groups"][0]["coverage"]["estimated"] == [1, 1]
    q = remote_query(time_end="2020-01-02")
    partial = decide(client, submit(client, q), "decline")
    assert partial["result"]["groups"][0]["data"]["values"] == [1, None]
    assert not cds.calls


def test_combined_fetches_only_missing_overlap_then_reuses_it(service, tmp_path):
    import numpy as np
    import xarray as xr
    from test_ingestion_windows import ingest
    from test_remote_ingestion import remote

    _, settings, cds = service
    # Register a second dataset with the same canonical geometry.
    repo = "copernicusclimatedatastore"
    other = "local"
    settings = replace(settings, name_docs=dict(settings.name_docs, local=settings.name_docs[repo]))
    path = tmp_path / "peer.nc"
    xr.Dataset({"t2m": (("time", "latitude", "longitude"), np.full((24, 2, 2), 5.), {"units": "K"})},
               coords=dict(time=DATES, latitude=[20., 20.25], longitude=[10., 10.25])).to_netcdf(path)
    record = remote(repository=other, levels=levels((1, "year")), file_paths=[str(path)])
    del record["remote"]
    ingest(settings, tmp_path, record)
    settings.access["combined_sources"] = [dict(repository=repo, dataset="era5_single_level")]
    q = remote_query(repository="polaris", dataset="combined", time_end="2020-01-02",
                     region=dict(west=9, east=11, south=20, north=20.25))
    review = plan_download(q, settings)
    assert len(review["requests"]) == 1, review
    assert review["requests"][0]["parameters"]["area"] == [20.25, 10, 20, 10.25]
    assert review["requests"][0]["parameters"]["day"] == ["01"]
    acquire(q, review, settings)
    assert len(cds.calls) == 1
    assert not plan_download(q, settings)["requests"]
    result = execute_query(q, settings).groups[0]
    assert result.data["2m_temperature"][0].item() == pytest.approx(3)
    assert len(result.hit_set) == 4 and len(cds.calls) == 1


def test_impossible_combination_returns_empty_without_download_prompt(service):
    client, settings, cds = service
    settings.access["combined_sources"] = [dict(repository="copernicusclimatedatastore",
                                                 dataset="era5_single_level")]
    job = submit(client, remote_query(repository="polaris", dataset="combined"))
    assert job["status"] == "completed" and not job["result"]["groups"]
    assert any("two distinct" in w for w in job["result"]["warnings"])
    assert not cds.calls


def test_provider_reuses_full_grid_registered_by_another_variable(service, tmp_path):
    import xarray as xr

    _, settings, cds = service
    seed_regional_era(settings, tmp_path)
    grid = read_support(settings)[0]["grid_id"]
    with xr.open_dataset(settings.grids_dir / f"{grid}.nc") as data:
        assert (data.sizes["y"], data.sizes["x"]) == (721, 1440)
    proposal = plan_download(remote_query(variable="surface_pressure"), settings)
    assert proposal["requests"][0]["grid_id"] == grid
    assert not cds.calls


def test_approval_adds_year_only_for_month_outside_rolling_policy(service, monkeypatch):
    import pandas as pd
    from storage.catalog_store import Catalog
    from storage.hierarchy import default_levels

    _, settings, cds = service
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2027-02", freq="M"))
    monkeypatch.setattr(Catalog, "policy", lambda *args: dict(levels=default_levels()))

    def approved_years(day):
        q = remote_query(time_unit="Hour", time_start=day, time_end=day)
        record, = plan_download(q, settings)["records"]
        return next(v["years"] for v in record["levels"] if "years" in v)

    assert approved_years("2026-02-01") == ["rolling-year"]
    assert approved_years("2026-01-31") == ["rolling-year", 2026]
    assert not cds.calls
