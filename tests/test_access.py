"""Stage 2 checks against real Stage 1 products with deliberately overlapping levels."""

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from test_ingestion_v1 import batch, levels, settings_for, products
from test_ingestion_windows import crop, ingest

from polaris.config import get_settings
from storage.query_data.executor import execute_query
from storage.query_data.query_data import plan_query


def settings_for_access(root):
    config = get_settings()
    options = vars(settings_for(root))
    options["query_log"] = root / "storage" / "data" / "query_log.jsonl"
    for source in options["name_docs"]["test"].values():
        source.update(grid=dict(resolution=[1], units="degrees"), temporal_sampling=["1H"])
    return replace(config, **options)


def query(**changes):
    return dict(dict(repository="test", dataset="a", variable="temp",
                     region=dict(west=9, east=13, south=-1, north=61),
                     time_start="2020-01-01", time_end="2020-01-01",
                     time_unit="Hour", coarseness_factor=1, aggregation_method="mean",
                     function="timeseries"), **changes)


def selected(plan):
    group = plan.block_groups[0]
    return {(group.blocks[c.block]["temporal_resolution"], group.blocks[c.block]["coarseness_factor"])
            for s in plan.coverage.groups[0].layout.selections for c in s.inputs}


DATES = pd.date_range("2020-01-01", periods=24, freq="h")
ALL = levels((1, "hour"), (1, "day"), (2, "hour"), (4, "hour"))


def test_coarse_before_match_whole_cells_and_boundary_refinement(tmp_path):
    settings = settings_for_access(tmp_path)
    field = np.arange(216.).reshape(24, 3, 3)
    batch(settings, tmp_path / "source", DATES, field, ALL)
    q = query()
    assert selected(plan_query(q, settings)) == {("Source", 4)}
    group = execute_query(q, settings).groups[0]
    assert len(group.source.partition_ids) == 1
    weights = np.broadcast_to(np.cos(np.deg2rad([0, 30, 60]))[:, None], (3, 3))
    np.testing.assert_allclose(group.data.temp, np.average(field, axis=(1, 2), weights=weights))
    q = query(region=dict(west=10.5, east=12.5, south=-1, north=61))
    assert selected(plan_query(q, settings)) == {("Source", 1), ("Source", 2)}
    np.testing.assert_allclose(execute_query(q, settings).groups[0].data.temp,
                               np.average(field[:, :, 1:], axis=(1, 2), weights=weights[:, 1:]))
    q = query(function="heatmap")
    assert selected(plan_query(q, settings)) == {("Day", 1)}
    np.testing.assert_allclose(execute_query(q, settings).groups[0].data.temp, field.mean(0))
    q["time_end"] = "2020-01-01T02"
    assert selected(plan_query(q, settings)) == {("Source", 1)}
    np.testing.assert_allclose(execute_query(q, settings).groups[0].data.temp, field[:3].mean(0))


def test_independent_correction_preserves_complete_coarse_answers(tmp_path):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES, 1, ALL)
    batch(settings, tmp_path / "b", DATES[:1], 25, levels((1, "hour")))
    for q, expected in [(query(), 1), (query(function="get-data"), 25), (query(coarseness_factor=4), 1),
                        (query(function="heatmap"), 1), (query(time_unit="Day"), 1)]:
        np.testing.assert_allclose(execute_query(q, settings).groups[0].data.temp[0], expected)


@pytest.mark.parametrize("variable,expected", [("v", 2), ("p", 432)])
def test_finer_resampling_mean_sum_and_extrema(tmp_path, variable, expected):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "raw", DATES, 2, levels((1, "hour")), variable=variable)
    name = "temp" if variable == "v" else "rain"
    q = query(function="get-data", time_unit="Day", variable=name, coarseness_factor=4)
    group = execute_query(q, settings).groups[0]
    assert group.data[name].item() == pytest.approx(expected)
    for method, expected in [("min", 2), ("max", 2), ("sum", 18), ("mean", 2)]:
        q = query(variable=name, aggregation_method=method)
        np.testing.assert_allclose(execute_query(q, settings).groups[0].data[name], expected)


def test_internal_gaps_acquired_nan_and_partial_coverage(tmp_path):
    settings = settings_for_access(tmp_path)
    field = np.full((23, 3, 3), np.nan)
    batch(settings, tmp_path / "a", DATES.delete(4), field, levels((1, "hour")))
    g = execute_query(query(function="get-data"), settings).groups[0]
    assert len(g.miss_set) == 9
    assert len(g.hit_set) == 23 * 9
    assert g.data.temp.isnull().all()
    assert (g.data.spatial_coverage_percent[4] == 0).all()
    assert (g.data.spatial_coverage_percent[3] == 100).all()


