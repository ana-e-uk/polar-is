"""Crop ownership, replay and exact coverage across bucket boundaries."""

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from test_ingest_data import _write_jsonl
from test_ingestion_v1 import levels, products, read_product, settings_for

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
        result[y, x] = ds["polaris_sum" if factor == 2 else "rain"].sel(timestamp=date)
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
    np.testing.assert_allclose(mosaic(settings, "Hour", dates[0]), a)
    np.testing.assert_allclose(mosaic(settings, "Hour", dates[12]), np.fmax(a, b))
    np.testing.assert_allclose(mosaic(settings, "Hour", dates[24]), b)
    for date, field in [(dates[0], a), (dates[24], b)]:
        expected = field.reshape(4, 2, 6, 2).sum(axis=(1, 3)) * 24
        np.testing.assert_allclose(mosaic(settings, "Day", date), expected)
    assert ingest(settings, tmp_path, first, second)["new_partitions"] == 0
    for row in _read_jsonl(support_index(settings)):
        assert len(row["observations"]) <= 24
        assert "block_path" not in row


def test_conflicting_partial_overlap_rolls_back_splits_without_native_products(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-02-01", periods=24, freq="h")
    policy = levels((2, "day"))
    first = crop(tmp_path, "first", (0, 0, 8, 10), dates, policy=policy)
    ingest(settings, tmp_path, first)
    before = products(settings)
    support = _read_jsonl(support_index(settings))
    changed = crop(tmp_path, "changed", (2, 2, 6, 12), dates, policy=policy, delta=1)
    with pytest.raises(ValueError, match="Conflicting observation"):
        ingest(settings, tmp_path, changed)
    assert products(settings) == before
    assert _read_jsonl(support_index(settings)) == support
    for row in before.values():
        assert read_product(settings, row).polaris_count.min() == 96


def test_combined_coverage_excludes_partial_tiles_and_untouched_bucket_cells(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-02-01", periods=24, freq="h")
    policy = levels((2, "year"))
    a = crop(tmp_path, "a", (0, 0, 4, 6), dates, policy=policy)
    b = crop(tmp_path, "b", (0, 2, 4, 8), dates, policy=policy, dataset="b")
    c = crop(tmp_path, "c", (0, 8, 4, 12), dates[:1], policy=policy, dataset="b")
    ingest(settings, tmp_path, a, b, c)
    product = read_product(settings, next(iter(products(settings).values())))
    expected = np.zeros((8, 12))
    expected[:4, :8] = 1
    np.testing.assert_array_equal(product.polaris_covered[0], expected)
    expected[:4, 2:6] = 2
    np.testing.assert_array_equal(product.source_count[0], expected)


def test_new_spatial_level_cannot_publish_two_fragments_of_one_cell(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    first = crop(tmp_path, "first", (0, 0, 8, 6), dates, policy=levels((2, "day")))
    ingest(settings, tmp_path, first)
    before = products(settings)
    full = crop(tmp_path, "full", (0, 0, 8, 12), dates, policy=levels((4, "day")))
    with pytest.raises(ValueError, match="not aligned"):
        ingest(settings, tmp_path, full)
    assert products(settings) == before
    assert not _read_jsonl(settings.standardized_data_)


def test_first_batch_infers_cadence_and_levels_across_shards(tmp_path):
    settings = settings_for(tmp_path)
    dates = pd.date_range("2020-01-01", periods=24, freq="h")
    bounds = (0, 0, 4, 4)
    sparse = crop(tmp_path, "sparse", bounds, dates[[1, 4]], policy=levels((2, "day")))
    rest = crop(tmp_path, "rest", bounds, dates.delete([1, 4]), policy=levels((1, "hour")))
    ingest(settings, tmp_path, sparse, rest)
    rows = {r["temporal_resolution"]: r for r in products(settings).values()}
    assert set(rows) == {"Hour", "Day"}
    assert read_product(settings, rows["Hour"]).sizes["timestamp"] == 24
    assert read_product(settings, rows["Day"]).polaris_count.min() == 96
