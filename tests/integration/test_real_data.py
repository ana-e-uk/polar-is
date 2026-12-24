"""Compare stored and resampled results directly with independent raw-array reductions."""

from copy import deepcopy
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from polaris.services.acquisition import plan_download
from storage.ingest_data.ingest_data import resume_aggregation
from storage.ingest_data.product_partitions import _read_jsonl
from storage.query_data.executor import execute_query
from storage.query_data.query_data import plan_query
from .local_data import (
    CARRA, CDS, CERRA, ERA, POLICY, check, extract, ingest, levels, query, record, reference,
    source_path, store,
)


def read(s, **changes):
    result = execute_query(query(**changes), s)
    assert len(result.groups) == 1
    return result.groups[0].data


def selected(s, **changes):
    plan = plan_query(query(**changes), s)
    blocks = plan.block_groups[0].blocks
    return {(blocks[c.block]["temporal_resolution"], blocks[c.block]["coarseness_factor"])
            for sel in plan.coverage.groups[0].layout.selections for c in sel.inputs}


@pytest.mark.parametrize("mode", ["native", "mixed", "coarse"])
def test_operations_against_provider_values(tmp_path, era, mode, current_2025):
    s = store(tmp_path / "data")
    policy = {"native": levels((1, "hour")), "mixed": POLICY + levels((1, "day")),
              "coarse": levels((4, "hour"), (1, "day"))}[mode]
    row = record(tmp_path / "sample.nc", era, policy=policy)
    assert not s.products_dir.parent.exists()
    ingest(s, row, separate=True)
    assert (tmp_path / "sample.nc").exists()
    day = era.isel(valid_time=slice(24))
    raw = reference(day)
    means = reference(day, 8).ravel()
    field = raw.mean(axis=0)
    hour = dict(time_unit="Hour")
    if mode != "coarse":
        data = read(s, **hour)
        check(data["2m_temperature"], raw)
        check(data.latitude, day.latitude.values[::-1])
        check(data.longitude, day.longitude)
        np.testing.assert_array_equal(data.timestamp, day.valid_time)
        check(data.spatial_coverage_percent, 100)
        check(read(s, coarseness_factor=2)["2m_temperature"], reference(day, 2).mean(0)[None])
        for method in ("min", "max", "sum"):
            result = read(s, function="timeseries", aggregation_method=method, **hour)
            check(result["2m_temperature"], getattr(raw, method)(axis=(1, 2)))
        # Sum the daily means, not the hourly inputs.
        check(read(s, function="timeseries", aggregation_method="sum")["2m_temperature"],
              [field.sum()])
    if mode != "native":
        assert selected(s, function="timeseries", **hour) == {
            ("Source", 4)}
        assert selected(s, function="heatmap", **hour) == {("Day", 1)}
    check(read(s, function="timeseries", **hour)["2m_temperature"], means)
    check(read(s, function="heatmap", **hour)["2m_temperature"], field)
    for fn, expected in (("find-time", means), ("find-area", field)):
        threshold = float(np.median(expected))
        matches = read(s, function=fn, predicate="gt", filter_value=threshold, **hour)
        assert "matches" not in matches
        keep = expected > threshold
        check(matches["2m_temperature"], expected[keep])
        if fn == "find-time":
            np.testing.assert_array_equal(matches.timestamp, day.valid_time.values[keep])
        else:
            iy, ix = np.nonzero(keep)
            check(matches.latitude, day.latitude.values[::-1][iy])
            check(matches.longitude, day.longitude.values[ix])
        assert read(s, function=fn, predicate="gt", filter_value=500,
                    **hour)["2m_temperature"].size == 0


def test_incremental_overlap_recovery_and_replay(tmp_path, era, current_2025):
    s, once = store(tmp_path / "split"), store(tmp_path / "once")
    ingest(once, record(tmp_path / "all.nc", era))
    first = era.isel(valid_time=slice(34))
    tail = era.isel(valid_time=slice(30, None))
    ingest(s, record(tmp_path / "first.nc", first))
    before = s.product_index.read_bytes()
    second = record(tmp_path / "last.nc", tail)
    with patch("storage.ingest_data.incremental.publish_calendar", side_effect=RuntimeError("stop")):
        with pytest.raises(RuntimeError, match="stop"):
            ingest(s, second)
    assert s.product_index.read_bytes() == before
    resume_aggregation(settings=s)
    for unit, factor in [("Source", 1), ("Day", 1), ("Day", 2)]:
        options = dict(time_end="2025-01-03", time_unit=unit, coarseness_factor=factor)
        xr.testing.assert_allclose(read(s, **options), read(once, **options))
    assert ingest(s, second)["new_partitions"] == 0
    replacement = era.isel(valid_time=slice(1), latitude=slice(-2, None), longitude=slice(2))
    updated = replacement.copy(deep=True)
    updated["t2m"] += 1
    ingest(s, record(tmp_path / "new.nc", updated))
    expected = reference(era)[:24]
    expected[0, :2, :2] += 1
    check(read(s, time_unit="Source")["2m_temperature"], expected)
    # Day/1 is computed from the corrected hourly inputs. The stored Day/2
    # product remains independent of a later correction at a finer level.
    check(read(s)["2m_temperature"], expected.mean(0)[None])
    check(read(s, coarseness_factor=2)["2m_temperature"], reference(era, 2)[:24].mean(0)[None])