def test_mosaic_across_buckets_and_mixed_levels(tmp_path):
    settings = settings_for_access(tmp_path)
    first = crop(tmp_path, "west", (0, 0, 4, 4), DATES, policy=levels((1, "hour")))
    east = crop(tmp_path, "east", (0, 4, 4, 8), DATES, policy=levels((1, "day")))
    ingest(settings, tmp_path, first)
    ingest(settings, tmp_path, east)
    q = query(variable="rain", region=dict(west=56, east=63, south=0, north=3),
              time_unit="Day", function="get-data")
    plan = plan_query(q, settings)
    assert selected(plan) == {("Source", 1), ("Day", 1)}
    out = execute_query(q, settings).groups[0]
    assert not out.miss_set
    np.testing.assert_allclose(out.data.rain[0], np.arange(96.).reshape(8, 12)[:4, :8] * 24)


def test_partial_estimate_is_usable_but_cannot_prove_subcell_coverage(tmp_path):
    settings = settings_for_access(tmp_path)
    ingest(settings, tmp_path, crop(tmp_path, "small", (0, 0, 1, 1), DATES,
                                     policy=levels((2, "day")), delta=4))
    q = query(variable="rain", function="get-data", time_unit="Day", coarseness_factor=2,
              region=dict(west=56, east=57, south=0, north=1))
    group = execute_query(q, settings).groups[0]
    assert group.data.spatial_coverage_percent.item() == 25
    assert not group.miss_set
    q["coarseness_factor"] = 1
    exact = execute_query(q, settings).groups[0]
    assert len(exact.miss_set) == 3 and exact.data.rain.sum() == 96
    approx = execute_query(q, settings, approximate=True).groups[0]
    assert approx.miss_set == exact.miss_set
    np.testing.assert_array_equal(approx.data.estimated, [[[0, 1], [1, 1]]])
    np.testing.assert_allclose(approx.data.rain, [[[96, 24], [24, 24]]])


def test_find_bounds_prune_impossible_means_but_not_totals(tmp_path):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES, 2, levels((1, "day"), (1, "hour")))
    q = query(function="find-time", predicate="gt", filter_value=3)
    g = execute_query(q, settings).groups[0]
    assert g.data.sizes["timestamp"] == 0
    assert {products(settings)[i]["temporal_resolution"] for i in g.source.partition_ids} == {"Day"}
    q["aggregation_method"] = "sum"
    result = execute_query(q, settings).groups[0]
    np.testing.assert_array_equal(result.data.temp, [18] * 24)
    assert "matches" not in result.data


@pytest.mark.parametrize("function,policy,unit,factor", [
    ("timeseries", levels((2, "hour")), "Day", 1),
    ("heatmap", levels((1, "day")), "Hour", 2),
])
def test_coarser_in_one_axis_finer_in_the_other(tmp_path, function, policy, unit, factor):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES, 3, policy)
    q = query(function=function, time_unit=unit, coarseness_factor=factor)
    group = execute_query(q, settings).groups[0]
    assert not group.miss_set
    np.testing.assert_allclose(group.data.temp, 3)


def test_independent_parent_extrema_do_not_hide_a_finer_match(tmp_path):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES, 3, ALL)
    batch(settings, tmp_path / "update", DATES[:1], 25, levels((1, "hour")))
    q = query(function="find-area", time_end="2020-01-01T00", predicate="gt", filter_value=20)
    assert selected(plan_query(q, settings)) == {("Source", 1)}
    np.testing.assert_allclose(execute_query(q, settings).groups[0].data.temp, [25] * 9)


def test_coarser_only_full_coverage_does_not_require_download(tmp_path):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES, 3, levels((2, "hour")))
    q = query()
    g = execute_query(q, settings).groups[0]
    assert not g.miss_set
    np.testing.assert_allclose(g.data.temp, 3)
    q["region"]["west"] = 10.5
    g = execute_query(q, settings).groups[0]
    assert len(g.miss_set) == 24 * 3


def test_offset_native_labels_and_utc_day_aggregation(tmp_path):
    settings = settings_for_access(tmp_path)
    dates = pd.date_range("2020-01-01 01:30", periods=8, freq="3h")
    batch(settings, tmp_path / "a", dates, 3, levels((1, "source")), cadence="3H")
    source = execute_query(query(time_unit="Source"), settings).groups[0]
    assert source.data.get_index("timestamp").equals(dates)
    q = query(time_unit="Day", function="heatmap")
    assert not execute_query(q, settings).groups[0].miss_set


def test_calendar_label_reads_whole_month_including_coverage_masks(tmp_path):
    settings = settings_for_access(tmp_path)
    dates = pd.date_range("2020-01-01", periods=31, freq="D")
    values = np.arange(31.)[:, None, None]
    batch(settings, tmp_path / "a", dates, values, levels((1, "day")), cadence="1D")
    q = query(function="get-data", time_unit="Month", aggregation_method="max")
    group = execute_query(q, settings).groups[0]
    assert not group.miss_set
    np.testing.assert_allclose(group.data.temp, 15)


