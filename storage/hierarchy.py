"""Shared v1 product policy and sufficient statistics for exact rollups."""

import re
from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import xarray as xr

AGGREGATION_VERSION = 1
# Calendar membership uses the provider timestamp, including for accumulations.
DAY_DEFINITION = "UTC timestamp labels [00:00, next 00:00)"
RESOLUTIONS = {"Hour": "1H", "Day": "1D", "Month": "1MS", "Year": "1YS"}
# Ordered by interval length. A week is seven days anchored to the source labels.
FREQUENCIES = {
    "15MIN": "15min", "30MIN": "30min", "1H": "1h", "2H": "2h", "3H": "3h",
    "6H": "6h", "12H": "12h", "1D": "1D", "1W": "7D", "1MS": "1MS", "1YS": "1YS",
}
ORDER = tuple(FREQUENCIES)
FIXED_STEPS = {k: pd.Timedelta(v) for k, v in FREQUENCIES.items() if k not in ("1MS", "1YS")}
DAILY_SAMPLES = {k: pd.Timedelta(days=1) // v for k, v in FIXED_STEPS.items()
                 if v <= pd.Timedelta(days=1)}
REDUCERS = {"average": "mean", "accumulated": "sum"}


def utc_index(timestamps):
    """Interpret naive provider labels as UTC and convert aware instants before grouping."""
    if isinstance(timestamps, xr.DataArray):
        timestamps = timestamps.to_index()
    if isinstance(timestamps, xr.CFTimeIndex):
        raise ValueError("Polaris requires Gregorian timestamps representable in UTC")
    return pd.DatetimeIndex(pd.to_datetime(timestamps, utc=True)).tz_localize(None)


def current_utc_month():
    now = datetime.now(timezone.utc)
    return pd.Period(year=now.year, month=now.month, freq="M")


def current_utc_year():
    """Use the same calendar as provider timestamp labels."""
    return current_utc_month().year


def _ordered_years(years):
    """Keep named rules first, followed by numeric year exceptions."""
    return tuple(sorted(set(years), key=lambda y: (isinstance(y, int), y)))


@dataclass(frozen=True, order=True)
class HierarchyLevel:
    time_unit: str
    coarseness_factor: int
    years: tuple[int | str, ...] = ()

    def retains_month(self, month, current_month):
        """Apply the inclusive UTC month window and any explicit year exceptions."""
        return (not self.years or month.year in self.years
                or ("current" in self.years and month.year == current_month.year)
                or ("rolling-year" in self.years and current_month - 12 <= month <= current_month))

    def resolution(self, native):
        return native if self.time_unit == "Source" else RESOLUTIONS[self.time_unit]

    def to_dict(self):
        factor = self.coarseness_factor
        result = {
            "space": "source" if factor == 1 else f"coarsen-{factor}",
            "time": self.time_unit.lower(),
        }
        if self.years:
            result["years"] = list(self.years)
        return result


def calendar_units(native, *, include_native=False):
    """Select the calendar intervals a source can supply, in increasing duration."""
    rank = ORDER.index(normalize_temporal_resolution(native))
    first = rank if include_native else rank + 1
    return tuple(unit for unit, cadence in RESOLUTIONS.items() if ORDER.index(cadence) >= first)


def default_levels(native="1H"):
    """Retain full native observations for the current and 12 prior UTC months and rollups for all years."""
    levels = (
        HierarchyLevel("Source", 1, ("rolling-year",)),
        HierarchyLevel("Source", 4),
        HierarchyLevel("Hour", 2),
        HierarchyLevel("Day", 2),
        HierarchyLevel("Month", 1),
        HierarchyLevel("Month", 4),
        HierarchyLevel("Year", 2),
        HierarchyLevel("Year", 4),
    )
    units = ("Source", *calendar_units(native))
    return [level.to_dict() for level in levels if level.time_unit in units]


def union_levels(levels):
    """Merge native retention years, with an unrestricted request covering all years."""
    merged = {}
    for level in levels:
        key = level.time_unit, level.coarseness_factor
        if key in merged:
            previous = merged[key].years
            years = _ordered_years(previous + level.years) if previous and level.years else ()
            level = HierarchyLevel(*key, years)
        merged[key] = level
    return tuple(sorted(merged.values()))


