import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from storage.ingest_data import ingest_data as driver
from storage.ingest_data.downloaded_manifest import append_downloaded_record


def _settings(tmp_path: Path):
    root = tmp_path / "storage" / "data"
    return SimpleNamespace(
        supported_coarseness_factors=(1, 2, 4),
        _downloaded=root / "tmp" / "downloaded",
        _standardized=root / "tmp" / "standardized",
        _query_results=root / "tmp" / "query_results",
        downloaded_data_=root / "tmp" / "downloaded" / "downloaded_data.jsonl",
        standardized_data_=root / "tmp" / "standardized" / "standardized_metadata.jsonl",
        catalogs_dir=root / "catalogs",
        datasets_catalog=root / "catalogs" / "datasets.jsonl",
        grids_catalog=root / "catalogs" / "grids.jsonl",
        grids_dir=root / "catalogs" / "grids",
        bucket_lookup_dir=root / "bucket_lookup",
        products_dir=root / "products",
        product_index=root / "metadata.jsonl",
        combined_dataset={
            "enabled": False,
            "repository": "polaris",
            "dataset": "combined",
        },
        container_grid={
            "lon_min": 0,
            "lat_min": -90,
            "lon_size": 60,
            "lat_size": 30,
        },
        name_docs={
            "copernicusclimatedatastore": {
                "era5_single_level": {"variables": {"2m_temperature": "2m_temperature"}}
            }
        },
    )


def _record(path: Path, *, variable: str = "2m_temperature") -> dict:
    return {
        "file_paths": [str(path)],
        "aggregation": "average",
        "levels": [
            {"space": "coarsen-2", "time": "source"},
            {"space": "coarsen-4", "time": "source"},
        ],
        "repository": "copernicusclimatedatastore",
        "dataset": "era5_single_level",
        "variable": variable,
        "spatial_resolution": 0.25,
        "temporal_resolution": "1H",
        "additional_parameters": {},
    }


def _request(record: dict, **optional) -> dict:
    result = {**record, **optional}
    result.pop("file_paths", None)
    return result


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record) + "\n" for record in records),
        encoding="utf-8",
    )


def _source_file(
    path: Path,
    *,
    frequency: str = "1h",
    variable: str = "2m_temperature",
) -> Path:
    data = xr.Dataset(
        {
            variable: (
                ("time", "latitude", "longitude"),
                np.arange(8, dtype=np.float32).reshape(2, 2, 2),
                {"units": "K"},
            )
        },
        coords={
            "time": pd.date_range("2020-01-01", periods=2, freq=frequency),
            "latitude": [70.0, 70.25],
            "longitude": [-10.0, -9.75],
        },
    )
    data.to_netcdf(path)
    return path


