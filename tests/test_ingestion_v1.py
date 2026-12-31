"""End-to-end coverage of the fresh v1 store with small synthetic NetCDF inputs."""

import json
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from test_ingest_data import _settings, _write_jsonl

from polaris.config import get_settings
from tests.catalog_fixtures import read_datasets, read_products, read_support
from storage.hierarchy import default_levels, product_policy, spatial_coverage_percent, values_from_statistics
from storage.ingest_data.combine_data import combine_data
from storage.ingest_data.ingest_data import (
    ingest_data,
    resume_aggregation,
    validate_existing_store,
)
from storage.ingest_data.downloaded_manifest import _read_jsonl


def settings_for(directory):
    settings = _settings(directory)
    settings.combined_dataset = dict(
        get_settings().combined_dataset,
        target_repository="test",
        target_dataset="a",
        cache_dir=directory / "cache",
    )
    settings.name_docs = {
        "test": {k: {"variables": {"v": "temp", "p": "rain"}} for k in ("a", "b", "c")}
    }
    return settings


def levels(*pairs):
    return [
        {"space": "source" if factor == 1 else f"coarsen-{factor}", "time": unit}
        for factor, unit in pairs
    ]


def batch(
    settings,
    directory,
    dates,
    fields,
    policy,
    *,
    dataset="a",
    variable="v",
    cadence="1H",
    units="K",
    lon=10,
    parameters=None,
):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "raw.nc"
    shape = (len(dates), 3, 3)
    values = np.broadcast_to(fields, shape).copy().astype(float)
    data = xr.Dataset(
        {variable: (("time", "latitude", "longitude"), values, {"units": units})},
        coords={
            "time": dates,
            "latitude": [0.0, 30.0, 60.0],
            "longitude": np.arange(3, dtype=float) + lon,
        },
    )
    data.to_netcdf(path)
    base = dict(
        repository="test",
        dataset=dataset,
        variable=variable,
        temporal_resolution=cadence,
        spatial_resolution=1,
        additional_parameters=parameters or {},
    )
    manifest = directory / "downloads.jsonl"
    _write_jsonl(manifest, [dict(base, file_paths=[str(path)])])
    request = directory / "manage.json"
    request.write_text(
        json.dumps(
            dict(
                base, levels=policy, aggregation="average" if variable == "v" else "accumulated"
            )
        )
    )
    result = ingest_data(
        settings=settings, data_to_manage=request, downloaded_manifest=manifest
    )
    assert path.is_file()
    return result


def read_product(settings, row):
    with xr.open_dataset(settings.products_dir.parent / row["relative_path"]) as ds:
        return ds.load()


def products(settings):
    return {row["partition_id"]: row for row in validate_existing_store(settings)}


def assert_same_store(left, right):
    a, b = products(left), products(right)
    assert a.keys() == b.keys()
    for key in a:
        for field in ("time_ranges", "statistics", "aggregation", "cadence", "series_id"):
            assert a[key][field] == b[key][field]
        xr.testing.assert_allclose(read_product(left, a[key]), read_product(right, b[key]))
    for settings in (left, right):
        assert len(read_products(settings)) == len(a)
    states = []
    for settings in (left, right):
        states.append(
            {row["relative_path"]: row for row in read_support(settings)}
        )
    assert states[0].keys() == states[1].keys()
    for key, row in states[0].items():
        assert row["observations"] == states[1][key]["observations"]
        xr.testing.assert_allclose(read_product(left, row), read_product(right, states[1][key]))


