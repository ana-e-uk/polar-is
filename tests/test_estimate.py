"""Small coordinate-only fixtures keep the ingestion estimator testable without archives."""

import json

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from storage.hierarchy import default_levels
from storage.catalog_store import empty_catalog_bytes
from storage.ingest_data.estimate import estimate_file, estimate_ingestion, main
from storage.ingest_data.windows import Window


@pytest.fixture
def grid():
    # Cross a bucket cut and leave short tails in both axes.
    return xr.Dataset(coords={"latitude": ("y", np.arange(5.)),
                              "longitude": ("x", np.arange(56., 65.))})


def test_hierarchy_and_reusable_grid(grid, monkeypatch):
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2024-12", freq="M"))
    dates = pd.date_range("2024-01-01", "2024-12-31T23", freq="h")
    fresh = estimate_ingestion(500_000, grid, dates, "1H")
    levels = {(r["space"], r["time"]): r for r in fresh["levels"]}
    assert fresh["tiles"] == 2
    assert levels["source", "source"]["files"] == 24
    assert set(levels) == {("source", "source"), ("coarsen-4", "source"), ("coarsen-2", "day"),
                           ("source", "month"), ("coarsen-4", "month"),
                           ("coarsen-2", "year"), ("coarsen-4", "year")}
    assert levels["coarsen-2", "day"]["labels"] == 366
    assert levels["coarsen-4", "month"]["labels"] == 12
    assert levels["coarsen-4", "year"]["files"] == 2
    assert fresh["estimated_added_bytes"] == sum(fresh["estimated_bytes"].values())
    assert fresh["total_with_input_bytes"] == 500_000 + fresh["estimated_added_bytes"]
    reused = estimate_ingestion(500_000, grid, dates, "1H", reuse_grid=True)
    assert fresh["estimated_added_bytes"] - reused["estimated_added_bytes"] == (
        fresh["estimated_bytes"]["grid_and_buckets"])
    existing = estimate_ingestion(500_000, grid, dates, "1H", reuse_catalog=True)
    assert fresh["estimated_added_bytes"] - existing["estimated_added_bytes"] == empty_catalog_bytes()
    daily = dict(aggregation="accumulated", levels=[dict(space="source", time="day")])
    smaller = estimate_ingestion(500_000, grid, dates, "1H", daily)
    assert 0 < smaller["estimated_added_bytes"] < fresh["estimated_added_bytes"]
    assert 0 < smaller["estimated_seconds"] < fresh["estimated_seconds"]
    assert estimate_ingestion(500_000_000, grid, dates, "1H")["estimated_seconds"] > fresh["estimated_seconds"]


def test_native_retention_rolls_over_without_reloading_policy(grid, monkeypatch):
    def native(estimate):
        return next(r for r in estimate["levels"] if r["time"] == r["space"] == "source")

    dates = pd.date_range("2025-12-31", periods=72, freq="h")
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2025-12", freq="M"))
    result = estimate_ingestion(500_000, grid, dates, "1H")
    assert native(result)["years"] == ["rolling-year"]
    assert native(result)["effective_years"] == [2025]
    assert native(result)["labels"] == 24
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2026-12", freq="M"))
    next_year = estimate_ingestion(500_000, grid, dates, "1H")
    assert native(next_year)["effective_years"] == [2025, 2026]
    assert native(next_year)["labels"] == 72
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2027-12", freq="M"))
    history = estimate_ingestion(500_000, grid, dates, "1H")
    assert all(native(history)[key] == 0 for key in ("labels", "files", "estimated_bytes"))
    assert history["estimated_seconds"] < result["estimated_seconds"]
    assert history["estimated_added_bytes"] < result["estimated_added_bytes"]
    assert [r for r in history["levels"] if "years" not in r] == [
        r for r in result["levels"] if "years" not in r]
    assert next(r["labels"] for r in history["levels"] if r["time"] == "source"
                and r["space"] == "coarsen-4") == 72
    explicit = dict(aggregation="average", levels=[dict(space="source", time="source")])
    assert native(estimate_ingestion(500_000, grid, dates, "1H", explicit))["labels"] == 72
    explicit["levels"][0]["years"] = [2025, "current"]
    assert native(estimate_ingestion(500_000, grid, dates, "1H", explicit))["labels"] == 24


