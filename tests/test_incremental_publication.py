"""Incremental publication keeps validation and accounting proportional to changed files."""

import os
from pathlib import Path

import pandas as pd
import pytest
from test_ingest_data import _settings, _write_existing_store
from test_ingestion_v1 import batch, levels, settings_for

from storage.catalog_store import Catalog, open_catalog
from storage.catalog import stable_128_bit_id
from storage.ingest_data import combine_data as combination
from storage.ingest_data import ingest_data as driver
from storage.ingest_data.publication import staged_store, store_path
from storage.limits import storage_bytes


def test_ingestion_does_not_revisit_unrelated_months(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    settings.combined_dataset["enabled"] = False
    policy = levels((1, "source"))
    first = pd.date_range("2024-01-01", periods=2, freq="h")
    batch(settings, tmp_path / "jan", first, 1, policy)
    root = settings.products_dir.parent
    original = {p for d in [settings.products_dir, root / "support"] for p in d.rglob("*.nc")}
    assert len(original) == 2
    stat, link, rglob, products = Path.stat, os.link, Path.rglob, Catalog.products

    def checked_stat(path, *args, **kwargs):
        assert path not in original
        return stat(path, *args, **kwargs)

    def checked_link(source, target, *args, **kwargs):
        assert source not in original
        return link(source, target, *args, **kwargs)

    def checked_walk(path, *args, **kwargs):
        assert path not in (root, settings.products_dir, root / "support")
        return rglob(path, *args, **kwargs)

    def checked_products(catalog, **filters):
        assert filters
        return products(catalog, **filters)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", checked_stat)
        patch.setattr(os, "link", checked_link)
        patch.setattr(Path, "rglob", checked_walk)
        patch.setattr(Catalog, "products", checked_products)
        feb = first + pd.Timedelta(days=31)
        report = batch(settings, tmp_path / "feb", feb, 2, policy)
        assert report["partitions"] == 2
        assert report["new_partitions"] == 1
        batch(settings, tmp_path / "correct", feb, 3, policy)

    assert len(driver.validate_existing_store(settings)) == 2
    files = [settings.catalog_db, *settings.grids_dir.glob("*"), *settings.bucket_lookup_dir.glob("*"),
             *settings.products_dir.rglob("*.nc"), *(root / "support").rglob("*.nc")]
    assert storage_bytes(settings) == sum(p.stat().st_size for p in files)


def test_catalog_accounting_tracks_replacement_removal_and_rollback(tmp_path):
    settings = _settings(tmp_path)
    path = _write_existing_store(settings, create_product=True)
    with pytest.raises(RuntimeError, match="rollback"):
        with open_catalog(settings, write=True) as catalog:
            product, = catalog.products()
            support, = catalog.support()
            catalog.save_product(dict(product, size_bytes=31))
            catalog.save_support(dict(support, size_bytes=11))
            assert catalog.partition_count() == 1
            assert catalog.managed_file_bytes() == 42
            catalog.delete_product(product["partition_id"])
            assert catalog.partition_count() == 0
            assert catalog.managed_file_bytes() == 11
            catalog.delete_support(support["series_id"], support["month"])
            assert catalog.managed_file_bytes() == 0
            raise RuntimeError("rollback")
    with open_catalog(settings) as catalog:
        assert catalog.managed_file_bytes() == path.stat().st_size
        assert catalog.partition_count() == 1
    with open_catalog(settings, write=True) as catalog:
        catalog.db.execute("UPDATE storage_totals SET bytes=bytes+1")
    with pytest.raises(driver.IngestionStateError, match="storage totals"):
        driver.validate_existing_store(settings)


def test_staged_change_requires_matching_file_and_catalog_row(tmp_path):
    settings = _settings(tmp_path)
    path = _write_existing_store(settings, create_product=True)
    original = settings.catalog_db.read_bytes()
    with pytest.raises(ValueError, match="incorrectly sized"):
        with staged_store(settings) as stage:
            with open_catalog(stage, write=True) as catalog:
                row, = catalog.products()
                target = store_path(stage, row["relative_path"])
                write = target.with_suffix(".tmp")
                write.write_bytes(b"corrupt output")
                write.replace(target)
                catalog.save_product(row)
    with pytest.raises(ValueError, match="Unindexed"):
        with staged_store(settings) as stage:
            store_path(stage, row["relative_path"]).unlink()
    assert path.read_bytes() == b"product"
    assert settings.catalog_db.read_bytes() == original


def test_missing_touched_support_cannot_be_silently_recreated(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2024-01-01", periods=2, freq="h")
    policy = levels((1, "source"))
    batch(settings, tmp_path / "first", dates, 1, policy)
    root = settings.products_dir.parent
    file, = (root / "support").rglob("*.nc")
    file.unlink()
    before = settings.catalog_db.read_bytes()
    with pytest.raises(FileNotFoundError):
        batch(settings, tmp_path / "more", dates + pd.Timedelta(hours=2), 2, policy)
    assert settings.catalog_db.read_bytes() == before
    assert not file.exists()


def test_rejected_combination_does_not_publish_new_weights(tmp_path):
    settings = _settings(tmp_path)
    settings.access = {"storage_bytes": 10}
    cache = settings.products_dir.parent / "regridding"
    settings.combined_dataset["cache_dir"] = cache
    weights = cache / "weights"
    weights.mkdir(parents=True)
    (weights / "old.nc").write_bytes(b"123")
    with pytest.raises(ValueError, match="Storage limit"):
        with staged_store(settings, stage_cache=True) as stage:
            staged_weights = stage.combined_dataset["cache_dir"] / "weights"
            assert (staged_weights / "old.nc").samefile(weights / "old.nc")
            (staged_weights / "new.nc").write_bytes(b"12345678")
    assert settings.combined_dataset["cache_dir"] == cache
    assert not (weights / "new.nc").exists()
    assert storage_bytes(settings) == 3


def test_withdrawal_selects_only_intersecting_month_and_parents(tmp_path):
    settings = _settings(tmp_path)
    _write_existing_store(settings, create_product=True)
    with open_catalog(settings, write=True) as catalog:
        template, = catalog.products()
        for unit, cadence, start, end in [
            ("Day", "1D", "2020-12-31", "2020-12-31"),
            ("Day", "1D", "2021-01-01", "2021-01-01"),
            ("Month", "1MS", "2020-01-01", "2020-12-01"),
            ("Year", "1YS", "2020-01-01", "2020-01-01"),
        ]:
            path = settings.products_dir / f"{unit}_{start}.nc"
            path.write_bytes(b"data")
            first = pd.Timestamp(start).isoformat()
            last = pd.Timestamp(end).isoformat()
            catalog.save_product(dict(
                template, partition_id=stable_128_bit_id(dict(name=path.name)),
                temporal_resolution=unit, cadence=cadence, time_start=first, time_end=last,
                time_ranges=[[first, last]], relative_path=f"products/{path.name}", size_bytes=4,
            ))
        # Both unaffected partitions must be filtered out before JSON decoding.
        catalog.db.execute("""UPDATE partitions SET time_ranges='invalid'
            WHERE time_stop <= '2020-12-01T00:00:00' OR time_start >= '2021-01-01T00:00:00'""")
    with staged_store(settings, publish=False) as stage:
        with open_catalog(stage, write=True) as catalog:
            combination._withdraw_periods("fixture", "2020-12", stage, catalog)
            assert catalog.partition_count() == 2
            assert {Path(row[0]).name for row in catalog.db.execute(
                "SELECT relative_path FROM partitions"
            )} == {"source.nc", "Day_2021-01-01.nc"}


def test_policy_recheck_streams_months_in_one_retriable_stage(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    first = pd.date_range("2020-01-01", periods=18, freq="h")
    second = pd.date_range("2020-02-01", periods=24, freq="h")
    for name in ("a", "b"):
        batch(settings, tmp_path / name, first.union(second), 3, levels((1, "year")), dataset=name)
    before = settings.catalog_db.read_bytes()
    settings.combined_dataset["minimum_daily_coverage"] = 1.0
    events = []
    support, combine = Catalog.support, combination._combine_day

    def track_reads(catalog, **filters):
        if filters.get("combined") is False:
            assert filters["variable"] == "temp"
            assert filters["first"] == filters["last"]
            events.append(("read", filters["first"]))
        return support(catalog, **filters)

    def interrupted(inputs, day, *args):
        events.append(("combine", day))
        if day == "2020-02-01":
            raise RuntimeError("second month failed")
        return combine(inputs, day, *args)

    with monkeypatch.context() as patch:
        patch.setattr(Catalog, "support", track_reads)
        patch.setattr(combination, "_combine_day", interrupted)
        with pytest.raises(RuntimeError, match="second month failed"):
            combination.combine_data(settings=settings)
    assert events == [("read", "2020-01"), ("combine", "2020-01-01"),
                      ("read", "2020-02"), ("combine", "2020-02-01")]
    assert settings.catalog_db.read_bytes() == before
    assert len(driver.validate_existing_store(settings)) == 2
    combination.combine_data(settings=settings)
    remaining, = driver.validate_existing_store(settings)
    assert remaining["time_start"].startswith("2020-02-01")
    assert not remaining["stale"]
    assert not combination.combine_data(settings=settings)
