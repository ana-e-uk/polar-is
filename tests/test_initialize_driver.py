"""Exercise the driver exclusively against tiny generated, isolated NetCDF fixtures."""

from dataclasses import replace
import csv
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from polaris.config import get_settings
from storage.catalog_store import open_catalog
from storage.initialize import driver
from storage.initialize.__main__ import main
from storage.initialize.preflight import inspect_plan
from storage.initialize.progress import Progress, committed
from storage.initialize.schedule import Span, read_schedule


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root, archive = tmp_path / "managed", tmp_path / "raw"
    archive.mkdir()
    monkeypatch.setenv("POLARIS_DATA_ROOT", str(root))
    settings = get_settings.__wrapped__()
    fields = settings.name_docs["noaancei"]
    fields["second"] = dict(fields["emsst"])
    settings.combined_dataset.update(target_repository="noaancei", target_dataset="emsst")
    spans = []
    for i, name in enumerate(("emsst", "second"), 1):
        path = archive / (name + ".nc")
        xr.Dataset(
            {"SST": (("time", "lat", "lon"), np.full((2, 4, 4), 270.+2*i), {"units": "K"})},
            coords={"lat": 5 + np.arange(4)*.25, "lon": 10 + np.arange(4)*.25,
                    "time": pd.date_range("2018-01-01", periods=2)},
        ).to_netcdf(path)
        record = dict(dataset=name, repository="noaancei", variable="SST", file_paths=[str(path)],
                      temporal_resolution="1D", spatial_resolution=.25, additional_parameters={},
                      aggregation="average", levels=[dict(time="source", space="source")])
        spans.append(Span(1, i, record, path, "sea_surface_temperature", pd.Timestamp("2018-01-01"),
                          pd.Timestamp("2018-01-03"), "1 month"))
    return settings, archive, spans


LIMITS = driver.Limits(1_000_000, 0)


def test_phase_resume_combines_once_and_preserves_originals(fixture, monkeypatch):
    settings, archive, spans = fixture
    before = [s.path.read_bytes() for s in spans]
    combine = driver.combine_published
    calls = []

    def monitor(settings):
        calls.append(len(committed(settings)))
        return combine(settings)

    monkeypatch.setattr(driver, "combine_published", monitor)
    first = driver.run(spans, settings, archive, replace(LIMITS, max_batches=1))
    assert first["paused"] and not calls
    resumed = driver.run(spans, settings, archive, LIMITS)
    assert (resumed["published"], resumed["skipped"]) == (1, 1)
    assert driver.run(spans, settings, archive, LIMITS)["skipped"] == 2
    assert calls == [2]
    assert before == [s.path.read_bytes() for s in spans]
    with open_catalog(settings) as catalog:
        combined, = catalog.support(combined=True)
        with xr.open_dataset(settings.products_dir.parent / combined["relative_path"]) as data:
            np.testing.assert_allclose(data.polaris_sum, 273.)
    progress = Progress(settings.products_dir.parent)
    assert not progress.dirty
    assert progress.last["combination_status"] == "complete"
    with progress.path.open() as stream:
        rows = [r for r in csv.DictReader(stream) if r["status"] == "published"]
    assert len(rows) == 2 and all(int(r["storage_delta_bytes"]) > 0 for r in rows)
    assert all(int(r["peak_scratch_bytes"]) > 0 for r in rows)


def test_split_retry_and_deferred_work(fixture, monkeypatch):
    settings, archive, spans = fixture
    price = driver._price
    def constrained(event, s, source, times, window, limits):
        fits = price(event, s, source, times, window, limits)
        return fits and len(times) == 1 and times[0].day == 1
    monkeypatch.setattr(driver, "_price", constrained)
    stats = driver.run(spans[:1], settings, archive, LIMITS)
    assert stats["published"] == stats["deferred"] == 1
    monkeypatch.setattr(driver, "_price", price)
    stats = driver.run(spans[:1], settings, archive, LIMITS)
    assert stats["skipped"] == stats["published"] == 1
    assert len(committed(settings)) == 2


def test_interrupted_logging_and_failed_combination_do_not_republish(fixture, monkeypatch):
    settings, archive, spans = fixture
    append = Progress.append
    def crash(self, event, status, **extra):
        if status == "published":
            raise RuntimeError("lost stdout and CSV")
        append(self, event, status, **extra)
    monkeypatch.setattr(Progress, "append", crash)
    with pytest.raises(RuntimeError, match="lost stdout"):
        driver.run(spans, settings, archive, LIMITS)
    assert len(committed(settings)) == 1
    monkeypatch.setattr(Progress, "append", append)
    with monkeypatch.context() as m:
        def fail(settings):
            raise RuntimeError("weight creation failed")
        m.setattr(driver, "combine_published", fail)
        with pytest.raises(RuntimeError, match="weight creation"):
            driver.run(spans, settings, archive, LIMITS)
    assert len(committed(settings)) == 2
    monkeypatch.setattr(driver, "_publish", lambda *a: pytest.fail("unexpected retry"))
    with monkeypatch.context() as m:
        m.setattr(driver, "inspect_source", lambda *a: pytest.fail("unexpected archive access"))
        driver.retry_combination(settings, LIMITS)
        assert not Progress(settings.products_dir.parent).dirty
    assert driver.run(spans, settings, archive, LIMITS)["skipped"] == 2


def test_preflight_read_only_and_rejects_overlap(fixture):
    settings, archive, spans = fixture
    assert len(inspect_plan(spans, settings, forecast=True)) == 2
    with pytest.raises(ValueError, match="overlaps"):
        inspect_plan([spans[0], replace(spans[0], line=3)], settings)
    assert not settings.products_dir.parent.exists()