def test_rolling_month_boundary_and_calendar_exceptions(grid, monkeypatch):
    dates = pd.date_range("2025-12-31", "2026-02-01T23", freq="h")

    def native(month, years=None):
        monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period(month, freq="M"))
        policy = None if years is None else dict(
            aggregation="average", levels=[dict(space="source", time="source", years=years)])
        result = estimate_ingestion(50_000, grid, dates, "1H", policy)
        return next(r for r in result["levels"] if r["time"] == r["space"] == "source")

    january = native("2027-01")
    assert january["rolling_start_month"] == "2026-01"
    assert january["rolling_end_month"] == "2027-01"
    assert january["labels"] == 32 * 24
    assert native("2027-02")["labels"] == 24
    assert native("2027-01", ["current"])["labels"] == 0
    assert native("2027-01", ["rolling-year", 2025])["labels"] == len(dates)


def test_missing_observation_counts_pending_and_calendar_gaps(grid, monkeypatch):
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2027-01", freq="M"))
    index = pd.date_range("2025-01-01", periods=365*8, freq="3h")
    dates = index.drop(pd.Timestamp("2025-10-20"))
    result = estimate_ingestion(500_000, grid, dates, "3H")
    assert result["pending_observations"] == 7
    assert {(r["time"], r["space"]): r["labels"] for r in result["levels"]} == {
        ("source", "source"): 0, ("source", "coarsen-4"): 2919, ("day", "coarsen-2"): 364,
        ("month", "source"): 11, ("month", "coarsen-4"): 11,
        ("year", "coarsen-2"): 0, ("year", "coarsen-4"): 0,
    }
    assert next(r["estimated_bytes"] for r in result["levels"] if r["time"] == "year") == 0
    assert estimate_ingestion(500_000, grid, dates, "3H", crop=Window(0, 0, 3, 4))["tiles"] == 1


def test_manual_cli_and_metadata_only_file(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2026-12", freq="M"))
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"records": [dict(aggregation="average", temporal_resolution="1H")]}))
    path = tmp_path / "sample.nc"
    data = xr.Dataset({"v": (("valid_time", "latitude", "longitude"), np.zeros((24, 2, 2)))},
                      coords={"valid_time": pd.date_range("2025-01-01", periods=24, freq="h"),
                              "latitude": [52.25, 52.0], "longitude": [10.0, 10.25]})
    data.to_netcdf(path)
    snapshot = path.read_bytes()
    from xarray.backends.h5netcdf_ import H5NetCDFArrayWrapper
    original = H5NetCDFArrayWrapper.__getitem__

    def no_field(self, key):
        assert self.variable_name != "v", "estimator read the actual data"
        return original(self, key)

    monkeypatch.setattr(H5NetCDFArrayWrapper, "__getitem__", no_field)
    main(["--grid", "era5", "--file", str(path), "--policy", str(policy)])
    cropped = json.loads(capsys.readouterr().out)
    assert cropped["tiles"] == 1 and cropped["observations"] == 24
    assert path.read_bytes() == snapshot
    assert set(tmp_path.iterdir()) == {path, policy}
    main(["--bytes", str(path.stat().st_size), "--grid", "era5", "--start", "2025-01-01",
          "--samples", "24", "--reuse-grid"])
    full = json.loads(capsys.readouterr().out)
    for result in (cropped, full):
        native = next(r for r in result["levels"] if "years" in r)
        assert native["effective_years"] == [] and native["labels"] == 0
    assert full["grid_shape"] == cropped["grid_shape"] == [721, 1440]
    assert full["estimated_bytes"]["grid_and_buckets"] == 0
    assert full["estimated_bytes"]["products"] > cropped["estimated_bytes"]["products"]
    with pytest.raises(ValueError, match="Select one"):
        estimate_file(path, "1H", variable="absent")


