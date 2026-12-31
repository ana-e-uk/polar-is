"""Select the reviewed pilot and compare its published answers with source samples."""

from dataclasses import replace
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd
import xarray as xr

from storage.hierarchy import DAILY_SAMPLES
from storage.ingest_data.standardize import prepare_source
from storage.ingest_data.windows import Window
from storage.initialize.schedule import Span
from storage.initialize.source import _select_alias
from storage.query_data.executor import execute_query
from storage.query_data.fallback import contributors, domain_grid, source_days
from storage.query_data.query_data import normalize_query


# JSONL line, dataset, canonical field, first year of the selected span, days.
_PILOT = (
    (1, "merra2_m2i1nxint", "vertically_integrated_virtual_potential_temperature", 2015, 1),
    (11, "era5_single_level", "2m_temperature", 2026, 1),
    (33, "era5_single_level", "2m_temperature", 2025, 2),
    (53, "era5_single_level", "total_precipitation", 2024, 1),
    (48, "era5_single_level", "snow_depth", 2024, 1),
    (37, "whoi_cdr", "sea_surface_temperature", 2020, 2),
    (3, "carra_pressure_level", "temperature", 2015, 1),
    (4, "carra_pressure_level", "temperature", 2015, 1),
    (74, "carra_single_level", "2m_temperature", 2025, 3),
)


def select_pilot(spans: list[Span]) -> list[Span]:
    """Take the first few UTC days of each required selection, never the full archive."""
    by_key = {(s.line, s.start.year): s for s in spans}
    selected = []
    for line, dataset, variable, year, days in _PILOT:
        span = by_key.get((line, year))
        if not span or span.record["dataset"] != dataset or span.variable != variable:
            raise ValueError(f"Pilot requires {dataset} {variable} in {year} on inventory line {line}")
        params = span.record["additional_parameters"]
        if line in (3, 4) and params.get("pressure_level") != {3: 70, 4: 50}[line]:
            raise ValueError(f"Unexpected pilot pressure level on line {line}")
        stop = span.start + pd.Timedelta(days=days)
        if stop > span.stop:
            raise ValueError(f"Pilot requires {days} days on inventory line {line}")
        selected.append(replace(span, phase=0, stop=stop))
    return selected


def _point(lat, lon):
    """Enclose one native center within the query API's three-decimal precision."""
    return dict(south=lat-.002, north=lat+.002, west=lon-.002, east=lon+.002)


def _sample(span, settings):
    """Compute a first-day reference from the original field at one native position."""
    record = span.record
    aliases = settings.name_docs[record["repository"]][record["dataset"]]["variables"]
    with xr.open_dataset(span.path, chunks="auto") as ds:
        alias = _select_alias(ds, record["variable"], aliases)
        data, name, _ = prepare_source(ds, record=dict(record, variable=alias), settings=settings)
        if data.latitude.ndim == 2:
            y, x = data.sizes["y"] // 2, data.sizes["x"] // 2
        else:
            lat, lon = ((70, 10) if span.line in (11, 33) else
                        (65, -150) if span.line in (48, 53) else (0, -150))
            y = int(np.argmin(abs(data.latitude.values - lat)))
            x = int(np.argmin(abs((data.longitude.values - lon + 180) % 360 - 180)))
        point = data.isel(y=y, x=x)
        region = _point(float(point.latitude), (float(point.longitude) + 180) % 360 - 180)
        day = str(span.start.date())
        values = point[name].sel(timestamp=day).values.astype(float)
    if values.size != DAILY_SAMPLES[record["temporal_resolution"]] or not np.isfinite(values).any():
        raise ValueError(f"Missing or incomplete reference sample for pilot line {span.line}")
    expected = np.nansum(values) if name == "total_precipitation" else np.nanmean(values)
    query = dict(repository=record["repository"], dataset=record["dataset"], variable=name,
                 additional_parameters=record["additional_parameters"], region=region,
                 time_start=day, time_end=day, time_unit="Day", coarseness_factor=1,
                 aggregation_method="mean", function="get-data")
    return query, expected