def test_cli_requires_explicit_opt_in_and_root(fixture, monkeypatch):
    settings, archive, spans = fixture
    root = settings.products_dir.parent
    for command in ("pilot", "run", "retry-combination"):
        with pytest.raises(SystemExit):
            main([command, "--store", str(root)])
        with pytest.raises(SystemExit):
            main([command, "--execute"])
    assert main(["status", "--store", str(root)]) == 0
    assert not root.exists()


def test_reviewed_inventory_and_priorities(tmp_path):
    inputs = Path(__file__).resolve().parents[1] / "initialization"
    spans = read_schedule(inputs / "inventory.jsonl", inputs / "phases.csv", tmp_path, get_settings())
    assert (len(spans), len({s.line for s in spans}), len({s.path for s in spans})) == (129, 75, 67)
    assert [s.start.year for s in spans[1:4]] == [2026, 2025, 2024]
    assert all(s.variable == "2m_temperature" for s in spans[1:4])
    assert {s.phase for s in spans} == set(range(1, 8))
    assert all(s.record["aggregation"] == "average" for s in spans if s.line == 75)
    assert not list(tmp_path.iterdir())


def test_quota_floor_stops_before_splitting_or_extracting(fixture, monkeypatch):
    settings, archive, spans = fixture
    settings.access.update(total_storage_bytes=10**9, storage_bytes=LIMITS.reserve + 1)
    monkeypatch.setattr(driver, "split", lambda *a: pytest.fail("no smaller batch could fit"))
    monkeypatch.setattr(driver, "stage_slice", lambda *a: pytest.fail("unexpected extraction"))
    stats = driver.run(spans, settings, archive, LIMITS)
    assert stats["deferred"] == 1 and not committed(settings)
    assert not Progress(settings.products_dir.parent).dirty


def test_overbudget_measured_stage_discards_receipt_and_files(fixture, monkeypatch):
    settings, archive, spans = fixture
    settings.access.update(total_storage_bytes=10**9, storage_bytes=LIMITS.reserve + 1)
    price = driver._price

    def underestimated(*args):
        price(*args)
        return True

    monkeypatch.setattr(driver, "_price", underestimated)
    assert driver.run(spans, settings, archive, LIMITS)["deferred"] == 1
    assert not committed(settings) and not settings.catalog_db.exists()
    assert not list(settings.products_dir.rglob("*.nc"))
    assert "pending phase combination" in Progress(settings.products_dir.parent).last["last_error"]


def test_phase_boundary_and_retention_rollover(fixture, monkeypatch):
    settings, archive, spans = fixture
    spans[1] = replace(spans[1], phase=2)
    monkeypatch.setattr(driver.hierarchy, "current_utc_month", lambda: pd.Period("2026-12", freq="M"))
    driver.run(spans[:1], settings, archive, LIMITS)
    progress = Progress(settings.products_dir.parent)
    assert progress.year == 2026 and progress.latest["phase-1"] == "verified"
    monkeypatch.setattr(driver.hierarchy, "current_utc_month", lambda: pd.Period("2027-01", freq="M"))
    with pytest.raises(ValueError, match="accept-rollover"):
        driver.run(spans, settings, archive, LIMITS)
    result = driver.run(spans, settings, archive, LIMITS, accept_rollover=True)
    assert result["skipped"] == result["published"] == 1
    with progress.path.open() as stream:
        assert [row["phase"] for row in csv.DictReader(stream) if row["status"] == "verified"] == ["1", "2"]


def test_mount_and_pilot_verification_are_separate_from_publication(fixture, monkeypatch, capsys):
    settings, archive, spans = fixture
    spans = [replace(span, phase=0) for span in spans]
    with pytest.raises(ValueError, match="mount is unavailable"):
        driver.run(spans, settings, archive, replace(LIMITS, require_mount=True), pilot=True)
    assert not committed(settings)
    def fail_query(*args):
        raise ValueError("failed query check")

    monkeypatch.setattr("storage.initialize.pilot.verify_pilot", fail_query)
    with pytest.raises(ValueError, match="failed query check"):
        driver.run(spans, settings, archive, LIMITS, pilot=True)
    progress = Progress(settings.products_dir.parent)
    assert progress.latest["phase-0"] == "verified"
    assert progress.latest["pilot-validation"] == "failed"
    monkeypatch.setattr("storage.initialize.pilot.verify_pilot", lambda s, items: None)
    assert driver.run(spans, settings, archive, LIMITS, pilot=True)["skipped"] == 2
    progress = Progress(settings.products_dir.parent)
    progress.report()
    assert "actual / estimate" in capsys.readouterr().out
    assert progress.latest["pilot-validation"] == "verified"
    with pytest.raises(ValueError, match="separate stores"):
        driver.run(spans, settings, archive, LIMITS)


def test_month_change_during_staging_discards_unpublished_batch(fixture, monkeypatch):
    settings, archive, spans = fixture
    ingest = driver.ingest_batch
    monkeypatch.setattr(driver.hierarchy, "current_utc_month", lambda: pd.Period("2027-01", freq="M"))

    def cross_month(records, staged):
        ingest(records, staged)
        monkeypatch.setattr(driver.hierarchy, "current_utc_month", lambda: pd.Period("2027-02", freq="M"))

    monkeypatch.setattr(driver, "ingest_batch", cross_month)
    with pytest.raises(ValueError, match="UTC month changed"):
        driver.run(spans, settings, archive, LIMITS)
    assert not committed(settings)