def product_policy(record, native, settings):
    if record.get("aggregation") not in REDUCERS:
        raise ValueError("aggregation must be average or accumulated")
    if native not in FREQUENCIES:
        raise ValueError(f"Unsupported native cadence {native}")
    levels = record["levels"] if "levels" in record else default_levels(native)
    if not isinstance(levels, list) or not levels:
        raise ValueError("levels must be a nonempty list of space/time pairs")
    result = []
    for item in levels:
        if not isinstance(item, dict) or set(item) - {"years"} != {"space", "time"}:
            raise ValueError("Each level requires space and time")
        space = item["space"]
        match = re.fullmatch(r"coarsen-([1-9][0-9]*)", str(space))
        factor = int(match[1]) if match else 1 if space == "source" else 0
        if factor not in settings.supported_coarseness_factors or (match and factor == 1):
            raise ValueError(f"Unsupported space level {space!r}")
        unit = str(item["time"]).title()
        if unit not in (*RESOLUTIONS, "Source"):
            raise ValueError(f"Unsupported time level {unit!r}")
        years = ()
        if "years" in item:
            selected = item["years"]
            if (unit != "Source" or factor != 1 or not isinstance(selected, list)
                    or not selected or any(
                        y not in ("current", "rolling-year") and (type(y) is not int or not 1 <= y <= 9999)
                        for y in selected
                    )):
                raise ValueError('Use a nonempty list of years, "current" or "rolling-year" on source/source')
            years = _ordered_years(selected)
        level = HierarchyLevel(unit, factor, years)
        if ORDER.index(level.resolution(native)) < ORDER.index(native):
            raise ValueError(f"{unit} is finer than {native}")
        if level in result:
            raise ValueError(f"Duplicate level {item}")
        result.append(level)
    # Combined records are daily derived statistics, never raw observations.
    if not record.get("combined"):
        result = [HierarchyLevel("Source", level.coarseness_factor, level.years)
                  if level.resolution(native) == native else level for level in result]
    return union_levels(result)


def next_time_label(timestamp: datetime, resolution: str) -> datetime:
    if resolution in FIXED_STEPS:
        return timestamp + FIXED_STEPS[resolution].to_pytimedelta()
    if resolution == "1MS":
        if timestamp.month == 12:
            return datetime(timestamp.year + 1, 1, 1)
        return datetime(timestamp.year, timestamp.month + 1, 1)
    if resolution == "1YS":
        return datetime(timestamp.year + 1, 1, 1)
    raise ValueError(f"Unsupported coverage resolution: {resolution!r}")


def partition_periods(timestamps, time_unit):
    """Group fine products by month and calendar rollups by year."""
    return timestamps.to_period("M" if time_unit in {"Source", "Hour", "Day"} else "Y")


def time_ranges(timestamps, resolution):
    """Inclusive label runs. A missing timestamp breaks a run even inside a file."""
    step = pd.tseries.frequencies.to_offset(FREQUENCIES[resolution])
    runs = []
    end = None
    for stamp in pd.DatetimeIndex(timestamps):
        if end is None or stamp != end + step:
            runs.append([stamp.isoformat(), stamp.isoformat()])
        else:
            runs[-1][1] = stamp.isoformat()
        end = stamp
    return runs


def expected_counts(shape, factor):
    """Count native positions in each cell, clipping only at the outer grid edges."""
    rows, cols = (np.minimum(factor, n - np.arange(0, n, factor)) for n in shape)
    counts = np.multiply.outer(rows, cols).astype(np.min_scalar_type(factor**2))
    return xr.DataArray(counts, dims=("y", "x"))


def spatial_coverage_percent(product, row):
    """Return acquired native positions as a percentage of each indexed cell."""
    shape = [row[f"grid_{axis}_stop"] - row[f"grid_{axis}_start"] for axis in ("y", "x")]
    expected = expected_counts(shape, row["coarseness_factor"])
    covered = product.get("polaris_covered_count", expected)
    if "timestamp" not in covered.dims:
        covered = covered.expand_dims(timestamp=product.timestamp)
    return 100.0 * covered / expected


def samples(values, covered=None):
    """Separate acquired positions from valid scientific observations."""
    values = values.astype("float64")
    return xr.Dataset(
        {
            "polaris_covered_count": (
                xr.ones_like(values, dtype="uint8") if covered is None else covered.astype("uint8")
            ),
            "polaris_sum": values.fillna(0),
            "polaris_count": values.notnull().astype("int32"),
            "polaris_min": values,
            "polaris_max": values,
        }
    )