def _one(query, settings, folder):
    """Require exactly one available daily observation for the selected point."""
    groups = execute_query(query, settings, folder).groups
    if len(groups) != 1 or groups[0].data[query["variable"]].size != 1 or groups[0].miss_set:
        raise ValueError(f"Pilot did not return one complete cell for {query}")
    return groups[0]


def _check_operations(query, expected, settings, folder):
    """A single day and position must yield the same number for every query operation."""
    for function in ("timeseries", "heatmap", "find-time", "find-area"):
        probe = dict(query, function=function)
        if function.startswith("find-"):
            probe.update(predicate="gt", filter_value=float(expected) - 1)
        result = _one(probe, settings, folder)
        if not np.isclose(result.data[query["variable"]].item(), expected, rtol=1e-6):
            raise ValueError(f"Pilot {function} differs from the daily source value")

    # The spatial factor-4 hourly series is retained even for historical years.
    hourly = dict(query, time_unit="Source", coarseness_factor=4, function="timeseries",
                  region=dict(south=69.99, north=70.5, west=9.99, east=10.5))
    series, = execute_query(hourly, settings, folder).groups
    values = series.data[query["variable"]]
    if values.size != 24 or not np.isfinite(values.values).all():
        raise ValueError("Pilot requires 24 hourly ERA5 values")
    threshold = float((values.mean() + values.max()) / 2)
    keep = values.values > threshold
    if not keep.any():
        raise ValueError("Pilot sample has no temperature variation for the hourly filter check")
    probe = dict(hourly, function="find-time", predicate="gt", filter_value=threshold)
    result, = execute_query(probe, settings, folder).groups
    if (not np.array_equal(result.data.timestamp.values, values.timestamp.values[keep]) or
            not np.allclose(result.data[query["variable"]].values, values.values[keep])):
        raise ValueError("Pilot find-time missed hourly values above the daily mean")


def verify_pilot(settings, spans: list[Span]) -> None:
    """Check pilot means, accumulation, pressure selections and the published overlap."""
    config = settings.combined_dataset
    # Prevent the executor from silently synthesizing a missing Combined result.
    stored = replace(settings, combined_dataset=dict(config, enabled=False))
    combined = None
    with TemporaryDirectory() as folder:
        for span in spans:
            query, expected = _sample(span, settings)
            group = _one(query, stored, folder)
            if not np.isclose(group.data[span.variable].item(), expected, rtol=1e-6):
                raise ValueError(f"Pilot daily value differs from source on line {span.line}")
            if span.line == 33:
                _check_operations(query, expected, stored, folder)
                combined = dict(query, dataset=config["dataset"], repository=config["repository"])

        if combined is None:
            raise ValueError("Pilot requires the ERA5 temperature sample on line 33")
        group = _one(combined, stored, folder)
        q = normalize_query(combined, settings)
        day = combined["time_start"]
        y, x = group.data.grid_y.item(), group.data.grid_x.item()
        inputs = source_days(q, settings).get(day, {})
        sources = contributors(inputs, day, settings, domain_grid(q, settings), Window(y, x, y+1, x+1))
        if len(sources) != 2 or set(group.contributors) != set(sources):
            raise ValueError("Pilot requires both ERA5 and CARRA contributors")
        weighted = np.average([field.item() for field, _, _ in sources.values()],
                              weights=[weight for _, _, weight in sources.values()])
        if not np.isclose(group.data[q.variable].item(), weighted, rtol=1e-6):
            raise ValueError("Pilot Combined result differs from the weighted source mean")
        if execute_query(dict(combined, region=_point(-70, 10)), stored, folder).groups:
            raise ValueError("Pilot Combined coverage extends beyond CARRA East")