@pytest.mark.parametrize(
    "change",
    [
        {"levels": []},
        {"levels": levels((3, "day"))},
        {"levels": levels((1, "hour"))},
        {"levels": levels((2, "day"), (2, "day"))},
        {"levels": levels((1, "week"))},
        {"levels": [dict(space="source", time="source", years=[])]},
        {"levels": [dict(space="source", time="source", years=[2025.5])]},
        {"levels": [dict(space="source", time="source", years=["previous"])]},
        {"levels": [dict(space="coarsen-4", time="source", years=["current"])]},
        {"levels": [dict(space="coarsen-4", time="day", years=[2024])]},
        {"aggregation": "mean"},
        {"aggregation": None},
    ],
)
def test_reject_invalid_policy(change, tmp_path):
    record = dict(aggregation="average", levels=levels((1, "day")))
    with pytest.raises(ValueError):
        product_policy({**record, **change}, "3H", settings_for(tmp_path))


def test_default_retention_applies_per_month_across_batches(tmp_path, monkeypatch):
    s = settings_for(tmp_path)
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2025-01", freq="M"))
    dates = pd.date_range("2023-12-31", periods=48, freq="h")
    batch(s, tmp_path / "both", dates, 1, default_levels())
    saved = read_datasets(s)[0]["variables"]["temp"]["levels"]
    assert [r["years"] for r in saved if "years" in r] == [["rolling-year"]]
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2026-12", freq="M"))
    batch(s, tmp_path / "recent", pd.date_range("2026-12-31", periods=48, freq="h"),
          2, saved)
    # A late delivery for 2024 must not publish another native partition.
    batch(s, tmp_path / "late", pd.date_range("2024-02-01", periods=24, freq="h"), 2, saved)
    rows = list(products(s).values())
    def years(unit, factor):
        return {r["time_start"][:4] for r in rows
                if (r["temporal_resolution"], r["coarseness_factor"]) == (unit, factor)}
    assert years("Source", 1) == {"2024", "2026"}
    assert not any(r["time_start"].startswith("2024-02") and r["coarseness_factor"] == 1
                   for r in rows)
    assert years("Source", 4) == years("Day", 2) == {"2023", "2024", "2026", "2027"}
    assert not years("Day", 1)
    assert not years("Month", 1) and not years("Year", 4)
    # An explicitly unrestricted native policy must still work for historical data.
    batch(s, tmp_path / "explicit", dates[:24], 3, levels((1, "source")))
    native = [r for r in products(s).values() if r["temporal_resolution"] == "Source"
              and r["coarseness_factor"] == 1]
    assert {r["time_start"][:4] for r in native} == {"2023", "2024", "2026"}
    saved = read_datasets(s)[0]["variables"]["temp"]["levels"]
    assert [r for r in saved if r["time"] == r["space"] == "source"] == levels((1, "source"))


@pytest.mark.parametrize("variable", ["v", "p"])
def test_fresh_store_incremental_matches_one_shot_with_missing_and_padded_cells(
    tmp_path, variable
):
    policy = levels((1, "source"), (2, "source"), (2, "day"), (4, "month"))
    dates = pd.date_range("2020-01-31", periods=48, freq="h")
    values = np.arange(48 * 9, dtype=float).reshape(48, 3, 3)
    values[:5, 0, 0] = np.nan
    values[:, 2, 2] = np.nan
    one, inc = settings_for(tmp_path / "one"), settings_for(tmp_path / "inc")
    assert not one.products_dir.parent.exists()
    batch(one, tmp_path / "one", dates, values, policy, variable=variable)
    for i, section in enumerate([slice(0, 7), slice(7, 26), slice(26, None)]):
        batch(
            inc,
            tmp_path / f"part{i}",
            dates[section],
            values[section],
            policy,
            variable=variable,
        )
    assert_same_store(one, inc)
    rows = list(products(inc).values())
    assert {(r["temporal_resolution"], r["coarseness_factor"]) for r in rows} == {
        ("Source", 1),
        ("Source", 2),
        ("Day", 2),
    }
    day = next(
        r
        for r in rows
        if r["temporal_resolution"] == "Day" and r["time_start"].startswith("2020-01")
    )
    product = read_product(inc, day)
    result = values_from_statistics(product, day["aggregation"])
    assert np.isnan(result[0, 1, 1].item())
    first = values[:24, :2, :2]
    if variable == "p":
        expected = np.nansum(first)
        assert product.polaris_count[0, 0, 0] == 91
    else:
        weights = np.cos(np.deg2rad([0.0, 30.0]))[None, :, None]
        expected = np.nansum(first * weights) / np.sum(np.isfinite(first) * weights)
    assert result[0, 0, 0].item() == pytest.approx(expected)
    assert product.polaris_min[0, 0, 0] == np.nanmin(first)
    assert product.polaris_max[0, 0, 0] == np.nanmax(first)
    assert day["size_bytes"] > 0 and day["aggregation_version"] == day["schema_version"] == 1
    assert len(day["revision"]) > 0 and not day["stale"]
    saved = read_datasets(inc)[0]["variables"][day["variable"]]
    assert saved["aggregation"] == day["aggregation"] and len(saved["levels"]) == 4