def test_finer_than_native_cannot_be_proven_by_daily_shortcut(tmp_path):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES[::3], 3, levels((1, "day")), cadence="3H")
    plan = plan_query(query(function="heatmap"), settings)
    assert not plan.matching_blocks
    assert len(plan.coverage.groups[0].miss_set) == 24 * 9


def test_stale_products_never_supply_values_or_bounds(tmp_path):
    from storage.catalog_store import open_catalog

    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES, 3, ALL)
    with open_catalog(settings, write=True) as catalog:
        for row in catalog.products():
            catalog.mark_stale(row["partition_id"])
    q = query(function="find-area", predicate="gt", filter_value=0)
    result = execute_query(q, settings, approximate=True)
    assert not result.groups
    assert result.unmatched_miss_set


@pytest.mark.parametrize("function,unit,factor", [
    ("find-time", "Source", 4), ("find-area", "Day", 1),
])
def test_filtered_queries_also_use_correct_coarser_product_first(tmp_path, function, unit, factor):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES, 2, ALL)
    q = query(function=function, predicate="gt", filter_value=1)
    assert selected(plan_query(q, settings)) == {(unit, factor)}
    output = execute_query(q, settings).groups[0].data.temp
    np.testing.assert_allclose(output, 2)
    assert output.size == (24 if function == "find-time" else 9)


def test_mixed_reducers_keep_the_requested_cells_for_noncommuting_operations(tmp_path):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES, 2, ALL)
    batch(settings, tmp_path / "b", DATES, 2, ALL + levels((2, "day")), variable="p")
    for variable, unit, method, expected in [("rain", "Day", "mean", 48), ("temp", "Hour", "sum", 18)]:
        q = query(variable=variable, time_unit=unit, aggregation_method=method)
        assert selected(plan_query(q, settings)) == {("Source" if unit == "Hour" else unit, 1)}
        np.testing.assert_allclose(execute_query(q, settings).groups[0].data[variable], expected)


def test_calendar_range_without_labels_does_not_trigger_unrelated_acquisition(tmp_path):
    with pytest.raises(ValueError, match="Month label"):
        plan_query(query(time_unit="Month", time_start="2020-01-02", time_end="2020-01-03"),
                   settings_for_access(tmp_path))


@pytest.mark.parametrize("variable,name,method", [("v", "temp", "sum"), ("p", "rain", "mean")])
def test_native_counts_and_fixed_area_can_recover_collapsed_outputs(tmp_path, variable, name, method):
    settings = settings_for_access(tmp_path)
    field = np.arange(216.).reshape(24, 3, 3)
    field[0, 0, 0] = np.nan
    batch(settings, tmp_path / "a", DATES, field, ALL, variable=variable)
    q = query(function="heatmap", variable=name, aggregation_method=method)
    assert selected(plan_query(q, settings)) == {("Day", 1)}
    expected = np.nansum(field, axis=0) if method == "sum" else np.nanmean(field, axis=0)
    np.testing.assert_allclose(execute_query(q, settings).groups[0].data[name], expected)
    if method == "mean":
        q["function"] = "timeseries"
        assert selected(plan_query(q, settings)) == {("Source", 4)}
        np.testing.assert_allclose(execute_query(q, settings).groups[0].data[name],
                                   np.nanmean(field, axis=(1, 2)))


@pytest.mark.parametrize("stored,requested", [("day", "Source"), ("source", "Day")])
def test_midday_daily_source_maps_to_calendar_peer(tmp_path, stored, requested):
    settings = settings_for_access(tmp_path)
    dates = pd.date_range("2020-01-01 12:00", periods=2, freq="D")
    batch(settings, tmp_path / "a", dates, 5, levels((1, stored)), cadence="1D")
    q = query(time_end="2020-01-02", time_unit=requested)
    group = execute_query(q, settings).groups[0]
    expected = dates if requested == "Source" else dates.normalize()
    assert group.data.get_index("timestamp").equals(expected)
    np.testing.assert_allclose(group.data.temp, 5)
    assert not group.miss_set


def test_resample_only_the_axis_that_needs_it(tmp_path):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES, 2, levels((1, "hour"), (2, "hour")))
    q = query(time_unit="Day", function="get-data", coarseness_factor=2)
    assert selected(plan_query(q, settings)) == {("Source", 2)}
    np.testing.assert_allclose(execute_query(q, settings).groups[0].data.temp, 2)


