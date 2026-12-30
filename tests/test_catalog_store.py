"""Batch boundaries, normalized identities and indexed query selection."""

import sqlite3
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
from test_access import query, settings_for_access
from test_ingestion_v1 import batch, levels
from test_ingestion_windows import crop, ingest

from storage.catalog_store import open_catalog
from storage.ingest_data import incremental
from storage.ingest_data.ingest_data import IngestionStateError, validate_existing_store
from storage.ingest_data.publication import staged_store
from storage.query_data.executor import execute_query
from storage.query_data.query_data import plan_query


def test_normalized_catalog_and_one_source_transaction(tmp_path, monkeypatch):
    settings = settings_for_access(tmp_path)
    settings.combined_dataset["enabled"] = False
    statements = []
    connect = sqlite3.connect

    def trace(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", trace)
    times = pd.date_range("2020-01-31", periods=48, freq="h")
    rows = [crop(tmp_path, str(i), box, times)
            for i, box in enumerate(((0, 0, 8, 6), (0, 6, 8, 12)))]
    with patch.object(incremental, "invalidate_combined", wraps=incremental.invalidate_combined) as mark:
        ingest(settings, tmp_path, *rows)
        mark.assert_called_once()
        assert mark.call_args.args[1] == {"2020-01-31", "2020-02-01"}
    writes = [i for i, sql in enumerate(statements) if "INTO partitions" in sql]
    # SQLite traces the parent statement again when running accounting triggers.
    assert len({statements[i] for i in writes}) == 8  # two tiles, two months and two levels
    assert not any(sql == "COMMIT" for sql in statements[writes[0]:writes[-1]])
    assert settings.catalog_db.is_file()
    root = settings.products_dir.parent
    for name in ("metadata.jsonl", "catalogs/datasets.jsonl", "catalogs/grids.jsonl", "support/series.jsonl"):
        assert not (root / name).exists()
    with open_catalog(settings) as catalog:
        for table, count in dict(datasets=1, grids=1, variables=1, policies=1, windows=2,
                                 levels=2, series=2, support=4, partitions=8).items():
            assert catalog.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == count
        assert not catalog.db.execute("PRAGMA foreign_key_check").fetchall()
        names = {r["name"] for r in catalog.db.execute("PRAGMA table_info(partitions)")}
        assert names.isdisjoint({"grid_id", "variable", "dataset_variant_id", "aggregation", "cadence"})
    ingest(settings, tmp_path, *rows)
    assert len(validate_existing_store(settings)) == 8


def test_catalog_rollback_isolates_published_database(tmp_path):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", pd.date_range("2020-01-01", periods=24, freq="h"),
          2, levels((1, "source")))
    original = settings.catalog_db.read_bytes()
    with staged_store(settings, publish=False) as staged:
        assert not staged.catalog_db.samefile(settings.catalog_db)
        with pytest.raises(RuntimeError, match="interrupt"):
            with open_catalog(staged, write=True) as catalog:
                row, = catalog.products()
                catalog.mark_stale(row["partition_id"])
                raise RuntimeError("interrupt")
        with open_catalog(staged, write=True) as catalog:
            assert not catalog.products()[0]["stale"]
            catalog.mark_stale(row["partition_id"])
        with open_catalog(settings) as live:
            assert not live.products()[0]["stale"]
    assert settings.catalog_db.read_bytes() == original
    assert not list(settings.catalog_db.parent.glob("catalog.sqlite-*"))


def test_query_prunes_other_tiles_and_months_before_decoding(tmp_path):
    settings = settings_for_access(tmp_path)
    times = pd.date_range("2020-01-31", periods=48, freq="h")
    ingest(settings, tmp_path, crop(tmp_path, "both", (0, 0, 8, 12), times))
    q = query(variable="rain", time_start="2020-02-01", time_end="2020-02-01",
              region=dict(west=61, east=62, south=1, north=2), function="get-data")
    with open_catalog(settings, write=True) as catalog:
        # A full scan that decodes any other partition or source month will fail.
        catalog.db.execute("""UPDATE partitions SET time_ranges='invalid' WHERE time_start < '2020-02'
            OR bounds IN (SELECT id FROM windows WHERE grid_x_stop<=4)""")
        catalog.db.execute("UPDATE support SET observations='invalid'")
    plan = plan_query(q, settings)
    assert len(plan.index_records) == 2
    assert all(r["grid_x_start"] == 4 and r["time_start"].startswith("2020-02")
               for r in plan.index_records)
    group, = execute_query(q, settings).groups
    assert not group.miss_set
    np.testing.assert_allclose(group.data.rain[0], [[17, 18], [29, 30]])


def test_calendar_interval_and_empty_store(tmp_path):
    settings = settings_for_access(tmp_path)
    q = query(time_start="2020-02-29", time_end="2020-02-29", time_unit="Day")
    assert not plan_query(q, settings).index_records
    assert not settings.catalog_db.exists()
    times = pd.date_range("2020-02-01", periods=29, freq="D")
    batch(settings, tmp_path / "month", times, 1, levels((1, "month")), cadence="1D")
    assert len(plan_query(q, settings, refine=False).index_records) == 1
    q.update(time_start="2020-03-01", time_end="2020-03-01")
    assert not plan_query(q, settings, refine=False).index_records