def test_incomplete_day_gap_fill_and_finer_replay_preserve_daily_estimate(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-02-29 01:30", periods=8, freq="3h")
    policy = levels((1, "day"))
    result = batch(settings, tmp_path / "partial", dates.delete(3), 2, policy, cadence="3H")
    assert result["partitions"] == 0
    state = read_support(settings)[0]
    assert len(state["time_ranges"]) == 2 and state["phase_seconds"] == 5400
    batch(settings, tmp_path / "fill", dates[3:4], 2, policy, cadence="3H")
    before = products(settings)
    assert len(before) == 1
    assert (
        batch(settings, tmp_path / "repeat", dates, 2, policy, cadence="3H")["new_partitions"]
        == 0
    )
    assert before == products(settings)
    batch(settings, tmp_path / "conflict", dates[3:4], 5, policy, cadence="3H")
    assert before == products(settings)
    assert not settings.standardized_data_.read_text().strip()


def test_months_years_leap_day_and_year_boundary(tmp_path):
    one, inc = settings_for(tmp_path / "one"), settings_for(tmp_path / "inc")
    dates = pd.date_range("2019-12-31", "2021-01-01", freq="D")
    policy = levels((2, "month"), (4, "year"))
    batch(one, tmp_path / "all", dates, 2, policy, variable="p", cadence="1D")
    for i, dates_part in enumerate((dates[:59], dates[59:200], dates[200:])):
        batch(inc, tmp_path / str(i), dates_part, 2, policy, variable="p", cadence="1D")
    assert_same_store(one, inc)
    year = next(r for r in products(one).values() if r["temporal_resolution"] == "Year")
    assert read_product(one, year).polaris_sum.item() == 366 * 9 * 2


def test_batch_failure_does_not_publish_earlier_products(tmp_path):
    settings = settings_for(tmp_path)
    before = pd.date_range("2020-02-01", periods=24, freq="h")
    policy = levels((1, "source"), (2, "day"))
    batch(settings, tmp_path / "initial", before, 2, policy)
    snapshot = products(settings)
    with patch(
        "storage.ingest_data.incremental.publish_calendar",
        side_effect=RuntimeError("interrupted"),
    ):
        with pytest.raises(RuntimeError, match="interrupted"):
            batch(settings, tmp_path / "later", before + pd.Timedelta(days=1), 3, policy)
    assert products(settings) == snapshot
    assert len(read_support(settings)[0]["observations"]) == 24
    assert read_product(settings, next(iter(snapshot.values()))).sizes["timestamp"] in (1, 24)
    assert resume_aggregation(settings=settings)["partitions"] == 2
    assert len(read_support(settings)[0]["observations"]) == 48
    assert {
        read_product(settings, r).sizes["timestamp"] for r in products(settings).values()
    } == {2, 48}


@pytest.mark.parametrize("variable", ["v", "p"])
def test_automatic_combination_reuses_days_and_rebuilds_only_changed_inputs(tmp_path, variable):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=48, freq="h")
    policy = levels((4, "year"))
    batch(settings, tmp_path / "a", dates, 2, policy, variable=variable)
    field = np.full((48, 3, 3), 4.0)
    field[:7, 0, 0] = np.nan
    result = batch(settings, tmp_path / "b", dates, field, policy, dataset="b", variable=variable)
    assert result["combined_partitions"] == 1
    rows = list(products(settings).values())
    assert len(rows) == 1
    product = read_product(settings, rows[0])
    factor = 24 if variable == "p" else 1
    values = values_from_statistics(product, rows[0]["aggregation"])
    assert values[0, 1, 1].item() == pytest.approx(3 * factor)
    assert np.isnan(values[0, 0, 0].item())
    assert product.source_count[0, 0, 0] == 1
    assert product.source_count[1, 0, 0] == 2
    from storage.ingest_data import combine_data as module

    with patch.object(module, "_combine_day", wraps=module._combine_day) as compute:
        assert combine_data(settings=settings) == []
        assert not compute.called
        batch(settings, tmp_path / "c", dates[:24], 6, policy, dataset="c", variable=variable)
        revised = list(products(settings).values())
        assert combine_data(settings=settings) == []
        assert compute.call_count == 1
    result = read_product(settings, revised[0])
    assert not revised[0]["stale"]
    np.testing.assert_allclose(
        values_from_statistics(result, revised[0]["aggregation"])[:, 1, 1],
        [4 * factor, 3 * factor],
    )
    assert result.source_count[:, 1, 1].values.tolist() == [3, 2]
    settings.combined_dataset["weights"] = {"test/a": 2.0}
    assert combine_data(settings=settings)
    assert combine_data(settings=settings) == []