@pytest.mark.parametrize("function,level,window", [
    ("heatmap", (1, "day"), (0, 0, 1, 1)),
    ("timeseries", (2, "source"), (0, 0, 2, 2)),
])
def test_local_replay_preserves_other_coarse_answers(tmp_path, function, level, window):
    from polaris.services.acquisition import plan_download

    settings = settings_for_access(tmp_path)
    q = query(variable="rain", region=dict(west=56, east=59, south=0, north=3),
              function=function, aggregation_method="sum")
    ingest(settings, tmp_path, crop(tmp_path, "parent", (0, 0, 4, 4), DATES, policy=levels(level)))
    before = execute_query(q, settings).groups[0]
    ingest(settings, tmp_path, crop(tmp_path, "peer", window, DATES,
                                    policy=levels((1, "hour")), delta=1))
    after = execute_query(q, settings).groups[0]
    assert not after.miss_set and len(after.hit_set) == 384
    assert plan_download(q, settings) is None
    assert selected(plan_query(q, settings)) == {(level[1].title(), level[0])}
    np.testing.assert_allclose(after.data.rain, before.data.rain)


@pytest.mark.parametrize("hours", [24, 12])
def test_mixed_estimates_use_valid_area_and_observation_counts(tmp_path, hours):
    import xarray as xr

    settings = settings_for_access(tmp_path)
    for tag, bounds, factor, value in [
        ("parent", (0, 4, 2, 6), 2, 20.), ("exact", (0, 3, 1, 4), 1, 10.)
    ]:
        rec = crop(tmp_path, tag, bounds, DATES, policy=levels((factor, "day" if factor == 2 else "hour")))
        path = rec["file_paths"][0]
        raw = xr.load_dataset(path).rename({"p": "v"})
        raw.v.values[:] = value
        if factor == 2:
            raw.v.values[hours:] = np.nan
        raw.to_netcdf(path)
        rec.update(aggregation="average", variable="v")
        ingest(settings, tmp_path, rec)
    q = query(region=dict(west=59, east=60, south=0, north=.2), time_end="2020-01-01T00")
    expected = (10 * 24 + 20 * hours) / (24 + hours)
    for function in ("timeseries", "find-time"):
        if function == "find-time":
            q.update(function=function, predicate="gt", filter_value=12)
        data = execute_query(q, settings, approximate=True).groups[0].data
        assert data.temp.item() == pytest.approx(expected)
        assert data.estimated.item() == 1


def test_leap_year_rollup_uses_file_runs_and_counts_input_work(tmp_path, monkeypatch):
    from polaris.services.query_service import estimate_query, validate_job_request

    settings = settings_for_access(tmp_path)
    dates = pd.date_range("2020-01-01", "2020-12-31T23", freq="h")
    values = np.arange(len(dates), dtype=float)
    values[0] = np.nan
    batch(settings, tmp_path / "raw", dates, values[:, None, None], levels((1, "hour")))
    q = query(time_unit="Year", coarseness_factor=4, function="get-data",
              region=dict(west=10.9, east=11.1, south=29.9, north=30.1))
    estimate = estimate_query(q, settings)
    assert estimate.result_values == 1
    assert estimate.input_values == estimate.stored_values == 79056
    refs = plan_query(q, settings).coverage.groups[0].layout.selections[0].inputs
    assert len(refs) == 12 * 9
    assert {ref.length for ref in refs} == {29 * 24, 30 * 24, 31 * 24}
    assert execute_query(q, settings).groups[0].data.temp.item() == pytest.approx(np.nanmean(values))
    for method, expected in (("min", 1), ("max", 8783)):
        out = execute_query(dict(q, function="heatmap", aggregation_method=method), settings)
        assert out.groups[0].data.temp.item() == expected
    monkeypatch.setenv("POLARIS_MAX_INPUT_VALUES", "79055")
    with pytest.raises(ValueError, match="input values"):
        validate_job_request(q, ["netcdf"], settings)


def test_long_request_counts_only_selected_coarse_inputs(tmp_path, monkeypatch):
    from polaris.services.query_service import estimate_query, validate_job_request

    settings = settings_for_access(tmp_path)
    dates = pd.date_range("2020-01-01", "2020-02-29T23", freq="h")
    batch(settings, tmp_path / "raw", dates, 2, levels((1, "hour"), (1, "month")))
    q = query(function="heatmap", time_end="2020-02-29")
    monkeypatch.setenv("POLARIS_MAX_INPUT_VALUES", "18")
    assert validate_job_request(q, ["netcdf"], settings) == ("netcdf",)
    estimate = estimate_query(q, settings)
    assert (estimate.input_values, estimate.result_values) == (18, 9)
    assert estimate.provider_values == estimate.download_bytes == 0