def _write_existing_store(settings, *, create_product: bool) -> Path:
    dataset_id = "1" * 32
    grid_id = "2" * 32
    partition_id = "3" * 32
    product = settings.products_dir / "variant" / "source.nc"
    if create_product:
        product.parent.mkdir(parents=True, exist_ok=True)
        product.write_bytes(b"product")
    _write_jsonl(
        settings.product_index,
        [
            {
                "partition_id": partition_id,
                "series_id": "fixture",
                "dataset_variant_id": dataset_id,
                "variable": "2m_temperature",
                "grid_id": grid_id,
                "temporal_resolution": "Source",
                "coarseness_factor": 1,
                "time_start": "2020-01-01T00:00:00",
                "time_end": "2020-01-01T01:00:00",
                "grid_y_start": 0,
                "grid_y_stop": 2,
                "grid_x_start": 0,
                "grid_x_stop": 2,
                "relative_path": "products/variant/source.nc",
                "schema_version": 1,
            }
        ],
    )
    _write_jsonl(
        settings.datasets_catalog,
        [
            {
                "dataset_variant_id": dataset_id,
                "repository": "copernicusclimatedatastore",
                "dataset": "era5_single_level",
                "additional_parameters": {},
                "variables": {"2m_temperature": {"units": "K"}},
                "schema_version": 1,
            }
        ],
    )
    grid = settings.grids_dir / f"{grid_id}.nc"
    grid.parent.mkdir(parents=True, exist_ok=True)
    grid.touch()
    _write_jsonl(
        settings.grids_catalog,
        [
            {
                "grid_id": grid_id,
                "grid_type": "rectilinear",
                "shape_y": 2,
                "shape_x": 2,
                "relative_path": f"catalogs/grids/{grid_id}.nc",
                "schema_version": 1,
            }
        ],
    )
    _write_jsonl(
        settings.bucket_lookup_dir / f"{grid_id}.jsonl",
        [
            {
                "grid_id": grid_id,
                "bucket_id": "bucket",
                "grid_y_start": 0,
                "grid_y_stop": 2,
                "grid_x_start": 0,
                "grid_x_stop": 2,
                "schema_version": 1,
            }
        ],
    )
    from storage.ingest_data.product_partitions import dataset_variant_identity

    variant = driver._read_jsonl(settings.datasets_catalog)[0]
    variant["dataset_variant_id"] = dataset_variant_identity(variant)[0]
    _write_jsonl(settings.datasets_catalog, [variant])
    row = driver._read_jsonl(settings.product_index)[0]
    row["dataset_variant_id"] = variant["dataset_variant_id"]
    _write_jsonl(settings.product_index, [row])
    support = settings.products_dir.parent / "support" / "fixture.nc"
    support.parent.mkdir(exist_ok=True)
    support.touch()
    _write_jsonl(
        driver.support_index(settings),
        [
            dict(
                variant,
                series_id="fixture",
                grid_id=grid_id,
                relative_path="support/fixture.nc",
            )
        ],
    )
    return product