def test_combination_refuses_incompatible_units(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    batch(settings, tmp_path / "a", dates, 1, levels((2, "day")))
    with pytest.raises(ValueError, match="units") as caught:
        batch(settings, tmp_path / "b", dates, 1, levels((2, "day")), dataset="b", units="C")
    assert "Source ingestion succeeded" in caught.value.__notes__[0]
    assert not settings.standardized_data_.read_text().strip()
    with pytest.raises(ValueError, match="units"):
        combine_data(settings=settings)
    assert len(products(settings)) == 2


def test_compatible_variables_share_variant_and_distinct_heights_do_not_combine(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    for variable in ("v", "p"):
        batch(settings, tmp_path / variable, dates, 2, levels((1, "day")), variable=variable)
    catalog = read_datasets(settings)
    assert len(catalog) == 1 and set(catalog[0]["variables"]) == {"temp", "rain"}
    batch(
        settings,
        tmp_path / "b",
        dates,
        3,
        levels((1, "day")),
        dataset="b",
        parameters={"height": "15m"},
    )
    assert combine_data(settings=settings) == []


@pytest.mark.parametrize("variable,method", [("v", "bilinear"), ("p", "conservative")])
def test_remapping_method_and_distinct_spatial_coverage(tmp_path, variable, method):
    settings = settings_for(tmp_path)
    settings.combined_dataset["enabled"] = False
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    for name, lon in (("a", 10), ("b", 11)):
        batch(
            settings,
            tmp_path / name,
            dates,
            2,
            levels((1, "day")),
            variable=variable,
            dataset=name,
            lon=lon,
        )

    def shifted(values, source, target, cache, operation):
        assert operation == method
        return values.shift(x=1)

    settings.combined_dataset["enabled"] = True
    output = combine_data(settings=settings, regrid=shifted)
    product = read_product(settings, output[0])
    assert output[0]["grid_x_start"] == 1
    assert product.source_count[0, 0].values.tolist() == [2, 2]
    assert (spatial_coverage_percent(product, output[0]) == 100).all()
    assert not combine_data(
        settings=settings, regrid=lambda *args: pytest.fail("already processed")
    )


def test_canonical_windows_accept_unaligned_crops_but_require_matching_coordinates(tmp_path):
    from storage.ingest_data.incremental import grid_window

    settings = settings_for(tmp_path)
    template = xr.Dataset(
        coords={"latitude": ("y", np.arange(6.0)), "longitude": ("x", np.arange(6.0))}
    )
    template.to_netcdf(tmp_path / "grid.nc")
    info = dict(grid_template=str(tmp_path / "grid.nc"), levels=levels((2, "day")))
    tile = template.isel(y=slice(2, 4), x=slice(4, 6))
    grid_window(tile, info, settings)
    assert (info["grid_y_start"], info["grid_x_start"]) == (2, 4)
    tile = template.isel(y=slice(1, 3))
    grid_window(tile, info, settings)
    assert info["grid_y_start"] == 1
    with pytest.raises(ValueError, match="does not match"):
        grid_window(tile.assign_coords(latitude=tile.latitude + 0.1), info, settings)


def test_one_batch_multiple_records_and_later_queue_reuses_saved_policy(tmp_path):
    settings = settings_for(tmp_path)
    directory = tmp_path / "local"
    directory.mkdir()
    paths = []
    for i in range(3):
        path = directory / f"{i}.nc"
        dates = pd.date_range("2020-02-29", periods=48, freq="h")
        part = [dates[:12], dates[12:24], dates[24:]][i]
        xr.Dataset(
            {
                "p": (
                    ("time", "latitude", "longitude"),
                    np.ones((len(part), 2, 2)),
                    {"units": "mm"},
                )
            },
            coords={"time": part, "latitude": [0.0, 1.0], "longitude": [10.0, 11.0]},
        ).to_netcdf(path)
        paths.append(str(path))
    base = dict(
        repository="test",
        dataset="a",
        variable="p",
        temporal_resolution="1H",
        spatial_resolution=1,
        additional_parameters={},
    )
    manifest = directory / "batch.jsonl"
    _write_jsonl(manifest, [dict(base, file_paths=[path]) for path in paths[:2]])
    request = directory / "policy.json"
    request.write_text(
        json.dumps(dict(base, aggregation="accumulated", levels=levels((2, "day"))))
    )
    assert (
        ingest_data(settings=settings, downloaded_manifest=manifest, data_to_manage=request)[
            "new_partitions"
        ]
        == 1
    )
    _write_jsonl(
        settings.downloaded_data_, [dict(base, file_paths=paths[2:], keep_source=True)]
    )
    assert ingest_data(settings=settings)["input_records"] == 1
    rows = list(products(settings).values())
    assert len(rows) == 2
    for row in rows:
        assert read_product(settings, row).polaris_sum.item() == 96


def test_failed_index_publish_restores_replaced_files(tmp_path, monkeypatch):
    from pathlib import Path

    from storage.catalog_store import open_catalog
    from storage.ingest_data.publication import staged_store, store_path

    settings = settings_for(tmp_path)
    batch(settings, tmp_path / "a", pd.date_range("2020-01-01", periods=2, freq="h"),
          2, levels((1, "source")))
    row, = read_products(settings)
    path = settings.products_dir.parent / row["relative_path"]
    original = path.read_bytes()
    old_index = settings.catalog_db.read_bytes()
    replace = Path.replace

    def fail_index_publish(source, target):
        if target == settings.catalog_db:
            raise OSError("index error")
        return replace(source, target)

    with pytest.raises(OSError, match="index error"):
        with staged_store(settings) as stage:
            target = store_path(stage, row["relative_path"])
            temp = target.with_suffix(".tmp")
            temp.write_bytes(b"new")
            temp.replace(target)
            with open_catalog(stage, write=True) as catalog:
                catalog.save_product(dict(row, size_bytes=3))
            monkeypatch.setattr(Path, "replace", fail_index_publish)
    assert path.read_bytes() == original
    assert settings.catalog_db.read_bytes() == old_index


def test_mixed_units_rejected_before_concatenation_or_consumption(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-02-01", periods=24, freq="h")
    files = []
    for i, (units, value) in enumerate([("K", 280), ("C", 20)]):
        path = tmp_path / f"{i}.nc"
        xr.Dataset(
            {"v": (("time", "latitude", "longitude"), np.full((12, 2, 2), value),
                   {"units": units})},
            coords={"time": dates[i*12:i*12+12], "latitude": [0., 1.], "longitude": [0., 1.]},
        ).to_netcdf(path)
        files.append(str(path))
    record = dict(repository="test", dataset="a", variable="v", temporal_resolution="1H",
                  spatial_resolution=1, additional_parameters={}, aggregation="average",
                  levels=levels((1, "day")))
    for records in [[dict(record, file_paths=files)],
                    [dict(record, file_paths=[f]) for f in files]]:
        _write_jsonl(settings.downloaded_data_, records)
        with pytest.raises(ValueError, match="units"):
            ingest_data(settings=settings)
        assert _read_jsonl(settings.downloaded_data_) == records
        assert not _read_jsonl(settings.standardized_data_)
        assert not products(settings)


def test_sparse_continuation_uses_existing_cadence_and_phase(tmp_path):
    inc, one = settings_for(tmp_path / "inc"), settings_for(tmp_path / "one")
    dates = pd.date_range("2020-02-01", periods=24, freq="h")
    policy = levels((1, "hour"), (1, "day"))
    batch(one, tmp_path / "full", dates, 2, policy)
    batch(inc, tmp_path / "partial", dates.delete([1, 4]), 2, policy)
    batch(inc, tmp_path / "fill", dates[[1, 4]], 2, policy)
    assert_same_store(inc, one)
    with pytest.raises(ValueError, match="alignment"):
        batch(inc, tmp_path / "off", dates[:1] + pd.Timedelta(minutes=30), 2, policy)
    assert not _read_jsonl(inc.standardized_data_)


def test_daily_totals_use_utc_timestamp_labels_across_year_boundary(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-12-31", periods=48, freq="h")
    fields = np.zeros((48, 1, 1))
    fields[[0, 23, 24, 47], 0, 0] = [1, 2, 4, 8]
    batch(settings, tmp_path / "raw", dates, fields, levels((1, "day")), variable="p")
    rows = sorted(products(settings).values(), key=lambda r: r["time_start"])
    assert [read_product(settings, r).polaris_sum[0, 0, 0].item() for r in rows] == [3, 12]
    assert read_product(settings, rows[0]).attrs["day_definition"] == (
        "UTC timestamp labels [00:00, next 00:00)"
    )


def test_replay_adds_hour_without_double_counting_or_claiming_undownloaded_hours(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=48, freq="h")
    daily, hourly = levels((1, "day")), levels((1, "hour"))
    batch(settings, tmp_path / "daily", dates, 2, daily, variable="p")
    batch(settings, tmp_path / "hour", dates[:12], 2, hourly, variable="p")
    rows = {r["temporal_resolution"]: r for r in products(settings).values()}
    assert set(rows) == {"Source", "Day"}
    assert read_product(settings, rows["Source"]).sizes["timestamp"] == 12
    assert read_product(settings, rows["Day"]).polaris_sum[:, 0, 0].values.tolist() == [48, 48]
    policy = read_datasets(settings)[0]["variables"]["rain"]
    assert policy["levels"] == daily + levels((1, "source"))
    assert read_support(settings)[0]["levels"] == daily + levels((1, "source"))
    batch(settings, tmp_path / "rest", dates[10:], 2, daily, variable="p")
    assert batch(settings, tmp_path / "again", dates, 2, daily, variable="p")["new_partitions"] == 0
    assert read_product(settings, rows["Source"]).sizes["timestamp"] == 48
    assert read_product(settings, rows["Day"]).polaris_count.max() == 24


def test_combination_checks_acquired_timestamps_before_scientific_validity(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    policy = levels((1, "year"))
    for name in ("b", "a"):
        batch(settings, tmp_path / name, dates[:1], 2, policy, dataset=name)
    assert not products(settings)
    assert not combine_data(settings=settings)
    for name in ("a", "b"):
        batch(settings, tmp_path / f"more-{name}", dates[1:17], np.nan, policy, dataset=name)
    assert not products(settings)
    for name in ("a", "b"):
        batch(settings, tmp_path / f"last-{name}", dates[17:18], np.nan, policy, dataset=name)
    product = read_product(settings, next(iter(products(settings).values())))
    assert "polaris_covered_count" not in product
    assert (product.source_count == 0).all()
    assert values_from_statistics(product, "average").isnull().all()
    settings.combined_dataset["minimum_daily_coverage"] = 1
    assert batch(settings, tmp_path / "retry", dates[:1], 2, policy)["partitions"] == 0
    assert not products(settings)
    assert all(not r.get("combined") for r in read_support(settings))
    settings.combined_dataset["minimum_daily_coverage"] = 0.75
    assert len(combine_data(settings=settings)) == 1


def test_invalidation_when_disabled_and_automatic_retry_after_resume(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    policy = levels((1, "year"))
    for name in ("a", "b"):
        batch(settings, tmp_path / name, dates, 2, policy, dataset=name)
    settings.combined_dataset["enabled"] = False
    batch(settings, tmp_path / "c", dates, 8, policy, dataset="c")
    assert next(iter(products(settings).values()))["stale"]
    settings.combined_dataset["enabled"] = True
    with patch("storage.ingest_data.incremental.publish_calendar", side_effect=RuntimeError("stop")):
        with pytest.raises(RuntimeError, match="stop"):
            batch(settings, tmp_path / "more", dates + pd.Timedelta(days=1), 2, policy)
    assert resume_aggregation(settings=settings)["combined_partitions"] == 1
    row = next(iter(products(settings).values()))
    assert not row["stale"]
    np.testing.assert_allclose(values_from_statistics(read_product(settings, row), "average"), 4)


def test_three_hour_combination_checks_each_cell_against_coverage_threshold(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=8, freq="3h")
    policy = levels((4, "year"))
    batch(settings, tmp_path / "a", dates, 1, policy, cadence="3H")
    values = np.full((8, 3, 3), 5.0)
    values[:2, 0, 0] = np.nan
    values[:3, 1, 1] = np.nan
    batch(settings, tmp_path / "b", dates, values, policy, cadence="3H", dataset="b")
    row = next(iter(products(settings).values()))
    combined = read_product(settings, row)
    result = values_from_statistics(combined, row["aggregation"])
    assert result[0, 0, 0].item() == pytest.approx(3)
    assert np.isnan(result[0, 1, 1].item())
    assert combined.source_count[0, 0, 0] == 2
    assert combined.source_count[0, 1, 1] == 1


def test_edge_coverage_counts_only_real_positions_and_ignores_latitude_weights(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    batch(settings, tmp_path / "a", dates, np.nan, levels((2, "day")))
    row = next(iter(products(settings).values()))
    product = read_product(settings, row)
    assert "polaris_covered_count" not in product
    assert (spatial_coverage_percent(product, row) == 100).all()
    assert values_from_statistics(product, "average").isnull().all()
    product["polaris_covered_count"] = (("timestamp", "y", "x"), [[[3, 1], [0, 1]]])
    np.testing.assert_array_equal(spatial_coverage_percent(product, row)[0], [[75, 50], [0, 100]])


@pytest.mark.parametrize("month, expected", [
    ("2027-01", {"2026-01", "2026-02"}),
    ("2027-02", {"2026-02"}),
])
def test_native_rolling_cutoff_preserves_coarse_products(tmp_path, monkeypatch, month, expected):
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period(month, freq="M"))
    settings = settings_for(tmp_path)
    dates = pd.date_range("2026-01-31", periods=48, freq="h")
    batch(settings, tmp_path / "cutoff", dates, 1, default_levels())
    rows = list(products(settings).values())

    def months(factor):
        return {r["time_start"][:7] for r in rows if r["temporal_resolution"] == "Source"
                and r["coarseness_factor"] == factor}

    assert months(1) == expected
    assert months(4) == {"2026-01", "2026-02"}