def test_find_area_backend_reads_only_surviving_points_or_small_field(tmp_path, monkeypatch):
    from xarray.backends.h5netcdf_ import H5NetCDFArrayWrapper

    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "diag", DATES, np.eye(3)*2, levels((1, "day"), (1, "hour")))
    q = query(function="find-area", time_end="2020-01-01T12", predicate="gt", filter_value=1)
    calls = []
    original = H5NetCDFArrayWrapper._getitem

    def observe(self, key):
        result = original(self, key)
        if self.variable_name == "temp":
            calls.append(result.size)
        return result

    monkeypatch.setattr(H5NetCDFArrayWrapper, "_getitem", observe)
    for maximum in (16, 4096):
        calls.clear()
        options = dict(max_slice_bytes=maximum, small_bytes=maximum if maximum > 16 else 0)
        config = replace(settings, access=dict(settings.access, netcdf_reads=options))
        result = execute_query(q, config).groups[0].data
        np.testing.assert_allclose(result.temp, [2, 2, 2])
        if maximum == 16:
            assert sum(calls) == 39
        else:
            assert calls == [216]


def test_default_reader_skips_intervening_compressed_chunks(tmp_path, monkeypatch):
    import xarray as xr
    from xarray.backends.h5netcdf_ import H5NetCDFArrayWrapper
    from storage.ingest_data.product_partitions import write_netcdf
    from storage.query_data.reads import read_points

    values = np.zeros((4, 512, 512))
    points = tuple(np.array(axis) for axis in ([2, 2, 2, 2], [511, 0, 510, 1], [511, 0, 510, 1]))
    values[points] = [1, 2, 3, 4]
    path = tmp_path / "chunks.nc"
    write_netcdf(xr.Dataset({"v": (("timestamp", "y", "x"), values)}), path)
    calls = []
    original = H5NetCDFArrayWrapper._getitem

    def track(self, key):
        result = original(self, key)
        if self.variable_name == "v":
            calls.append(result.shape)
        return result

    monkeypatch.setattr(H5NetCDFArrayWrapper, "_getitem", track)
    with xr.open_dataset(path, cache=False, engine="h5netcdf") as data:
        out = read_points(data.v, points, get_settings().access["netcdf_reads"])
    np.testing.assert_equal(out, [1, 2, 3, 4])
    assert calls == [(1, 2, 2), (1, 2, 2)]


def test_complete_monthly_shortcut_survives_finer_replay(tmp_path):
    settings = settings_for_access(tmp_path)
    dates = pd.date_range("2020-01-01", "2020-12-31T23", freq="h")
    batch(settings, tmp_path / "initial", dates, 1, levels((1, "hour"), (4, "month")))
    q = query(time_unit="Year")
    assert selected(plan_query(q, settings)) == {("Month", 4)}
    batch(settings, tmp_path / "december", dates[-24:], 25, levels((1, "hour")))
    assert selected(plan_query(q, settings)) == {("Month", 4)}
    assert execute_query(q, settings).groups[0].data.temp.item() == 1


@pytest.mark.parametrize("first,last", [("00:00", 21), ("01:30", 22)])
def test_complete_source_labels_use_daily_shortcut_even_without_23_hour(tmp_path, first, last):
    settings = settings_for_access(tmp_path)
    dates = pd.date_range(f"2020-01-01 {first}", periods=8, freq="3h")
    batch(settings, tmp_path / "a", dates, 4, levels((1, "day")), cadence="3H")
    q = query(time_unit="Source", time_end=f"2020-01-01T{last}", function="heatmap")
    assert selected(plan_query(q, settings)) == {("Day", 1)}
    assert not execute_query(q, settings).groups[0].miss_set
    assert not execute_query(dict(q, time_end=f"2020-01-01T{last-1}"), settings).groups


def test_source_last_daily_label_completes_a_month(tmp_path):
    settings = settings_for_access(tmp_path)
    days = pd.date_range("2020-02-01", periods=29)
    batch(settings, tmp_path / "a", days, 6, levels((1, "month")), cadence="1D")
    q = query(time_unit="Source", function="heatmap", time_start="2020-02-01",
              time_end="2020-02-29T00")
    assert selected(plan_query(q, settings)) == {("Month", 1)}
    assert not execute_query(q, settings).groups[0].miss_set


def test_center_selects_native_neighbors_across_bucket_boundary(tmp_path):
    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES, np.arange(9).reshape(3, 3),
          levels((1, "hour")), lon=59)
    q = query(function="get-data", coarseness_factor=2, time_end="2020-01-01T00",
              region=dict(west=59.45, east=59.55, south=14.9, north=15.1))
    out = execute_query(q, settings).groups[0]
    assert not out.miss_set
    assert out.data.temp.item() == pytest.approx(np.average([.5, 3.5], weights=[1, np.cos(np.pi/6)]))


