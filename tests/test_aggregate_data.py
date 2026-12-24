from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from storage.hierarchy import complete_period_labels, reduce_statistics, samples
from storage.ingest_data.aggregate_data import (
    add_aggregate_statistics,
    aggregate_records,
    infer_native_temporal_resolution,
)
from storage.ingest_data.product_partitions import (
    _chunk_encoding,
)


def _time_dataset(periods=24, frequency="1h"):
    timestamp = pd.date_range("2020-01-01", periods=periods, freq=frequency)
    values = np.arange(periods * 9, dtype=float).reshape(periods, 3, 3)
    return xr.Dataset(
        {
            "value": (("timestamp", "y", "x"), values),
            "time_flag": ("timestamp", np.arange(periods)),
            "cell_area": (("y", "x"), np.ones((3, 3))),
            "crs": 0,
        },
        coords={
            "timestamp": timestamp,
            "latitude": (("y", "x"), np.tile([0.0, 1.0, 2.0], (3, 1)).T),
            "longitude": (
                ("y", "x"),
                [[179.0, -179.0, -177.0]] * 3,
            ),
        },
    )


def test_product_chunks_bound_spatial_reads():
    data = xr.Dataset(
        {
            "value": (
                ("timestamp", "y", "x"),
                np.zeros((2, 256, 512), dtype=np.float32),
            ),
        }
    )

    chunks = _chunk_encoding(data, 256 * 1024)["value"]["chunksizes"]

    assert chunks == (2, 128, 256)
    assert np.prod(chunks) * data["value"].dtype.itemsize <= 256 * 1024


@pytest.mark.filterwarnings("error:All-NaN slice encountered")
def test_extrema_skip_empty_dask_chunks_and_restore_empty_cells():
    values = _time_dataset().value
    values[:] = np.nan
    values[0, 0, 0], values[-1, 1, 0] = 12, -3
    stats = samples(values.chunk({"timestamp": 4, "y": 1, "x": 1}))
    daily = reduce_statistics(stats, frequency="1D")
    output = reduce_statistics(daily, factor=2).compute()
    np.testing.assert_equal(output.polaris_min.values, [[[-3, np.nan], [np.nan, np.nan]]])
    np.testing.assert_equal(output.polaris_max.values, [[[12, np.nan], [np.nan, np.nan]]])
    np.testing.assert_equal(output.polaris_count.values, [[[2, 0], [0, 0]]])


def test_source_count_uses_maximum_contributors_when_aggregating():
    data = samples(_time_dataset(24).value)
    data["source_count"] = xr.DataArray(
        np.arange(24 * 3 * 3, dtype=np.int16).reshape(24, 3, 3) % 4,
        dims=("timestamp", "y", "x"),
    )
    daily = reduce_statistics(data, frequency="1D")
    coarsened = reduce_statistics(daily, factor=2)

    assert daily["source_count"].dtype == np.int16
    assert daily["source_count"].max().item() == 3
    assert coarsened["source_count"].dtype == np.int16
    assert coarsened["source_count"].max().item() == 3


def test_calendar_requires_all_labels_even_with_offset_native_times():
    for native, target, n, frequency in [
        ("1H", "1D", 24, "1h"),
        ("3H", "1D", 8, "3h"),
        ("1D", "1MS", 31, "1D"),
        ("1D", "1YS", 366, "1D"),
    ]:
        times = _time_dataset(n, frequency).timestamp
        if native == "3H":
            times = times + pd.Timedelta(minutes=90)
        assert complete_period_labels(times, native, target) == [np.datetime64("2020-01-01")]
        assert not complete_period_labels(times[:-1], native, target)


def test_native_statistics_respect_missing_values_and_area():
    data = _time_dataset(1)
    data.value[0, 0, 0] = np.nan
    data.cell_area[0, 1] = 2
    result = add_aggregate_statistics(data, "value")
    assert result.polaris_weight_sum[0, 0, 0] == 0
    assert result.polaris_weighted_sum[0, 0, 1] == 2


def test_declared_3h_resolution_allows_missing_samples():
    source = _time_dataset(8, "3h").isel(timestamp=[0, 1, 2, 4, 5, 6, 7])

    assert infer_native_temporal_resolution(source["timestamp"], "3H") == "3H"


def test_source_cleanup_occurs_only_after_all_records_succeed(tmp_path):
    first = tmp_path / "first.nc"
    second = tmp_path / "second.nc"
    first.touch()
    second.touch()
    records = [{"file_path": str(first)}, {"file_path": str(second)}]
    from test_ingest_data import _settings

    settings = _settings(tmp_path)

    with patch(
        "storage.ingest_data.aggregate_data.ingest_batch",
        side_effect=RuntimeError("failure"),
    ):
        try:
            aggregate_records(records, settings=settings, delete_sources=True)
        except RuntimeError:
            pass
        else:
            raise AssertionError("Simulated aggregation failure did not fail")
    assert first.exists() and second.exists()

    with patch(
        "storage.ingest_data.aggregate_data.ingest_batch",
        return_value=[],
    ):
        aggregate_records(records, settings=settings, delete_sources=True)
    assert not first.exists() and not second.exists()