def test_partial_spatial_coverage_and_promotion(tmp_path, era):
    s = store(tmp_path / "data")
    day = era.isel(valid_time=slice(24))
    crop = day.isel(latitude=slice(-1, None), longitude=slice(1))
    ingest(s, record(tmp_path / "small.nc", crop, policy=levels((2, "day"))))
    options = dict(coarseness_factor=2, region=dict(west=10, east=10.25, south=52, north=52.25))
    check(read(s, **options).spatial_coverage_percent, 25)
    check(read(s, **options)["2m_temperature"], reference(crop).mean())
    ingest(s, record(tmp_path / "full.nc", day, policy=levels((1, "hour"))))
    check(read(s, **options).spatial_coverage_percent, 100)
    check(read(s, **options)["2m_temperature"], reference(day, 2)[:, 0, 0].mean())
    check(read(s, time_unit="Hour")["2m_temperature"], reference(day))


def test_cross_bucket_and_month(tmp_path, current_2025):
    data = extract(ERA, "2025-01-31", "2025-02-01", slice(117, 125), slice(236, 244))
    s = store(tmp_path / "data")
    ingest(s, record(tmp_path / "edges.nc", data))
    bounds = dict(west=59, east=60.75, south=59, north=60.75)
    q = dict(region=bounds, time_start="2025-01-31", time_end="2025-02-01")
    result = execute_query(query(**q, time_unit="Source"), s).groups[0]
    assert len(result.source.partition_ids) == 8
    check(result.data["2m_temperature"], reference(data))
    check(read(s, **q, coarseness_factor=2)["2m_temperature"],
          reference(data, 2).reshape(2, 24, 4, 4).mean(axis=1))


def test_projected_missing_native_label(tmp_path, current_2025):
    s = store(tmp_path / "data")
    data = extract(CARRA, "2025-10-19", "2025-10-21", slice(472, 488), slice(212, 228))
    assert len(data.valid_time) == 23
    ingest(s, record(tmp_path / "east.nc", data, CARRA, origin=(472, 212)))
    lat, lon = (float(data[name][8, 8]) for name in ("latitude", "longitude"))
    options = dict(dataset=CARRA, additional_parameters={"region": "east"},
                   region=dict(west=lon-.001, east=lon+.001, south=lat-.001, north=lat+.001),
                   time_start="2025-10-19", time_end="2025-10-21")
    native = read(s, **options, time_unit="Source")
    index = pd.date_range("2025-10-19", periods=24, freq="3h")
    np.testing.assert_array_equal(native.timestamp, index.values)
    values = data.t2m[:, 8, 8].values.astype(float)
    check(native["2m_temperature"].values.ravel(), np.insert(values, 8, np.nan))
    check(native.spatial_coverage_percent.values.ravel(), np.insert(np.full(23, 100), 8, 0))
    check(read(s, **options)["2m_temperature"].values.ravel(),
          [values[:8].mean(), np.nan, values[-8:].mean()])
    assert not execute_query(query(**{**options, "region": dict(west=0, east=1, south=0, north=1)}),
                             s).groups


def test_leap_day_acquired_nan(tmp_path):
    if not source_path("sst").exists():
        pytest.skip("optional ERA5 SST")
    s = store(tmp_path / "data")
    data = extract("sst", "2020-02-29", "2020-02-29", slice(136, 161), slice(25))
    ingest(s, record(tmp_path / "sst.nc", data, "sst"))
    options = dict(variable="sea_surface_temperature", time_start="2020-02-29",
                   time_end="2020-02-29", region=dict(west=0, east=6, south=50, north=56))
    result = read(s, **options)
    check(result.spatial_coverage_percent, 100)
    assert plan_download(query(**options), s) is None
    assert np.isnan(data.sst).any() and np.isfinite(data.sst).any()
    check(result.sea_surface_temperature, data.sst.astype(float).mean("valid_time").values[::-1][None])