def test_retained_daily_and_pending_inputs_do_not_require_download(tmp_path):
    from polaris.services.acquisition import plan_download

    settings = settings_for_access(tmp_path)
    batch(settings, tmp_path / "a", DATES, 5, levels((1, "year")))
    assert not products(settings)
    q = query(time_unit="Day", function="get-data")
    assert plan_download(q, settings) is None
    np.testing.assert_allclose(execute_query(q, settings).groups[0].data.temp, 5)
    assert not execute_query(query(), settings).groups
    batch(settings, tmp_path / "b", DATES[:2] + pd.Timedelta(days=1), 4, levels((1, "year")))
    part = query(time_start="2020-01-02", time_end="2020-01-02T01")
    assert plan_download(part, settings) is None
    np.testing.assert_allclose(execute_query(part, settings).groups[0].data.temp, 4)


def combined_settings(root):
    s = settings_for_access(root)
    s.name_docs["polaris"] = {"combined": dict(s.name_docs["test"]["a"], temporal_sampling=["1D"])}
    return s


def test_combined_precedes_local_sources_and_recovers_missing_day(tmp_path, monkeypatch):
    from polaris.services.result_serializer import serialize_result
    from polaris.services.acquisition import plan_download
    from storage.query_data import fallback

    s = combined_settings(tmp_path)
    for dataset in ("a", "b", "c"):
        s.name_docs["test"][dataset]["citation"] = f"Provider {dataset}"
    q = query(repository="polaris", dataset="combined", time_unit="Day")
    for dataset, value in (("a", 2), ("b", 6)):
        batch(s, tmp_path / dataset, DATES, value, levels((1, "day")), dataset=dataset)
    with monkeypatch.context() as m:
        m.setattr(fallback, "source_days", lambda *_: pytest.fail("already combined"))
        assert plan_download(q, s) is None
        result = execute_query(q, s)
        assert result.groups[0].data.temp.item() == pytest.approx(4)
        group = serialize_result(result, s, lambda _: "")["groups"][0]
        assert group["citations"] == ["Provider a", "Provider b"]
        assert "selected days" in group["citation_note"]
    s.combined_dataset["enabled"] = False
    for dataset, value in (("a", 4), ("b", 8)):
        batch(s, tmp_path / (dataset+"2"), DATES + pd.Timedelta(days=1), value,
              levels((1, "year")), dataset=dataset)
    s.combined_dataset["enabled"] = True
    q.update(time_end="2020-01-02")
    before = s.catalog_db.read_bytes()
    assert plan_download(q, s) is None
    out = execute_query(q, s).groups[0]
    assert not out.miss_set
    assert out.contributors == (("test", "a"), ("test", "b"))
    np.testing.assert_allclose(out.data.temp, [4, 6])
    assert s.catalog_db.read_bytes() == before
    np.testing.assert_allclose(execute_query(query(time_unit="Day"), s).groups[0].data.temp, 2)


def test_combined_intersection_requires_distinct_datasets_and_matching_variable(tmp_path):
    s = combined_settings(tmp_path)
    q = query(repository="polaris", dataset="combined", time_unit="Day", function="get-data")
    policy = levels((1, "day"))
    batch(s, tmp_path / "west", DATES, 3, policy, parameters={"region": "west"})
    batch(s, tmp_path / "east", DATES, 9, policy, parameters={"region": "east"})
    batch(s, tmp_path / "rain", DATES, 4, policy, dataset="b", variable="p", units="mm")
    assert not execute_query(q, s).groups
    batch(s, tmp_path / "peer", DATES, 5, policy, dataset="b")
    # Multiple domains of a single dataset have a single vote.
    np.testing.assert_allclose(execute_query(q, s).groups[0].data.temp, 4)


def test_combined_only_in_overlapping_positions(tmp_path):
    s = combined_settings(tmp_path)
    ingest(s, tmp_path, crop(tmp_path, "west", (0, 0, 2, 3), DATES, dataset="a"),
           crop(tmp_path, "east", (0, 2, 2, 4), DATES, dataset="b", delta=2))
    q = query(repository="polaris", dataset="combined", time_unit="Day", function="get-data",
              variable="rain", region=dict(west=56, east=59, south=0, north=1))
    group = execute_query(q, s).groups[0]
    assert len(group.hit_set) == 2 and len(group.miss_set) == 6
    np.testing.assert_allclose(group.data.rain[0, :, 2], [3*24, 15*24])
    assert group.data.rain[0, :, [0, 1, 3]].isnull().all()


def test_local_combination_reads_only_requested_native_window(tmp_path, monkeypatch):
    import importlib

    combine = importlib.import_module("storage.ingest_data.combine_data")
    s = combined_settings(tmp_path)
    s.combined_dataset["enabled"] = False
    for dataset in ("a", "b"):
        batch(s, tmp_path / dataset, DATES, 3, levels((2, "month")), dataset=dataset)
    s.combined_dataset["enabled"] = True
    seen = []
    read = combine._daily_field

    def observe(row, day, settings, required, overlap):
        result = read(row, day, settings, required, overlap)
        seen.append(result[0].shape)
        return result

    monkeypatch.setattr(combine, "_daily_field", observe)
    q = query(repository="polaris", dataset="combined", time_unit="Day",
              region=dict(west=10.8, east=11.2, south=29.8, north=30.2))
    result = execute_query(q, s).groups[0]
    assert result.data.temp.item() == pytest.approx(3)
    assert seen == [(1, 1), (1, 1)]


