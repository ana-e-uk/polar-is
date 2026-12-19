"""Shared v1 product policy and sufficient statistics for exact rollups."""

import re
from dataclasses import dataclass

import numpy as np
import pandas as pd
import xarray as xr

AGGREGATION_VERSION = 1
# Calendar membership uses the provider timestamp, including for accumulations.
DAY_DEFINITION = "UTC timestamp labels [00:00, next 00:00)"
RESOLUTIONS = {"Hour": "1H", "Day": "1D", "Month": "1MS", "Year": "1YS"}
FREQUENCIES = {"1H": "1h", "3H": "3h", "1D": "1D", "1MS": "1MS", "1YS": "1YS"}
REDUCERS = {"average": "mean", "accumulated": "sum"}


@dataclass(frozen=True, order=True)
class HierarchyLevel:
    time_unit: str
    coarseness_factor: int

    def resolution(self, native):
        return native if self.time_unit == "Source" else RESOLUTIONS[self.time_unit]

    def to_dict(self):
        factor = self.coarseness_factor
        return {
            "space": "source" if factor == 1 else f"coarsen-{factor}",
            "time": self.time_unit.lower(),
        }


def product_policy(record, native, settings):
    if record.get("aggregation") not in REDUCERS:
        raise ValueError("aggregation must be average or accumulated")
    if native not in FREQUENCIES:
        raise ValueError(f"Unsupported native cadence {native}")
    levels = record.get("levels")
    if not isinstance(levels, list) or not levels:
        raise ValueError("levels must be a nonempty list of space/time pairs")
    result = []
    for item in levels:
        if not isinstance(item, dict) or set(item) != {"space", "time"}:
            raise ValueError("Each level requires space and time")
        space = item["space"]
        match = re.fullmatch(r"coarsen-([1-9][0-9]*)", str(space))
        factor = int(match[1]) if match else 1 if space == "source" else 0
        if factor not in settings.supported_coarseness_factors or (match and factor == 1):
            raise ValueError(f"Unsupported space level {space!r}")
        unit = str(item["time"]).title()
        if unit not in (*RESOLUTIONS, "Source"):
            raise ValueError(f"Unsupported time level {unit!r}")
        level = HierarchyLevel(unit, factor)
        order = list(FREQUENCIES)
        if order.index(level.resolution(native)) < order.index(native):
            raise ValueError(f"{unit} is finer than {native}")
        if level in result:
            raise ValueError(f"Duplicate level {item}")
        result.append(level)
    return tuple(sorted(result))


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
    "1H": "1H",
    "3H": "3H",
    "W": "1W",
    "1W": "1W",
    "7D": "1W",
    "D": "1D",
    "1D": "1D",
    "M": "1MS",
    "1M": "1MS",
    "MS": "1MS",
    "1MS": "1MS",
    "Y": "1YS",
    "1Y": "1YS",
    "YS": "1YS",
    "1YS": "1YS",
}


def normalize_temporal_resolution(value: str) -> str:
    try:
        return _RESOLUTION_ALIASES[str(value).upper()]
    except KeyError as error:
        raise ValueError(f"Unsupported temporal resolution: {value!r}") from error


def complete_period_labels(
    timestamp: xr.DataArray,
    native_resolution: str,
    target_resolution: str,
) -> list[np.datetime64]:
    """Return labels whose complete native timestamp sequence is present."""
    index = pd.DatetimeIndex(timestamp.values)
    if not index.is_monotonic_increasing or not index.is_unique:
        raise ValueError("timestamp must be strictly increasing and unique")
    target_frequency = FREQUENCIES[target_resolution]
    native_frequency = FREQUENCIES[native_resolution]
    labels = pd.DatetimeIndex(
        xr.DataArray(
            np.ones(index.size, dtype=np.int8),
            coords={"timestamp": index},
            dims="timestamp",
        )
        .resample(timestamp=target_frequency)
        .sum()["timestamp"]
        .values
    )
    target_offset = pd.tseries.frequencies.to_offset(target_frequency)
    valid = []
    for label in labels:
        next_label = label + target_offset
        actual = index[(index >= label) & (index < next_label)]
        expected = pd.date_range(
            label,
            next_label,
            freq=native_frequency,
            inclusive="left",
        )
        # Some products timestamp interval midpoints (for example 01:30 for a
        # three-hour interval). Uniform cadence is validated before this
        # function; a full interval count therefore establishes completeness
        # without requiring boundary-aligned timestamp labels.
        if len(actual) == len(expected):
            valid.append(label.to_datetime64())
    return valid
