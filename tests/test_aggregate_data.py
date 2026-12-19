from unittest.mock import patch

import numpy as np
import pandas as pd
import xarray as xr

from storage.ingest_data.aggregate_data import (
    add_aggregate_statistics,
    aggregate_records,
    infer_native_temporal_resolution,
    spatially_aggregate,
    temporally_aggregate,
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


def test_source_count_uses_maximum_contributors_when_aggregating():
    data = add_aggregate_statistics(_time_dataset(24), "value")
    data["source_count"] = xr.DataArray(
        np.arange(24 * 3 * 3, dtype=np.int16).reshape(24, 3, 3) % 4,
        dims=("timestamp", "y", "x"),
    )
    daily = temporally_aggregate(data, "value", "1H", "1D", "mean")
    coarsened = spatially_aggregate(daily, "value", 2, "mean")

    assert daily["source_count"].dtype == np.int16
    assert daily["source_count"].max().item() == 3
    assert coarsened["source_count"].dtype == np.int16
    assert coarsened["source_count"].max().item() == 3


def test_native_resolution_is_inferred_from_timestamps():
    data = _time_dataset(4, "3h")
    assert infer_native_temporal_resolution(data["timestamp"], "1D") == "3H"


def test_temporal_aggregation_requires_complete_target_period():
    source = _time_dataset(24).assign_coords(expver=("timestamp", ["0001"] * 24))
    complete = temporally_aggregate(source, "value", "1H", "1D", "mean")
    incomplete = temporally_aggregate(_time_dataset(23), "value", "1H", "1D", "mean")
    assert complete.sizes["timestamp"] == 1
    assert incomplete.sizes["timestamp"] == 0
    np.testing.assert_allclose(
        complete["value"].values,
        _time_dataset(24)["value"].mean("timestamp").values[None, ...],
    )
    assert complete["time_flag"].item() == 0
    assert complete["expver"].item() == "0001"


def test_complete_midpoint_timestamps_are_accepted():
    source = _time_dataset(8, "3h").assign_coords(
        timestamp=pd.date_range("2020-01-01T01:30", periods=8, freq="3h")
    )
    complete = temporally_aggregate(source, "value", "3H", "1D", "mean")

    assert complete.sizes["timestamp"] == 1
    assert complete["timestamp"].dt.hour.item() == 0


def test_native_period_is_retained_without_resampling():
    native = _time_dataset(2, "1D")
    result = temporally_aggregate(native, "value", "1D", "1D", "mean")
    assert result.identical(native)


def test_month_and_year_require_complete_native_coverage():
    january = temporally_aggregate(_time_dataset(31, "1D"), "value", "1D", "1MS", "mean")
    partial_january = temporally_aggregate(
        _time_dataset(30, "1D"), "value", "1D", "1MS", "mean"
    )
    leap_year = temporally_aggregate(_time_dataset(366, "1D"), "value", "1D", "1YS", "mean")
    partial_leap_year = temporally_aggregate(
        _time_dataset(365, "1D"), "value", "1D", "1YS", "mean"
    )
    assert january.sizes["timestamp"] == 1
    assert partial_january.sizes["timestamp"] == 0
    assert leap_year.sizes["timestamp"] == 1
    assert partial_leap_year.sizes["timestamp"] == 0


def test_spatial_aggregation_pads_edges_and_handles_auxiliaries():
    data = _time_dataset(1)
    data["quality_flag"] = xr.DataArray(
        np.arange(9).reshape(3, 3),
        dims=("y", "x"),
        attrs={"flag_values": np.arange(9)},
    ).chunk({"y": 2, "x": 2})
    data["spatial_label"] = xr.DataArray(
        np.array([["a", "b", "c"], ["d", "e", "f"], ["g", "h", "i"]]),
        dims=("y", "x"),
    )
    data["value"].encoding.update({"zlib": True, "complevel": 3, "chunksizes": (1, 2, 2)})
    result = spatially_aggregate(data, "value", 2, "mean")
    assert result.sizes["y"] == 2
    assert result.sizes["x"] == 2
    assert result["crs"].item() == 0
    np.testing.assert_allclose(
        result["cell_area"].values,
        [[4.0, 2.0], [2.0, 1.0]],
    )
    np.testing.assert_array_equal(
        result["quality_flag"].values,
        [[0, 2], [6, 8]],
    )
    np.testing.assert_array_equal(
        result["spatial_label"].values,
        [["a", "c"], ["g", "i"]],
    )
    longitude = float(result["longitude"].isel(y=0, x=0))
    assert abs(abs(longitude) - 180.0) < 1e-6
    assert float(result["value"].isel(timestamp=0, y=1, x=1)) == 8.0
    assert result["value"].encoding["zlib"] is True
    assert result["value"].encoding["complevel"] == 3


def test_spatial_aggregation_uses_local_positions_without_index_coordinates():
    data = _time_dataset(1)
    result = spatially_aggregate(data, "value", 2, "mean")

    assert all(
        name not in result.coords
        for name in (
            "source_y_index",
            "source_x_index",
            "source_y_start",
            "source_y_stop",
            "source_x_start",
            "source_x_stop",
            "grid_y_index",
            "grid_x_index",
        )
    )
    assert result.attrs["polaris_coarseness_factor"] == 2


def test_spatial_mean_uses_area_weights_and_keeps_statistics():
    data = xr.Dataset(
        {"value": (("timestamp", "y", "x"), [[[0.0, 10.0]]])},
        coords={
            "timestamp": pd.date_range("2020-01-01", periods=1),
            "latitude": (("y", "x"), [[0.0, 60.0]]),
            "longitude": (("y", "x"), [[0.0, 1.0]]),
        },
    )
    result = spatially_aggregate(
        add_aggregate_statistics(data, "value"),
        "value",
        2,
        "mean",
    )

    np.testing.assert_allclose(result["value"], [[[10.0 / 3.0]]])
    np.testing.assert_allclose(result["polaris_weighted_sum"], [[[5.0]]])
    np.testing.assert_allclose(result["polaris_weight_sum"], [[[1.5]]])
    assert result["polaris_weight_sum"].dims == ("timestamp", "y", "x")
    assert result["polaris_min"].item() == 0.0
    assert result["polaris_max"].item() == 10.0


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
        "storage.ingest_data.aggregate_data.aggregate_record",
        side_effect=[[], RuntimeError("failure")],
    ):
        try:
            aggregate_records(records, settings=settings, delete_sources=True)
        except RuntimeError:
            pass
        else:
            raise AssertionError("Simulated aggregation failure did not fail")
    assert first.exists() and second.exists()

    with patch(
        "storage.ingest_data.aggregate_data.aggregate_record",
        return_value=[],
    ):
        aggregate_records(records, settings=settings, delete_sources=True)
    assert not first.exists() and not second.exists()