def test_different_variable_cannot_register_another_grid_for_same_domain(tmp_path):
    s = settings_for_access(tmp_path)
    batch(s, tmp_path / "first", DATES, 1, levels((1, "day")))
    before = s.catalog_db.read_bytes()
    with pytest.raises(ValueError, match="canonical grid"):
        batch(s, tmp_path / "second", DATES, 1, levels((1, "day")), variable="p", lon=20)
    assert s.catalog_db.read_bytes() == before


def test_unpublished_combined_summary_is_invalidated_before_recombination(tmp_path):
    from storage.ingest_data.combine_data import combine_data

    settings = combined_settings(tmp_path)
    settings.combined_dataset["levels"] = levels((1, "year"))
    dates = pd.date_range("2020-01-01", periods=2, freq="D")
    for dataset, value in (("a", 2), ("b", 6)):
        batch(settings, tmp_path / dataset, dates, value, levels((1, "day")),
              dataset=dataset, cadence="1D")
    q = query(repository="polaris", dataset="combined", time_unit="Day", time_end="2020-01-02")
    np.testing.assert_allclose(execute_query(q, settings).groups[0].data.temp, [4, 4])

    # Model the interval between source publication and the post-ingestion run.
    settings.combined_dataset["enabled"] = False
    batch(settings, tmp_path / "replace", dates[:1], 14, levels((1, "day")), cadence="1D")
    settings.combined_dataset["enabled"] = True
    result = execute_query(q, settings).groups[0]
    np.testing.assert_allclose(result.data.temp, [10, 4])
    assert sum(pid.startswith("support-local-") for pid in result.source.partition_ids) == 1
    combine_data(settings=settings)
    result = execute_query(q, settings).groups[0]
    np.testing.assert_allclose(result.data.temp, [10, 4])
    assert all(not pid.startswith("support-local-") for pid in result.source.partition_ids)


def test_find_threshold_is_stable_across_weighted_reductions_and_pruning(tmp_path):
    settings = settings_for_access(tmp_path)
    values = np.full((24, 3, 3), 25.)
    values[:, 0, 0] += 1e-9
    values[:, 1, 1] -= 1e-9
    batch(settings, tmp_path / "source", DATES, values, ALL)
    for end in ("00", "23"):
        for predicate, count in {"eq": 7, "ne": 2, "ge": 8, "gt": 1, "le": 8, "lt": 1}.items():
            q = query(function="find-area", predicate=predicate, filter_value=25.,
                      time_end=f"2020-01-01T{end}")
            assert execute_query(q, settings).groups[0].data.sizes["cell"] == count


def test_retained_statistics_are_filtered_by_bucket_and_calendar_month(tmp_path):
    settings = settings_for_access(tmp_path)
    for tag, bounds in [("west", (0, 0, 4, 4)), ("east", (0, 4, 4, 8))]:
        ingest(settings, tmp_path, crop(tmp_path, tag, bounds, DATES,
                                         policy=levels((1, "year"))))
    ingest(settings, tmp_path, crop(tmp_path, "feb", (0, 0, 4, 4), DATES + pd.Timedelta(days=31),
                                     policy=levels((1, "year"))))
    q = query(variable="rain", time_unit="Day", function="get-data",
              region=dict(west=56, east=59, south=0, north=3))
    group, = plan_query(q, settings).block_groups
    tile, = group.blocks
    assert tile["support"] and tile["month"] == "2020-01"
    assert tile["grid_x_stop"] == 4
    np.testing.assert_allclose(execute_query(q, settings).groups[0].data.rain[0],
                               np.arange(96.).reshape(8, 12)[:4, :4] * 24)


def test_hourly_lookup_crosses_file_and_year_boundaries(tmp_path):
    settings = settings_for_access(tmp_path)
    times = pd.date_range("2020-12-31", periods=48, freq="h")
    batch(settings, tmp_path / "a", times, np.arange(48)[:, None, None], levels((1, "hour")))
    q = query(time_start="2020-12-31T22", time_end="2021-01-01T01")
    group = execute_query(q, settings).groups[0]
    assert not group.miss_set
    np.testing.assert_allclose(group.data.temp, [22, 23, 24, 25])