def test_tile_and_calendar_index_work_is_bounded_for_old_queries(tmp_path):
    """Adding unrelated tile history shouldn't cause a scan for the earliest day."""
    from tests.benchmarks.benchmark_catalog import add_history

    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "first", pd.date_range("2020-01-01", periods=2),
          1, levels((1, "source")), cadence="1D")
    add_history(settings, tiles=100)
    with open_catalog(settings) as catalog:
        variant = catalog.variables()[0]["dataset_variant_id"]
        for year in (1000, 1005, 2020):
            # Interrupt at 10,000 VM steps. Scanning all 12,001 entries exceeds
            # this by a wide margin. An indexed lookup should be well below it.
            catalog.db.set_progress_handler(lambda: 1, 10_000)
            rows = catalog.products(variant=variant, variable="temp", windows=[(0, 1, 0, 1)],
                                    start=f"{year}-01-01", stop=f"{year}-01-02")
            catalog.db.set_progress_handler(None, 0)
            assert len(rows) == 1


def test_old_catalog_is_not_mistaken_for_an_empty_store(tmp_path):
    settings = settings_for_access(tmp_path)
    root = settings.products_dir.parent
    root.mkdir(parents=True)
    legacy = root / "metadata.jsonl"
    legacy.write_text("{}\n")
    with pytest.raises(IngestionStateError, match="JSONL"):
        validate_existing_store(settings)
    assert legacy.read_text() == "{}\n" and not settings.catalog_db.exists()


def test_new_level_backfills_each_tile_when_revisited(tmp_path):
    settings = settings_for_access(tmp_path)
    dates = pd.date_range("2019-12-31", periods=24, freq="h")
    base = levels((1, "source"))
    ingest(settings, tmp_path, crop(tmp_path, "base", (0, 0, 8, 12), dates, policy=base))
    recent = dates + pd.Timedelta(days=32)
    for col, bounds in enumerate(((0, 0, 8, 4), (0, 4, 8, 12))):
        policy = levels((2, "day")) if col == 0 else base
        ingest(settings, tmp_path, crop(tmp_path, str(col), bounds, recent, policy=policy))
        with open_catalog(settings) as catalog:
            historical = catalog.products(level=("Day", 2), stop="2020-01-01")
        assert sorted(r["grid_x_start"] for r in historical) == [0, 4][:col+1]


def test_hourly_correction_with_unchanged_day_never_uses_old_spatial_bounds(tmp_path):
    settings = settings_for_access(tmp_path)
    times = pd.date_range("2020-01-01", periods=2, freq="h")
    q = query(function="find-time", predicate="gt", filter_value=5,
              time_end="2020-01-01T00", region=dict(west=9, east=10.1, south=-1, north=1))
    values = np.array([1, 9])[:, None, None]
    policy = levels((2, "source"))
    batch(settings, tmp_path / "first", times, values, policy)
    assert not execute_query(q, settings).groups[0].data.temp.size
    batch(settings, tmp_path / "replace", times, values[::-1], policy)
    with open_catalog(settings) as catalog:
        row, = catalog.support()
        assert not row["shared_extrema"]
        assert row["day_revisions"] == {"2020-01-01": 1}
    np.testing.assert_array_equal(execute_query(q, settings).groups[0].data.temp, [9])


def test_daily_bound_permits_hourly_match(tmp_path):
    settings = settings_for_access(tmp_path)
    times = pd.date_range("2020-01-01", periods=24, freq="h")
    values = np.ones((24, 1, 1))
    values[1] = 9
    batch(settings, tmp_path / "day", times, values, levels((1, "source"), (1, "day")))
    q = query(function="find-time", predicate="gt", filter_value=5)
    plan = plan_query(q, settings)
    assert plan.coverage.groups[0].layout.guards
    assert all(plan.block_groups[0].blocks[c.block]["temporal_resolution"] == "Day"
               for c in plan.coverage.groups[0].layout.guards.values())
    result = execute_query(q, settings).groups[0].data
    np.testing.assert_allclose(result.temp, [9])
    assert result.get_index("timestamp").tolist() == [times[1]]


def test_nonoverlap_checked_once_until_new_overlap_or_policy_change(tmp_path):
    from storage.ingest_data import combine_data as combo

    settings = settings_for_access(tmp_path)
    times = pd.date_range("2020-01-01", periods=24, freq="h")
    ingest(settings, tmp_path, crop(tmp_path, "left", (0, 0, 8, 4), times))
    with patch.object(combo, "_combine_day", wraps=combo._combine_day) as compute:
        ingest(settings, tmp_path, crop(tmp_path, "right", (0, 4, 8, 12), times, dataset="b"))
        assert compute.call_count == 1
        with patch.object(combo, "staged_store", side_effect=AssertionError("unnecessary stage")):
            assert not combo.combine_data(settings=settings)
            ingest(settings, tmp_path, crop(tmp_path, "other", (0, 4, 8, 12), times, dataset="b"))
        settings.combined_dataset["minimum_daily_coverage"] = .9
        assert not combo.combine_data(settings=settings)
        assert compute.call_count == 2
        ingest(settings, tmp_path, crop(tmp_path, "overlap", (0, 0, 8, 4), times, dataset="b"))
        assert compute.call_count == 3
        with open_catalog(settings) as catalog:
            assert len(catalog.support(combined=True)) == 1