def test_invalid_inputs(grid):
    index = pd.date_range("2025-01-01", periods=2, freq="h")
    with pytest.raises(ValueError, match="positive"):
        estimate_ingestion(-1, grid, index, "1H")
    with pytest.raises(ValueError, match="alignment"):
        estimate_ingestion(100, grid, index, "3H")
    with pytest.raises(ValueError, match="cadence differs"):
        estimate_ingestion(100, grid, pd.date_range("2025-01-01", periods=8, freq="3h"), "1H")
    with pytest.raises(ValueError, match="cadence disagree"):
        estimate_ingestion(100, grid, index, "1H", dict(aggregation="average", temporal_resolution="3H"))
    with pytest.raises(ValueError, match="finer"):
        estimate_ingestion(100, grid, index[:1], "3H",
                           dict(aggregation="average", levels=[dict(space="source", time="hour")]))
    with pytest.raises(ValueError, match="inside"):
        estimate_ingestion(100, grid, index, "1H", crop=Window(-1, 0, 2, 2))
    with pytest.raises(SystemExit):
        main(["--bytes", "100", "--grid", "era5"])


def test_replay_overlap_and_failed_preview_leave_live_store_intact(tmp_path, monkeypatch, capsys):
    from test_ingestion_v1 import batch, settings_for
    from storage.ingest_data import estimate

    s = settings_for(tmp_path)
    monkeypatch.setattr(estimate, "get_settings", lambda: s)
    root = s.products_dir.parent
    dates = pd.date_range("2025-01-01", periods=72, freq="h")
    first = tmp_path / "first"
    initial = batch(s, first, dates[:48], 1, default_levels())
    assert initial["managed_bytes_before"] == 0
    assert initial["storage_delta_bytes"] == initial["managed_bytes_after"] > 0
    policy = json.loads((first / "manage.json").read_text())
    policy.pop("levels")  # The omitted list must resolve to the same default.
    (first / "manage.json").write_text(json.dumps(policy))

    def snapshot():
        return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    original = snapshot()
    capsys.readouterr()
    main(["--preview", "--file", str(first / "raw.nc"), "--policy", str(first / "manage.json")])
    replay = json.loads(capsys.readouterr().out)
    assert replay["storage_delta_bytes"] == replay["partitions_written"] == 0
    assert snapshot() == original

    extra = tmp_path / "overlap.nc"
    data = xr.load_dataset(first / "raw.nc").assign_coords(time=dates[24:])
    data["v"][:] = 2
    data.to_netcdf(extra)
    raw = extra.read_bytes()
    preview = estimate.preview_ingestion(extra, policy, settings=s)
    assert preview["partitions_written"] > 0
    assert snapshot() == original and extra.read_bytes() == raw
    with monkeypatch.context() as patch:
        def interrupt(records, staged):
            from storage.ingest_data.incremental import ingest_batch
            ingest_batch(records, staged)
            raise RuntimeError("discard changes")
        patch.setattr(estimate, "ingest_batch", interrupt)
        with pytest.raises(RuntimeError, match="discard changes"):
            estimate.preview_ingestion(extra, policy, settings=s)
    assert snapshot() == original and not list(root.glob(".ingest-*"))
    actual = batch(s, tmp_path / "publish", dates[24:], 2, default_levels())
    assert actual["storage_delta_bytes"] == preview["storage_delta_bytes"]
    assert actual["managed_bytes_before"] == initial["managed_bytes_after"]
    assert actual["managed_bytes_after"] == preview["managed_bytes_after"]


def test_utc_offset_changes_calendar_date_before_estimating(grid, monkeypatch):
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2026-12", freq="M"))
    def run(start):
        dates = pd.date_range(start, periods=24, freq="h")
        return estimate_ingestion(10_000, grid, dates, "1H")
    reference = run("2026-01-01")
    assert reference == run("2026-01-01T00:00Z") == run("2025-12-31T20:00-04:00")
    assert reference["pending_observations"] == 0
    assert next(v for v in reference["levels"] if "years" in v)["labels"] == 24