def test_native_aliases_preserve_spatial_factors_and_historical_corrections(tmp_path, monkeypatch):
    """Rollover updates only previously acquired native cells without touching their parents."""
    from storage.hierarchy import default_levels

    settings = settings_for_access(tmp_path)
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2020-12", freq="M"))
    batch(settings, tmp_path / "old", DATES[:2], 4, default_levels() + levels((4, "hour")))
    assert selected(plan_query(query(function="get-data"), settings)) == {("Source", 1)}
    assert selected(plan_query(query(), settings)) == {("Source", 4)}
    assert len(products(settings)) == 2
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2021-12", freq="M"))
    batch(settings, tmp_path / "update", DATES, 9, default_levels())
    for unit in ("Source", "Hour"):
        q = query(function="get-data", time_unit=unit)
        result = execute_query(q, settings).groups[0]
        # Pending observations are now complete. Only the two original raw labels remain.
        assert len(result.miss_set) == 22 * 9
        np.testing.assert_equal(result.data.temp.values[:2], 9)
        assert np.isnan(result.data.temp.values[2:]).all()
        coarse = execute_query(dict(q, coarseness_factor=4), settings).groups[0]
        np.testing.assert_allclose(coarse.data.temp.values[:2], 4)
        np.testing.assert_allclose(coarse.data.temp.values[2:], 9)
    batch(settings, tmp_path / "explicit", DATES, 12, levels((1, "hour")))
    for unit in ("Source", "Hour"):
        result = execute_query(query(function="get-data", time_unit=unit), settings).groups[0]
        assert not result.miss_set
        np.testing.assert_allclose(result.data.temp, 12)
    assert sum(r["cadence"] == "1H" and r["coarseness_factor"] == 1
               for r in products(settings).values()) == 1


@pytest.mark.parametrize("variable,field,multiplier", [("v", "temp", 1), ("p", "rain", 2)])
def test_half_hourly_inputs_complete_hours_across_batches(tmp_path, variable, field, multiplier):
    settings = settings_for_access(tmp_path)
    dates = pd.date_range("2020-01-01T00:15", periods=48, freq="30min")
    values = np.arange(1, 49)[:, None, None]
    policy = levels((1, "hour"), (2, "day"))
    for name, span in [("partial", slice(1)), ("rest", slice(1, None))]:
        batch(settings, tmp_path / name, dates[span], values[span], policy,
              variable=variable, cadence="30MIN")
        if name == "partial":
            assert not products(settings)
    assert {r["temporal_resolution"] for r in products(settings).values()} == {"Hour", "Day"}
    q = query(variable=field, function="get-data")
    result = execute_query(q, settings).groups[0]
    assert not result.miss_set
    np.testing.assert_allclose(result.data[field][:, 0, 0], (np.arange(24)*2 + 1.5) * multiplier)
    daily = execute_query(dict(q, time_unit="Day"), settings).groups[0]
    np.testing.assert_allclose(daily.data[field], 24.5 if field == "temp" else 1176)


@pytest.mark.parametrize("cadence,freq,n", [("2H", "2h", 12), ("1W", "7D", 5)])
def test_coarser_sources_store_only_possible_rollups(tmp_path, cadence, freq, n):
    from storage.hierarchy import default_levels

    settings = settings_for_access(tmp_path)
    dates = pd.date_range("2020-01-01", periods=n, freq=freq)
    batch(settings, tmp_path / "input", dates, np.arange(n)[:, None, None],
          default_levels(cadence), cadence=cadence)
    rows = products(settings).values()
    unit = "Day" if cadence == "2H" else "Month"
    assert {r["temporal_resolution"] for r in rows} == {"Source", unit}
    q = query(function="get-data", time_unit=unit, coarseness_factor=2 if unit == "Day" else 1)
    result = execute_query(q, settings).groups[0]
    assert not result.miss_set
    np.testing.assert_allclose(result.data.temp, (n-1)/2)
    q.update(time_unit="Source", time_end=str(dates[-1].date()), coarseness_factor=4)
    native = execute_query(q, settings).groups[0]
    assert not native.miss_set
    np.testing.assert_array_equal(native.data.timestamp, dates)
    np.testing.assert_allclose(native.data.temp.values.ravel(), np.arange(n))


def test_weekly_support_preserves_provider_phase_and_calendar_membership(tmp_path):
    settings = settings_for_access(tmp_path)
    dates = pd.date_range("2020-01-01T12:00", periods=9, freq="7D")
    batch(settings, tmp_path / "weekly", dates, np.arange(9)[:, None, None],
          levels((1, "month")), cadence="1W")
    q = query(function="get-data", time_end="2020-02", time_unit="Source")
    native = execute_query(q, settings).groups[0]
    assert not native.miss_set
    np.testing.assert_array_equal(native.data.timestamp, dates)
    np.testing.assert_allclose(native.data.temp[:, 0, 0], np.arange(9))
    months = execute_query(dict(q, time_unit="Month"), settings).groups[0]
    assert not months.miss_set
    np.testing.assert_allclose(months.data.temp[:, 0, 0], [2, 6.5])
