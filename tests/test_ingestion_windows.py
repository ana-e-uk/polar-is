"""Crop ownership, replay and exact coverage across bucket boundaries."""

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from test_ingest_data import _write_jsonl
from test_ingestion_v1 import levels, products, read_product, settings_for

from storage.hierarchy import spatial_coverage_percent
from storage.ingest_data.incremental import support_index
from storage.ingest_data.ingest_data import ingest_data
from storage.ingest_data.product_partitions import _read_jsonl


def crop(tmp_path, tag, bounds, dates, *, policy=None, delta=0, dataset="a"):
    template = tmp_path / "template.nc"
    if not template.exists():
        xr.Dataset(coords={"latitude": ("y", np.arange(8.)),
                           "longitude": ("x", np.arange(56., 68.))}).to_netcdf(template)
    y, x, bottom, right = bounds
    path = tmp_path / f"{tag}.nc"
    data = np.arange(96.).reshape(8, 12)[y:bottom, x:right] + delta
    xr.Dataset(
        {"p": (("time", "latitude", "longitude"), np.stack([data] * len(dates)), {"units": "mm"})},
        coords={"time": dates, "latitude": np.arange(y, bottom, dtype=float),
                "longitude": np.arange(x, right, dtype=float) + 56},
    ).to_netcdf(path)
    return dict(repository="test", dataset=dataset, variable="p", temporal_resolution="1H",
                spatial_resolution=1, additional_parameters={}, file_paths=[str(path)],
                grid_template=str(template), aggregation="accumulated",
                levels=policy or levels((1, "hour"), (2, "day")))


def ingest(settings, tmp_path, *records):
    manifest = tmp_path / "batch.jsonl"
    _write_jsonl(manifest, records)
    return ingest_data(settings=settings, downloaded_manifest=manifest)