def test_accumulated_leap_month(tmp_path):
    if not source_path(CERRA).exists():
        pytest.skip("optional CERRA precipitation")
    s = store(tmp_path / "data")
    data = extract(CERRA, "2024-02-01", "2024-02-29", slice(512, 520), slice(512, 520))
    ingest(s, record(tmp_path / "rain.nc", data, CERRA, origin=(512, 512)))
    lat, lon = (float(data[name][3, 3]) for name in ("latitude", "longitude"))
    options = dict(dataset=CERRA, variable="total_precipitation",
                   region=dict(west=lon-.001, east=lon+.001, south=lat-.001, north=lat+.001),
                   time_start="2024-02-01", time_end="2024-02-29")
    values = data.tp[:, 3, 3].values.astype(float)
    assert len(values) == 29 and values.sum() > 0
    check(read(s, **options, time_unit="Month").total_precipitation, values.sum())
    check(read(s, **options, time_unit="Source").total_precipitation.values.ravel(), values)
    lat, lon = (float(data[name][:4, :4].mean()) for name in ("latitude", "longitude"))
    options.update(coarseness_factor=4, time_unit="Month",
                   region=dict(west=lon-.01, east=lon+.01, south=lat-.01, north=lat+.01))
    assert selected(s, **options) == {("Month", 4)}
    check(read(s, **options).total_precipitation, data.tp.values[:, :4, :4].astype(float).sum())


def test_controlled_combination_and_local_fallback(tmp_path, era):
    s = store(tmp_path / "data")
    # A second identity uses the following day's observations at the same times.
    for name in ("a", "b"):
        s.name_docs[CDS][name] = deepcopy(s.name_docs[CDS][ERA])
    s.combined_dataset.update(target_dataset="a")
    inputs = []
    for i, name in enumerate(("a", "b")):
        data = era.isel(valid_time=slice(24*i, 24*i+24)).assign_coords(valid_time=era.valid_time[:24])
        inputs.append(dict(record(tmp_path / f"{name}.nc", data), dataset=name))
    assert ingest(s, *inputs)["combined_partitions"] > 0
    assert ingest(s, *inputs)["combined_partitions"] == 0
    options = dict(repository="polaris", dataset="combined")
    with patch("storage.query_data.fallback.source_days", side_effect=AssertionError):
        check(read(s, **options)["2m_temperature"], reference(era)[:48].mean(0)[None])
    assert len(_read_jsonl(s.grids_catalog)) == 1
    check(read(s, dataset="a")["2m_temperature"], reference(era)[:24].mean(0)[None])
    s.combined_dataset["enabled"] = False
    for i, name in enumerate(("a", "b")):
        data = era.isel(valid_time=slice(24*i+24, 24*i+48)).assign_coords(valid_time=era.valid_time[24:48])
        ingest(s, dict(record(tmp_path / f"{name}2.nc", data), dataset=name))
    s.combined_dataset["enabled"] = True
    before = s.product_index.read_bytes()
    q = dict(**options, time_end="2025-01-02")
    assert plan_download(query(**q), s) is None
    daily = reference(era).reshape(3, 24, 8, 8).mean(1)
    check(read(s, **q)["2m_temperature"], (daily[:-1] + daily[1:]) / 2)
    assert before == s.product_index.read_bytes()


def test_historical_full_calendar_on_small_grid(tmp_path, monkeypatch):
    # Use a separate small canonical grid to exercise a whole year on modest hardware.
    monkeypatch.setattr("storage.hierarchy.current_utc_year", lambda: 2026)
    s = store(tmp_path / "data")
    s.name_docs[CDS]["era_sample"] = deepcopy(s.name_docs[CDS][ERA])
    data = extract(ERA, "2025-01-01", "2025-12-31", slice(145, 153), slice(40, 48))
    assert data.sizes["valid_time"] == 8760
    row = record(tmp_path / "year.nc", data)
    del row["levels"]  # Exercise the production default on a complete year.
    ingest(s, dict(row, dataset="era_sample"))
    assert {(p["temporal_resolution"], p["coarseness_factor"])
            for p in _read_jsonl(s.product_index)} == {
        ("Source", 4), ("Day", 2), ("Month", 1), ("Month", 4),
        ("Year", 2), ("Year", 4),
    }
    assert not execute_query(query(dataset="era_sample", time_unit="Hour"), s).groups
    check(read(s, dataset="era_sample")["2m_temperature"], reference(data)[:24].mean(0)[None])
    q = dict(dataset="era_sample", time_end="2025-12-31", coarseness_factor=4)
    raw = reference(data, 4)
    check(read(s, dataset="era_sample", time_unit="Hour", coarseness_factor=4)["2m_temperature"],
          raw[:24])
    months = pd.DatetimeIndex(data.valid_time.values).month
    expected = np.stack([raw[months == m].mean(0) for m in range(1, 13)])
    check(read(s, **q, time_unit="Month")["2m_temperature"], expected)
    check(read(s, **q, time_unit="Year")["2m_temperature"], raw.mean(0)[None])
    assert selected(s, **q, time_unit="Day", function="heatmap") == {("Year", 4)}
    check(read(s, **q, time_unit="Day", function="heatmap")["2m_temperature"], raw.mean(0))
