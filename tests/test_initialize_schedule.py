"""Exercise phase ordering and coverage using only metadata and small synthetic grids."""

from collections import Counter
import csv
from dataclasses import replace
import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from polaris.config import get_settings
from storage.bucket_lookup import bucket_windows
from storage.ingest_data.windows import Window
from storage.initialize.schedule import Batch, Span, batches, read_schedule, split


def _record(**kwargs):
    return dict({"repository": "copernicusclimatedatastore", "dataset": "era5_single_level",
                 "variable": "tp", "spatial_resolution": 0.25, "temporal_resolution": "1H",
                 "additional_parameters": {}, "file_paths": ["/data/era5/tp.nc"]}, **kwargs)


def _row(**kwargs):
    return dict({"phase": 1, "jsonl_line": 1, "dataset": "era5_single_level",
                 "variable": "total_precipitation", "region": "AK", "pressure_hPa": "",
                 "first_utc_observed_or_modeled": "2024-01-01T00:00:00",
                 "last_utc_observed_or_modeled": "2024-12-31T23:00:00",
                 "initial_batch": "1 year", "path": "/data/era5/tp.nc"}, **kwargs)


def _read(tmp_path, records, rows):
    manifest = tmp_path / "inventory.jsonl"
    manifest.write_text("".join(json.dumps(r) + "\n" for r in records))
    schedule = tmp_path / "schedule.csv"
    with schedule.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    return read_schedule(manifest, schedule, tmp_path / "mounted", get_settings())


def test_schedule_remaps_archive_without_accessing_it_and_preserves_priority(tmp_path):
    records = [_record(), _record(repository="noaancei", dataset="whoi_cdr",
                                  variable="sea_surface_temperature", temporal_resolution="3H",
                                  file_paths=["/data/sst.nc"])]
    rows = [_row(phase=2), _row(phase=1, jsonl_line=2, dataset="whoi_cdr", path="/data/sst.nc",
                                variable="sea_surface_temperature", region=""),
            _row(first_utc_observed_or_modeled="2025-01-01",
                 last_utc_observed_or_modeled="2025-12-31")]
    sst, recent, old = _read(tmp_path, records, rows)
    assert sst.record["aggregation"] == "average"
    assert recent.line == old.line == 1
    assert old.stop == recent.start == pd.Timestamp("2025-01-01")
    assert old.path == tmp_path / "mounted" / "era5" / "tp.nc"
    assert old.record["file_paths"] == [str(old.path)]
    assert old.record["aggregation"] == "accumulated"
    assert old.record["levels"][0]["years"] == ["rolling-year"]
    assert not (tmp_path / "mounted").exists()


def test_shared_archive_selectors_are_checked_independently(tmp_path):
    path = "/data/carra.nc"
    records = [_record(dataset="carra_pressure_level", variable="t", temporal_resolution="3H",
                       spatial_resolution=2.5, file_paths=[path],
                       additional_parameters={"region": "east", "pressure_level": p}) for p in (30, 70)]
    rows = [_row(jsonl_line=i, dataset="carra_pressure_level", variable="temperature",
                 region="east", pressure_hPa=p, path=path) for i, p in enumerate(("30.0", "70"), 1)]
    assert [s.record["additional_parameters"]["pressure_level"] for s in _read(tmp_path, records, rows)] == [30, 70]
    rows[1]["pressure_hPa"] = 30
    with pytest.raises(ValueError, match="selectors"):
        _read(tmp_path, records, rows)


@pytest.mark.parametrize("changes", [
    {"variable": "snowfall"}, {"path": "/data/missing.nc"}, {"phase": 0},
    {"jsonl_line": 0}, {"last_utc_observed_or_modeled": "2023-12-31"},
    {"initial_batch": "unknown"},
])
def test_schedule_rejects_mismatches(tmp_path, changes):
    with pytest.raises(ValueError, match="Schedule row 2"):
        _read(tmp_path, [_record()], [_row(**changes)])


def test_schedule_stops_on_unsafe_paths_duplicates_and_omissions(tmp_path):
    with pytest.raises(ValueError, match="archive path"):
        _read(tmp_path, [_record(file_paths=["/data/../file.nc"])], [_row(path="/data/../file.nc")])
    with pytest.raises(ValueError, match="overlap"):
        _read(tmp_path, [_record()], [_row(), _row(phase=2)])
    with pytest.raises(ValueError, match="Unscheduled"):
        _read(tmp_path, [_record(), _record()], [_row()])


def _source(times):
    grid = xr.Dataset(coords={"latitude": ("y", np.linspace(-90, 90, 25)),
                              "longitude": ("x", np.arange(0, 360, 45))})
    buckets = bucket_windows(grid, "0" * 32, get_settings().container_grid)
    return SimpleNamespace(grid=grid, window=Window(0, 0, 25, 8), times=times, buckets=buckets)


def _span(kind):
    return Span(1, 1, {}, None, "temp", pd.Timestamp("1950-01-01"), pd.Timestamp("2027-01-01"), kind)


def test_polar_months_precede_complement_and_cover_each_cell_once():
    times = pd.DatetimeIndex(["2024-12-31 23:00", "2025-01-01 01:00", "2025-03-02 10:00"])
    source = _source(times)
    plan = list(batches(_span("1 month, polar tiles first"), source, get_settings()))
    assert [b.start.month for b in plan] == [3, 3, 1, 1, 3, 1, 12, 12, 12]
    assert {b.window for b in plan[:2]} == {Window(0, 0, 4, 8), Window(20, 0, 25, 8)}
    assert plan[4].window == Window(4, 0, 20, 8)
    coverage = np.zeros((len(times), 25, 8), dtype=int)
    for batch in plan:
        left, right = times.searchsorted([batch.start, batch.stop])
        y, x = batch.window.slices(source.window)
        coverage[left:right, y, x] += 1
    assert np.all(coverage == 1)


def test_calendar_batches_preserve_partial_final_days_skip_empty_periods_and_group_history():
    times = pd.date_range("2015-01-01T06", "2021-06-30T06", freq="D")
    source = _source(times)
    settings = get_settings()
    history = list(batches(_span("Up to 5 years"), source, settings))
    assert [(b.start.year, b.stop) for b in history] == [
        (2017, pd.Timestamp("2021-07-01")), (2015, pd.Timestamp("2017-01-01"))]
    quarters = list(batches(_span("Quarter"), source, settings))
    assert len(quarters) == 26
    assert quarters[0].start == pd.Timestamp("2021-04-01")
    future = replace(_span("1 year"), start=pd.Timestamp("2022-01-01"))
    with pytest.raises(ValueError, match="No observed timestamps"):
        list(batches(future, source, settings))


def test_split_descends_through_calendar_boundaries_then_canonical_tiles():
    times = pd.DatetimeIndex(["2023-12-31", "2024-01-01", "2024-03-01", "2024-03-02"])
    source = _source(times)
    settings = get_settings()
    pending = [Batch(times[0], pd.Timestamp("2024-03-03"), source.window)]
    acquired = Counter()
    while pending:
        batch = pending.pop()
        children = split(batch, source, settings)
        if children:
            if children[0].window != batch.window:
                # A day of data can be surrounded by a gap inside the same month.
                assert len(times[(times >= batch.start) & (times < batch.stop)]) == 1
            pending.extend(children)
            continue
        w = batch.window
        assert w.y % 4 == w.x % 4 == 0
        selected, = times[(times >= batch.start) & (times < batch.stop)]
        acquired[selected] += (w.bottom - w.y) * (w.right - w.x)
    assert acquired == {date: 25 * 8 for date in times}