def mosaic(settings, level, date):
    factor = 2 if level == "Day" else 1
    result = np.full((8 // factor, 12 // factor), np.nan)
    for row in products(settings).values():
        if row["temporal_resolution"] != level:
            continue
        assert not row["grid_x_start"] < 4 < row["grid_x_stop"]
        ds = read_product(settings, row)
        if date not in ds.get_index("timestamp"):
            continue
        y = slice(row["grid_y_start"] // factor, row["grid_y_stop"] // factor)
        x = slice(row["grid_x_start"] // factor, row["grid_x_stop"] // factor)
        assert np.isnan(result[y, x]).all(), "duplicate owner"
        available = spatial_coverage_percent(ds, row).sel(timestamp=date) > 0
        result[y, x] = ds["polaris_sum" if factor == 2 else "rain"].sel(timestamp=date).where(
            available
        )
    return result


@pytest.mark.parametrize("single_batch", [True, False])
def test_shifted_windows_with_shared_samples_and_new_dates(tmp_path, single_batch):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-31", periods=48, freq="h")
    first = crop(tmp_path, "first", (0, 0, 6, 10), dates[:24])
    second = crop(tmp_path, "second", (2, 2, 8, 12), dates[12:])
    if single_batch:
        ingest(settings, tmp_path, first, second)
    else:
        ingest(settings, tmp_path, first)
        ingest(settings, tmp_path, second)
    native = np.arange(96.).reshape(8, 12)
    a, b = np.full_like(native, np.nan), np.full_like(native, np.nan)
    a[:6, :10] = native[:6, :10]
    b[2:, 2:] = native[2:, 2:]
    np.testing.assert_allclose(mosaic(settings, "Source", dates[0]), a)
    np.testing.assert_allclose(mosaic(settings, "Source", dates[12]), np.fmax(a, b))
    np.testing.assert_allclose(mosaic(settings, "Source", dates[24]), b)
    for date, field in [(dates[0], a), (dates[24], b)]:
        expected = field.reshape(4, 2, 6, 2).sum(axis=(1, 3)) * 24
        np.testing.assert_allclose(mosaic(settings, "Day", date), expected)
    assert ingest(settings, tmp_path, first, second)["new_partitions"] == 0
    for row in _read_jsonl(support_index(settings)):
        assert len(row["observations"]) <= 24
        assert "block_path" not in row


def test_partial_overlap_adds_new_cells_without_replacing_estimates(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-02-01", periods=24, freq="h")
    policy = levels((2, "day"))
    first = crop(tmp_path, "first", (0, 0, 8, 10), dates, policy=policy)
    ingest(settings, tmp_path, first)
    before = products(settings)
    changed = crop(tmp_path, "changed", (2, 2, 6, 12), dates, policy=policy, delta=1)
    ingest(settings, tmp_path, changed)
    after = products(settings)
    assert after.keys() == before.keys()
    left = next(k for k, r in before.items() if r["grid_x_start"] == 0)
    assert after[left] == before[left]
    native = np.arange(96.).reshape(8, 12)
    native[:, 10:] = np.nan
    native[2:6, 10:] = np.arange(96.).reshape(8, 12)[2:6, 10:] + 1
    expected = native.reshape(4, 2, 6, 2).sum(axis=(1, 3)) * 24
    np.testing.assert_allclose(mosaic(settings, "Day", dates[0]), expected)
    assert not list(settings.products_dir.parent.rglob("*.npy"))
    for row in _read_jsonl(support_index(settings)):
        assert isinstance(row["observations"], list)
        assert "pending_time" not in read_product(settings, row).dims


def test_combined_coverage_excludes_partial_tiles_and_untouched_bucket_cells(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-02-01", periods=24, freq="h")
    policy = levels((2, "year"))
    a = crop(tmp_path, "a", (0, 0, 4, 6), dates, policy=policy)
    b = crop(tmp_path, "b", (0, 2, 4, 8), dates, policy=policy, dataset="b")
    c = crop(tmp_path, "c", (0, 8, 4, 12), dates[:1], policy=policy, dataset="b")
    ingest(settings, tmp_path, a, b, c)
    actual = np.zeros((8, 12))
    covered = np.zeros_like(actual)
    for row in products(settings).values():
        product = read_product(settings, row)
        y = slice(row["grid_y_start"], row["grid_y_stop"])
        x = slice(row["grid_x_start"], row["grid_x_stop"])
        actual[y, x] = product.source_count[0]
        covered[y, x] = spatial_coverage_percent(product, row)[0]
    expected = np.zeros((8, 12))
    expected[:4, 2:6] = 1
    np.testing.assert_array_equal(covered, expected * 100)
    expected[:4, 2:6] = 2
    np.testing.assert_array_equal(actual, expected)


def test_new_spatial_level_uses_original_indices_after_unaligned_crop(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    first = crop(tmp_path, "first", (1, 1, 8, 6), dates, policy=levels((2, "day")))
    ingest(settings, tmp_path, first)
    before = products(settings)
    full = crop(tmp_path, "full", (0, 0, 8, 12), dates, policy=levels((4, "day")))
    ingest(settings, tmp_path, full)
    after = products(settings)
    assert before.keys() <= after.keys()
    rows = sorted((r for r in after.values() if r["coarseness_factor"] == 4),
                  key=lambda r: r["grid_x_start"])
    assert [(r["grid_x_start"], r["grid_x_stop"]) for r in rows] == [(0, 4), (4, 12)]
    fields = [read_product(settings, r) for r in rows]
    assert all("polaris_covered_count" not in f for f in fields)
    actual = np.concatenate([f.polaris_sum[0] for f in fields], axis=1)
    np.testing.assert_array_equal(actual, np.arange(96.).reshape(2, 4, 3, 4).sum((1, 3)) * 24)
    left = next(r for r in after.values() if r["grid_x_start"] == 0 and r["coarseness_factor"] == 2)
    assert spatial_coverage_percent(read_product(settings, left), left)[0, 0, 0] == 100


def test_first_batch_infers_cadence_and_levels_across_shards(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    bounds = (0, 0, 4, 4)
    sparse = crop(tmp_path, "sparse", bounds, dates[[1, 4]], policy=levels((2, "day")))
    rest = crop(tmp_path, "rest", bounds, dates.delete([1, 4]), policy=levels((1, "hour")))
    ingest(settings, tmp_path, sparse, rest)
    rows = {r["temporal_resolution"]: r for r in products(settings).values()}
    assert set(rows) == {"Source", "Day"}
    assert read_product(settings, rows["Source"]).sizes["timestamp"] == 24
    assert read_product(settings, rows["Day"]).polaris_count.min() == 96


def test_partial_cells_use_global_source_positions_and_distinct_acquisitions(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    policy = levels((2, "day"), (4, "day"))
    first = crop(tmp_path, "first", (1, 1, 4, 3), dates, policy=policy)
    # The second crop replaces one position and supplies two new ones, one NaN.
    second = crop(tmp_path, "second", (2, 2, 3, 4), dates, policy=policy, delta=100)
    missing = crop(tmp_path, "missing", (3, 3, 4, 4), dates, policy=policy, delta=np.nan)
    ingest(settings, tmp_path, first, second, missing)
    rows = {r["coarseness_factor"]: r for r in products(settings).values()}
    fine = read_product(settings, rows[2])
    assert fine.polaris_covered_count.dtype == np.uint8
    assert fine.polaris_count[0, 1, 1] == 72
    np.testing.assert_array_equal(spatial_coverage_percent(fine, rows[2])[0], [[25, 25], [50, 100]])
    expected = np.array([[13, 14], [25 + 37, 126 + 127 + 38]]) * 24
    np.testing.assert_array_equal(fine.polaris_sum[0], expected)
    coarse = read_product(settings, rows[4])
    assert coarse.polaris_sum.item() == expected.sum()
    assert spatial_coverage_percent(coarse, rows[4]).item() == 50

    # Promote incomplete estimates, preserving the previously complete cell.
    full = crop(tmp_path, "full", (0, 0, 4, 4), dates, policy=levels((1, "hour")), delta=9)
    ingest(settings, tmp_path, full)
    for row in rows.values():
        new = products(settings)[row["partition_id"]]
        product = read_product(settings, new)
        assert (spatial_coverage_percent(product, new) == 100).all()
        if row["coarseness_factor"] == 2:
            assert product.polaris_sum[0, 1, 1].item() == expected[1, 1]
        else:
            replacement = np.arange(96.).reshape(8, 12)[:4, :4] + 9
            assert product.polaris_sum.item() == replacement.sum() * 24


def test_newest_native_values_include_nan_without_changing_coarser_cells(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    policy = levels((1, "hour"), (2, "hour"), (1, "day"))
    first = crop(tmp_path, "first", (0, 0, 4, 4), dates, policy=policy)
    ingest(settings, tmp_path, first)
    before = products(settings)
    patch = crop(tmp_path, "replacement", (1, 1, 3, 3), dates[1:3], policy=policy, delta=100)
    missing = crop(tmp_path, "nan", (2, 2, 3, 3), dates[1:2], policy=policy, delta=np.nan)
    ingest(settings, tmp_path, patch, missing)
    after = products(settings)
    assert after.keys() == before.keys()
    changed = [row for key, row in after.items() if row != before[key]]
    assert len(changed) == 1
    assert changed[0]["temporal_resolution"] == "Source"
    assert changed[0]["coarseness_factor"] == 1
    data = read_product(settings, changed[0])
    assert "polaris_covered_count" not in data
    expected = np.broadcast_to(np.arange(96.).reshape(8, 12)[:4, :4], (24, 4, 4)).copy()
    expected[1:3, 1:3, 1:3] += 100
    expected[1, 2, 2] = np.nan
    np.testing.assert_allclose(data.rain, expected)
    assert ingest(settings, tmp_path, patch, missing)["new_partitions"] == 0


def test_pending_hours_require_per_cell_completion_and_keep_latest_overlap(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    policy = levels((1, "day"))
    a = crop(tmp_path, "a", (0, 0, 2, 1), dates[:12], policy=policy)
    b = crop(tmp_path, "b", (0, 1, 2, 2), dates[12:], policy=policy)
    ingest(settings, tmp_path, a, b)
    assert not products(settings)
    left = crop(tmp_path, "left", (0, 0, 2, 1), dates[11:], policy=policy, delta=1)
    ingest(settings, tmp_path, left)
    row = next(iter(products(settings).values()))
    assert row["grid_x_stop"] == 1
    assert read_product(settings, row).polaris_sum[0, 0, 0] == 13
    right = crop(tmp_path, "right", (0, 1, 2, 2), dates[:12], policy=policy)
    ingest(settings, tmp_path, right)
    product = read_product(settings, products(settings)[row["partition_id"]])
    np.testing.assert_allclose(product.polaris_sum[0], [[13, 24], [301, 312]])
    assert (product.polaris_count == 24).all()
    support = read_product(settings, _read_jsonl(support_index(settings))[0])
    assert "pending_time" not in support.dims


def test_finer_downloads_do_not_recombine_or_split_existing_days(tmp_path, monkeypatch):
    from storage.ingest_data import combine_data as combine

    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=48, freq="h")
    for dataset in ("a", "b"):
        record = crop(tmp_path, dataset, (0, 0, 8, 12), dates,
                      policy=levels((1, "day"), (4, "day")), dataset=dataset)
        ingest(settings, tmp_path, record)
    before = products(settings)
    support = [r for r in _read_jsonl(support_index(settings)) if r.get("combined")]
    assert support
    monkeypatch.setattr(combine, "_combine_day", lambda *args: pytest.fail("recombined"))
    for i in (0, 1):
        fine = crop(tmp_path, f"hourly{i}", (1, 3, 4, 6), dates[i*24:(i+1)*24],
                    policy=levels((1, "hour")), delta=19)
        ingest(settings, tmp_path, fine)
    after = products(settings)
    assert {k: after[k] for k in before} == before
    assert [r for r in _read_jsonl(support_index(settings)) if r.get("combined")] == support
    hourly = [r for k, r in after.items() if k not in before]
    assert len(hourly) == 2
    assert all(r["temporal_resolution"] == "Source" for r in hourly)
    assert all(read_product(settings, r).sizes["timestamp"] == 48 for r in hourly)


def test_day_peer_replacement_refreshes_only_its_combined_day(tmp_path, monkeypatch):
    from storage.ingest_data import combine_data as combine

    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=2, freq="D")
    policy = levels((1, "day"), (2, "day"))
    for dataset in ("a", "b"):
        record = crop(tmp_path, dataset, (0, 0, 4, 4), dates, policy=policy, dataset=dataset)
        ingest(settings, tmp_path, dict(record, temporal_resolution="1D"))
    before = products(settings)
    calls = []
    original = combine._combine_day

    def track(inputs, day, *args):
        calls.append(day)
        return original(inputs, day, *args)

    monkeypatch.setattr(combine, "_combine_day", track)
    patch = crop(tmp_path, "patch", (1, 1, 2, 2), dates[:1], policy=policy, delta=10)
    ingest(settings, tmp_path, dict(patch, temporal_resolution="1D"))
    assert calls == ["2020-01-01"]
    after = products(settings)
    assert after.keys() == before.keys()
    changed = [read_product(settings, r) for k, r in after.items() if before[k] != r]
    assert len(changed) == 2
    for data in changed:
        offset = 5 if "source_count" in data else 10
        expected = np.broadcast_to(np.arange(96.).reshape(8, 12)[:4, :4], (2, 4, 4)).copy()
        expected[0, 1, 1] += offset
        np.testing.assert_array_equal(data.polaris_sum if "source_count" in data else data.rain,
                                      expected)


def test_new_spatial_hour_level_includes_previously_retained_neighbors(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=2, freq="h")
    first = crop(tmp_path, "left", (0, 0, 2, 1), dates, policy=levels((1, "hour")))
    second = crop(tmp_path, "right", (0, 1, 2, 2), dates, policy=levels((2, "hour")))
    ingest(settings, tmp_path, first)
    ingest(settings, tmp_path, second)
    row = next(r for r in products(settings).values() if r["coarseness_factor"] == 2)
    product = read_product(settings, row)
    np.testing.assert_array_equal(product.polaris_sum[:, 0, 0], [26, 26])
    assert "polaris_covered_count" not in product


def test_month_requires_a_complete_time_sequence_per_native_position(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=31, freq="D")
    policy = levels((2, "month"))
    a = crop(tmp_path, "a", (0, 0, 2, 1), dates[:15], policy=policy)
    b = crop(tmp_path, "b", (0, 1, 2, 2), dates[15:], policy=policy)
    ingest(settings, tmp_path, *(dict(r, temporal_resolution="1D") for r in (a, b)))
    assert not products(settings)
    c = crop(tmp_path, "c", (0, 0, 2, 1), dates[15:], policy=policy)
    ingest(settings, tmp_path, dict(c, temporal_resolution="1D"))
    row = next(iter(products(settings).values()))
    product = read_product(settings, row)
    assert spatial_coverage_percent(product, row).item() == 50
    assert product.polaris_count.item() == 62
    assert product.polaris_sum.item() == 31 * 12


def test_preflight_rejects_changed_source_grid_before_consumption(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    first = crop(tmp_path, "first", (0, 0, 4, 4), dates)
    ingest(settings, tmp_path, first)
    before = products(settings)
    next_crop = crop(tmp_path, "wrong-grid", (0, 0, 4, 4), dates)
    del next_crop["grid_template"]
    _write_jsonl(settings.downloaded_data_, [next_crop])
    with pytest.raises(ValueError, match="Inconsistent canonical grid"):
        ingest_data(settings=settings)
    assert _read_jsonl(settings.downloaded_data_) == [next_crop]
    assert not _read_jsonl(settings.standardized_data_)
    assert products(settings) == before