@pytest.mark.parametrize("number_coord", [True, False])
def test_known_grid_and_singleton_axes_match_normalized_file(tmp_path, number_coord):
    path = tmp_path / "single.nc"
    data = xr.Dataset({"t2m": (("number", "time", "latitude", "longitude"), np.ones((1, 1, 2, 2)))},
                      coords={"number": [0], "expver": ("time", ["0001"]),
                              "time": pd.date_range("2025-01-01", periods=1),
                              "latitude": [52.25, 52.0], "longitude": [10., 10.25]})
    if not number_coord:
        data = data.drop_vars("number")
    data.to_netcdf(path)
    policy = dict(aggregation="average", dataset="era5_single_level", variable="t2m")
    result = estimate_file(path, "1H", policy)
    assert result == estimate_file(path, "1H", grid_name="era5")
    crop = xr.Dataset(coords={"latitude": ("y", [52., 52.25]), "longitude": ("x", [10., 10.25])})
    assert estimate_ingestion(path.stat().st_size, crop, data.time, "1H", policy) == result
    assert result["grid_shape"] == [721, 1440] and result["tiles"] == 1
    assert result["estimated_bytes"]["grid_and_buckets"] > 8_000_000
    with pytest.raises(ValueError, match="conflicts"):
        estimate_file(path, "1H", policy, grid_name="carra-east")
    with pytest.raises(ValueError, match="Select one"):
        estimate_file(path, "1H", dict(policy, variable="tp"))


def test_cf_time_offset_uses_one_utc_day_for_estimation_ingestion_and_queries(tmp_path, monkeypatch):
    from test_access import query, settings_for_access
    from test_ingestion_windows import ingest
    from storage.query_data.executor import execute_query

    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2026-12", freq="M"))
    path = tmp_path / "offset.nc"
    data = xr.Dataset(
        {"p": (("time", "latitude", "longitude"), np.ones((24, 2, 2)), {"units": "mm"})},
        coords={"time": ("time", np.arange(24), {"units": "hours since 2025-12-31 20:00:00 -04:00"}),
                "latitude": [50., 51.], "longitude": [10., 11.]},
    )
    data.to_netcdf(path)
    policy = dict(repository="test", dataset="a", variable="p", temporal_resolution="1H",
                  spatial_resolution=1, aggregation="accumulated", additional_parameters={})
    estimate = estimate_file(path, "1H", policy)
    assert {v["time"]: v["labels"] for v in estimate["levels"] if v["labels"]} == {"source": 24, "day": 1}
    settings = settings_for_access(tmp_path)
    ingest(settings, tmp_path, dict(policy, file_paths=[str(path)]))
    request = query(function="get-data", variable="rain", time_unit="Day", coarseness_factor=2,
                    time_start="2026-01-01", time_end="2026-01-01")
    daily = execute_query(request, settings).groups[0]
    assert not daily.miss_set and daily.data.rain.item() == 96
    raw = execute_query(dict(request, time_unit="Source", coarseness_factor=1), settings).groups[0]
    assert not raw.miss_set and raw.data.rain.shape == (24, 2, 2)
    np.testing.assert_array_equal(raw.data.timestamp, pd.date_range("2026-01-01", periods=24, freq="h"))


@pytest.mark.parametrize("cadence,freq,n,units", [
    ("30MIN", "30min", 48, {"source", "hour", "day"}),
    ("2H", "2h", 12, {"source", "day"}),
    ("1W", "7D", 5, {"source", "month"}),
    ("1MS", "MS", 12, {"source", "year"}),
    ("1YS", "YS", 1, {"source"}),
])
def test_default_rollups_follow_native_cadence(grid, cadence, freq, n, units):
    dates = pd.date_range("2020-01-01", periods=n, freq=freq)
    result = estimate_ingestion(10_000, grid, dates, cadence)
    assert {v["time"] for v in result["levels"] if v["labels"]} == units
    assert not result["pending_observations"]