def reduce_statistics(stats, *, frequency=None, factor=1):
    """Merge disjoint observations. Extrema always refer to the original inputs."""
    result = {}
    for name, array in stats.data_vars.items():
        method = {"polaris_min": "min", "polaris_max": "max", "source_count": "max"}.get(
            name, "sum"
        )
        # Empty Dask chunks have no extrema. Use the reduction identity within
        # each chunk and restore missing values from the final valid count.
        if name in ("polaris_min", "polaris_max"):
            array = array.fillna(np.inf if method == "min" else -np.inf)
        if frequency:
            temporal = "min" if name == "polaris_covered_count" else method
            array = getattr(array.resample(timestamp=frequency), temporal)(skipna=True)
        if factor > 1:
            grouped = array.coarsen(y=factor, x=factor, boundary="pad")
            array = getattr(grouped, method)(skipna=True)
        if name == "polaris_covered_count":
            array = array.fillna(0).astype(np.min_scalar_type(factor**2))
        elif name in ("source_count", "polaris_count"):
            array = array.fillna(0).astype("int16" if name == "source_count" else "int32")
        result[name] = array
    valid = result.get("polaris_count", result.get("polaris_weight_sum"))
    for name in ("polaris_min", "polaris_max"):
        if name in result:
            result[name] = result[name].where(valid > 0)
    return xr.Dataset(result)


def spatial_statistics(stats, area, aggregation, factor):
    """Apply area once, before merging cells. Totals never use area weights."""
    if aggregation == "average":
        stats = stats.assign(
            polaris_weighted_sum=stats.polaris_sum * area,
            polaris_weight_sum=stats.polaris_count * area,
        ).drop_vars(["polaris_sum", "polaris_count"])
    elif aggregation != "accumulated":
        raise ValueError(f"Unknown aggregation {aggregation}")
    return reduce_statistics(stats, factor=factor)


def values_from_statistics(stats, aggregation):
    if aggregation == "average":
        weights = stats.polaris_weight_sum
        return stats.polaris_weighted_sum / weights.where(weights > 0)
    if aggregation == "accumulated":
        return stats.polaris_sum.where(stats.polaris_count > 0)
    raise ValueError(f"Unknown aggregation {aggregation}")


_RESOLUTION_ALIASES = {
    "H": "1H",
    **{key: key for key in FREQUENCIES},
    "W": "1W",
    "7D": "1W",
    "D": "1D",
    "M": "1MS",
    "1M": "1MS",
    "MS": "1MS",
    "Y": "1YS",
    "1Y": "1YS",
    "YS": "1YS",
}


def normalize_temporal_resolution(value: str) -> str:
    try:
        return _RESOLUTION_ALIASES[str(value).upper()]
    except KeyError as error:
        raise ValueError(f"Unsupported temporal resolution: {value!r}") from error


def expected_samples(starts, native, target, anchor):
    """Count native labels in each calendar interval using one known source timestamp."""
    if native == target:
        return 1
    stops = starts + pd.tseries.frequencies.to_offset(FREQUENCIES[target])
    if ORDER.index(target) < ORDER.index(native):
        # Only used for an explicitly requested approximation below native resolution.
        native_end = starts + pd.tseries.frequencies.to_offset(FREQUENCIES[native])
        return (stops - starts) / (native_end - starts)
    if native == "1MS":
        return 12
    step = FIXED_STEPS[native]
    # Weekly labels can occur four or five times per month.
    first = starts + ((anchor - starts) % step)
    return (stops - first + step - pd.Timedelta(seconds=1)) // step


def complete_period_labels(timestamp, native_resolution, target_resolution):
    """Count aligned UTC labels in each calendar interval, respecting the source phase."""
    index = utc_index(timestamp)
    if not index.is_monotonic_increasing or not index.is_unique:
        raise ValueError("timestamp must be strictly increasing and unique")
    if index.empty or native_resolution == target_resolution:
        return list(index.values)
    frequency = FREQUENCIES[target_resolution]
    counts = pd.Series(1, index=index).resample(frequency).size()
    expected = expected_samples(counts.index, native_resolution, target_resolution, index[0])
    return list(counts.index[counts == expected].values)