def test_no_request_file_selects_entire_downloaded_queue(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    records = [
        _record(tmp_path / "first.nc"),
        _record(tmp_path / "second.nc"),
    ]
    _write_jsonl(settings.downloaded_data_, records)

    selected, remaining = driver.select_data_to_manage(settings)

    assert selected == records
    assert remaining == []


@pytest.mark.parametrize("file_paths", [[], None, ["/data/source.nc"]])
def test_data_to_manage_rejects_file_paths(tmp_path, file_paths):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    request = _request(_record(tmp_path / "source.nc"))
    request["file_paths"] = file_paths
    request_path = settings.products_dir.parent / "data_to_manage.json"
    request_path.write_text(json.dumps([request]), encoding="utf-8")

    with pytest.raises(ValueError, match="must not contain file_paths"):
        driver.select_data_to_manage(settings)


def test_malformed_downloaded_manifest_reports_line(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    settings.downloaded_data_.write_text("{not-json}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="at line 1"):
        driver.select_data_to_manage(settings)


def test_unavailable_request_preserves_downloaded_manifest(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    downloaded = _record(tmp_path / "downloaded.nc")
    _write_jsonl(settings.downloaded_data_, [downloaded])
    request = _request(downloaded, variable="surface_pressure")
    request_path = settings.products_dir.parent / "data_to_manage.json"
    request_path.write_text(json.dumps([request]), encoding="utf-8")

    with pytest.raises(driver.IngestionStateError, match="not been downloaded"):
        driver.select_data_to_manage(settings)

    assert driver._read_jsonl(settings.downloaded_data_) == [downloaded]


def test_one_unavailable_request_rejects_the_whole_selection(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    downloaded = _record(tmp_path / "downloaded.nc")
    _write_jsonl(settings.downloaded_data_, [downloaded])
    request_path = settings.products_dir.parent / "data_to_manage.json"
    request_path.write_text(
        json.dumps(
            [
                _request(downloaded),
                _request(downloaded, variable="surface_pressure"),
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(driver.IngestionStateError, match="not been downloaded"):
        driver.select_data_to_manage(settings)

    assert driver._read_jsonl(settings.downloaded_data_) == [downloaded]


def test_request_selects_subset_and_preserves_manifest_order(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    first = {**_record(tmp_path / "first.nc"), "region": "west"}
    second = {**_record(tmp_path / "second.nc"), "region": "east"}
    third = {**_record(tmp_path / "third.nc"), "region": "south"}
    _write_jsonl(settings.downloaded_data_, [first, second, third])
    request_path = settings.products_dir.parent / "data_to_manage.json"
    request_path.write_text(
        json.dumps([_request(second, region="east")]),
        encoding="utf-8",
    )

    selected, remaining = driver.select_data_to_manage(settings)

    assert selected == [second]
    assert remaining == [first, third]


def test_broad_request_selects_multiple_downloaded_shards(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    west = {**_record(tmp_path / "west.nc"), "region": "west"}
    east = {**_record(tmp_path / "east.nc"), "region": "east"}
    pressure = _record(tmp_path / "pressure.nc", variable="surface_pressure")
    _write_jsonl(settings.downloaded_data_, [west, east, pressure])
    request_path = settings.products_dir.parent / "data_to_manage.json"
    request_path.write_text(
        json.dumps([_request(_record(tmp_path / "request.nc"))]),
        encoding="utf-8",
    )

    selected, remaining = driver.select_data_to_manage(settings)

    assert selected == [west, east]
    assert remaining == [pressure]


def test_overlapping_requests_select_deduplicated_union(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    west = {**_record(tmp_path / "west.nc"), "region": "west"}
    east = {**_record(tmp_path / "east.nc"), "region": "east"}
    _write_jsonl(settings.downloaded_data_, [west, east])
    request_path = settings.products_dir.parent / "data_to_manage.json"
    request_path.write_text(
        json.dumps(
            [
                _request(_record(tmp_path / "request.nc")),
                _request(west, region="west"),
            ]
        ),
        encoding="utf-8",
    )

    selected, remaining = driver.select_data_to_manage(settings)

    assert selected == [west, east]
    assert remaining == []


def test_selection_rejects_source_shared_with_unselected_record(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    source = tmp_path / "shared.nc"
    temperature = _record(source)
    pressure = _record(source, variable="surface_pressure")
    _write_jsonl(settings.downloaded_data_, [temperature, pressure])
    request_path = settings.products_dir.parent / "data_to_manage.json"
    request_path.write_text(
        json.dumps([_request(temperature)]),
        encoding="utf-8",
    )

    with pytest.raises(driver.IngestionStateError, match="share source paths"):
        driver.select_data_to_manage(settings)


def test_manifest_consumption_preserves_records_appended_after_selection(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    selected_record = _record(tmp_path / "selected.nc")
    appended_record = _record(tmp_path / "appended.nc", variable="surface_pressure")
    _write_jsonl(settings.downloaded_data_, [selected_record])
    selected, _ = driver.select_data_to_manage(settings)

    append_downloaded_record(settings.downloaded_data_, appended_record)
    remaining = driver.consume_downloaded_records(
        settings.downloaded_data_,
        selected,
        normalize=driver._normalize_record,
    )

    assert remaining == [appended_record]
    assert driver._read_jsonl(settings.downloaded_data_) == [appended_record]


def test_manifest_consumption_removes_only_one_identical_occurrence(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    record = _record(tmp_path / "source.nc")
    _write_jsonl(settings.downloaded_data_, [record])
    selected, _ = driver.select_data_to_manage(settings)

    append_downloaded_record(settings.downloaded_data_, record)
    remaining = driver.consume_downloaded_records(
        settings.downloaded_data_,
        selected,
        normalize=driver._normalize_record,
    )

    assert remaining == [record]
    assert driver._read_jsonl(settings.downloaded_data_) == [record]


@pytest.mark.parametrize("stale_name", ["orphan.nc", ".orphan.partial"])
def test_prep_storage_rejects_stale_files(tmp_path, stale_name):
    settings = _settings(tmp_path)
    settings._standardized.mkdir(parents=True)
    (settings._standardized / stale_name).touch()

    with pytest.raises(driver.IngestionStateError, match="Unfinished"):
        driver.prep_storage(settings)


def test_prep_storage_rejects_nonempty_standardized_metadata(tmp_path):
    settings = _settings(tmp_path)
    _write_jsonl(settings.standardized_data_, [{"file_path": "old.nc"}])

    with pytest.raises(driver.IngestionStateError, match="Unfinished"):
        driver.prep_storage(settings)


def test_prep_storage_rejects_catalog_without_product_index(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    _write_jsonl(settings.datasets_catalog, [{"orphan": True}])

    with pytest.raises(driver.IngestionStateError, match="without a nonempty"):
        driver.prep_storage(settings)


def test_prep_storage_rejects_missing_existing_product(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    _write_existing_store(settings, create_product=False)

    with pytest.raises(driver.IngestionStateError, match="missing products"):
        driver.prep_storage(settings)


def test_prep_storage_rejects_invalid_existing_index_schema(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    _write_existing_store(settings, create_product=True)
    record = driver._read_jsonl(settings.product_index)[0]
    record.pop("temporal_resolution")
    _write_jsonl(settings.product_index, [record])

    with pytest.raises(driver.IngestionStateError, match="Invalid existing"):
        driver.prep_storage(settings)


def test_ingestion_lock_blocks_another_driver(tmp_path):
    settings = _settings(tmp_path)
    lock_path = settings._downloaded.parent / "ingest_data.lock"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text('{"pid": 1234}\n', encoding="utf-8")

    with pytest.raises(driver.IngestionStateError, match="lock exists"):
        driver.ingest_data(settings=settings)


def test_check_data_validates_source_and_reports_bytes(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    source = _source_file(tmp_path / "source.nc")
    record = _record(source)

    records, total_bytes = driver.check_data([record], settings)

    assert records == [record]
    assert total_bytes == source.stat().st_size


def test_custom_settings_mapping_reaches_preflight_and_standardize(tmp_path):
    settings = _settings(tmp_path)
    settings.name_docs["copernicusclimatedatastore"]["era5_single_level"]["variables"] = {
        "source_temperature": "custom_temperature"
    }
    driver.prep_storage(settings)
    source = _source_file(
        tmp_path / "custom.nc",
        variable="source_temperature",
    )
    record = _record(source, variable="source_temperature")

    records, _ = driver.check_data([record], settings)
    driver.standardize(
        records,
        settings._standardized,
        settings.standardized_data_,
        settings=settings,
    )
    standardized = driver._read_jsonl(settings.standardized_data_)

    with xr.open_dataset(standardized[0]["file_path"]) as data:
        assert "custom_temperature" in data


def test_check_data_rejects_duplicate_resolved_source(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    source = _source_file(tmp_path / "source.nc")

    with pytest.raises(ValueError, match="listed more than once"):
        driver.check_data([_record(source), _record(source)], settings)


def test_check_data_rejects_declared_cadence_mismatch(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    source = _source_file(tmp_path / "source.nc", frequency="3h")

    with pytest.raises(ValueError, match="does not match"):
        driver.check_data([_record(source)], settings)


def test_check_disk_capacity_accepts_boundary_and_rejects_shortfall(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)

    exact = lambda _path: SimpleNamespace(total=1000, used=750, free=250)
    assert driver.check_disk_capacity(100, settings, 2.5, disk_usage=exact) == (250, 250)

    short = lambda _path: SimpleNamespace(total=1000, used=751, free=249)
    with pytest.raises(driver.InsufficientStorageError, match="Insufficient"):
        driver.check_disk_capacity(100, settings, 2.5, disk_usage=short)


def test_verify_standardize_checks_count_and_paths(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    standardized = settings._standardized / "standardized.nc"
    standardized.touch()
    _write_jsonl(settings.standardized_data_, [{"file_path": str(standardized)}])

    assert len(driver.verify_standardize(1, settings)) == 1
    with pytest.raises(driver.IngestionStateError, match="Expected 2"):
        driver.verify_standardize(2, settings)


def test_verify_aggregate_checks_index_catalogs_and_cleanup(tmp_path):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    _write_existing_store(settings, create_product=True)
    settings.standardized_data_.touch()

    result = driver.verify_aggregate(settings)

    assert result["partitions"] == 1
    assert result["product_bytes"] == len(b"product")


def test_ingest_data_runs_stages_in_order(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    settings.downloaded_data_.write_text("queued\n", encoding="utf-8")
    record = _record(tmp_path / "source.nc")
    calls = []

    monkeypatch.setattr(
        driver,
        "prep_storage",
        lambda _settings: calls.append("prepare"),
    )
    monkeypatch.setattr(
        driver,
        "select_data_to_manage",
        lambda _settings, _path, **_kwargs: calls.append("select") or ([record], []),
    )
    monkeypatch.setattr(
        driver,
        "check_data",
        lambda _records, _settings: calls.append("check") or (_records, 10),
    )
    monkeypatch.setattr(
        driver,
        "check_disk_capacity",
        lambda *_args: calls.append("disk"),
    )
    monkeypatch.setattr(
        driver,
        "standardize",
        lambda *_args, **_kwargs: calls.append("standardize"),
    )
    monkeypatch.setattr(
        driver,
        "verify_standardize",
        lambda *_args: calls.append("verify-standardize") or [{"file_path": "x"}],
    )
    monkeypatch.setattr(
        driver,
        "consume_downloaded_records",
        lambda *_args, **_kwargs: calls.append("consume-downloads") or [],
    )
    monkeypatch.setattr(
        driver,
        "aggregate_standardized_metadata",
        lambda **_kwargs: calls.append("aggregate") or [],
    )
    monkeypatch.setattr(
        driver,
        "verify_aggregate",
        lambda *_args: (
            calls.append("verify-aggregate")
            or {
                "partitions": 1,
                "new_partitions": 0,
                "product_bytes": 1,
                "product_counts": {},
            }
        ),
    )

    result = driver.ingest_data(settings=settings)

    assert calls == [
        "prepare",
        "select",
        "check",
        "disk",
        "standardize",
        "verify-standardize",
        "consume-downloads",
        "aggregate",
        "verify-aggregate",
    ]
    assert result["input_records"] == 1


def test_standardize_failure_keeps_manifest_and_stops(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    selected_record = _record(tmp_path / "selected.nc")
    queued_record = _record(tmp_path / "queued.nc", variable="surface_pressure")
    original_records = [selected_record, queued_record]
    _write_jsonl(settings.downloaded_data_, original_records)

    monkeypatch.setattr(driver, "prep_storage", lambda _settings: None)
    monkeypatch.setattr(
        driver,
        "select_data_to_manage",
        lambda _settings, _path, **_kwargs: (
            [selected_record],
            [queued_record],
        ),
    )
    monkeypatch.setattr(
        driver,
        "check_data",
        lambda _records, _settings: (_records, 10),
    )
    monkeypatch.setattr(driver, "check_disk_capacity", lambda *_args: None)
    monkeypatch.setattr(
        driver,
        "standardize",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("failed")),
    )
    aggregate = monkeypatch.setattr(
        driver,
        "aggregate_standardized_metadata",
        lambda **_kwargs: pytest.fail("aggregation must not run"),
    )

    with pytest.raises(RuntimeError, match="failed"):
        driver.ingest_data(settings=settings)

    assert driver._read_jsonl(settings.downloaded_data_) == original_records
    assert not (settings._downloaded.parent / "ingest_data.lock").exists()
    assert aggregate is None


def test_standardize_verification_failure_does_not_consume_manifest(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    driver.prep_storage(settings)
    record = _record(tmp_path / "source.nc")
    _write_jsonl(settings.downloaded_data_, [record])

    monkeypatch.setattr(driver, "prep_storage", lambda _settings: None)
    monkeypatch.setattr(
        driver,
        "select_data_to_manage",
        lambda _settings, _path, **_kwargs: ([record], []),
    )
    monkeypatch.setattr(
        driver,
        "check_data",
        lambda _records, _settings: (_records, 10),
    )
    monkeypatch.setattr(driver, "check_disk_capacity", lambda *_args: None)
    monkeypatch.setattr(driver, "standardize", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        driver,
        "verify_standardize",
        lambda *_args: (_ for _ in ()).throw(driver.IngestionStateError("verification failed")),
    )
    monkeypatch.setattr(
        driver,
        "consume_downloaded_records",
        lambda *_args, **_kwargs: pytest.fail("manifest consumption must not run"),
    )

    with pytest.raises(driver.IngestionStateError, match="verification failed"):
        driver.ingest_data(settings=settings)

    assert driver._read_jsonl(settings.downloaded_data_) == [record]
    assert not (settings._downloaded.parent / "ingest_data.lock").exists()


def test_aggregate_failure_retains_standardized_checkpoint(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    selected_source = _source_file(tmp_path / "selected.nc")
    queued_source = _source_file(tmp_path / "queued.nc")
    selected_record = {**_record(selected_source), "region": "west"}
    queued_record = {**_record(queued_source), "region": "east"}
    _write_jsonl(
        settings.downloaded_data_,
        [selected_record, queued_record],
    )
    request_path = settings.products_dir.parent / "data_to_manage.json"
    request_path.write_text(
        json.dumps([_request(selected_record, region="west")]),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        driver,
        "aggregate_standardized_metadata",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("aggregate failed")),
    )

    with pytest.raises(RuntimeError, match="aggregate failed"):
        driver.ingest_data(settings=settings, disk_space_multiplier=1.0)

    assert not selected_source.exists()
    assert queued_source.exists()
    assert driver._read_jsonl(settings.downloaded_data_) == [queued_record]
    assert settings.standardized_data_.read_text(encoding="utf-8").strip()
    assert list(settings._standardized.glob("*.nc"))
    assert not (settings._downloaded.parent / "ingest_data.lock").exists()


def test_small_end_to_end_driver_run(tmp_path):
    settings = _settings(tmp_path)
    source = _source_file(tmp_path / "source.nc")
    _write_jsonl(settings.downloaded_data_, [_record(source)])

    result = driver.ingest_data(
        settings=settings,
        disk_space_multiplier=1.0,
    )

    assert result["input_records"] == 1
    assert result["new_partitions"] == 2
    assert result["product_counts"] == {
        ("Source", 2): 1,
        ("Source", 4): 1,
    }
    assert not source.exists()
    assert not settings.downloaded_data_.read_text(encoding="utf-8")
    assert not settings.standardized_data_.read_text(encoding="utf-8")
    assert list(settings.products_dir.rglob("*.nc"))


def test_subset_end_to_end_preserves_unselected_download(tmp_path):
    settings = _settings(tmp_path)
    selected_source = _source_file(tmp_path / "selected.nc")
    queued_source = _source_file(tmp_path / "queued.nc")
    selected_record = {**_record(selected_source), "region": "west"}
    queued_record = {**_record(queued_source), "region": "east"}
    _write_jsonl(
        settings.downloaded_data_,
        [selected_record, queued_record],
    )
    request_path = settings.products_dir.parent / "data_to_manage.json"
    request_path.write_text(
        json.dumps([_request(selected_record, region="west")]),
        encoding="utf-8",
    )

    result = driver.ingest_data(
        settings=settings,
        disk_space_multiplier=1.0,
    )

    assert result["input_records"] == 1
    assert not selected_source.exists()
    assert queued_source.exists()
    assert driver._read_jsonl(settings.downloaded_data_) == [queued_record]
    assert request_path.is_file()
