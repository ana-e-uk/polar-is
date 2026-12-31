"""Bind the reviewed phase CSV to local selections and schedule nonoverlapping batches."""

from collections import defaultdict
import csv
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from storage.catalog import canonical_parameters
from storage.hierarchy import default_levels, normalize_temporal_resolution, product_policy
from storage.ingest_data.downloaded_manifest import iter_jsonl
from storage.ingest_data.ingest_data import REQUIRED_FIELDS, _normalize_record, _validate_record
from storage.ingest_data.product_partitions import dataset_variant_identity
from storage.ingest_data.windows import Window, aligned_tiles


_DAY = pd.Timedelta(days=1)
_POLAR = "1 month, polar tiles first"
_FIVE_YEARS = "Up to 5 years"
_PERIODS = {
    "Single day": "D", "1 month": "M", _POLAR: "M", "Quarter": "Q",
    "One shared month, grouped by hPa if needed": "M", "1 year": "Y", _FIVE_YEARS: "Y",
}


@dataclass(frozen=True)
class Span:
    """One reviewed time range of a physical field, ending at an exclusive UTC boundary."""

    phase: int
    line: int
    record: dict
    path: Path
    variable: str
    start: pd.Timestamp
    stop: pd.Timestamp
    kind: str


@dataclass(frozen=True)
class Batch:
    """A half-open date range and half-open rectangle on the original grid."""

    start: pd.Timestamp
    stop: pd.Timestamp
    window: Window


def _span(row, records, root, settings):
    """Verify one schedule reference and derive its local management policy."""
    line, phase = int(row["jsonl_line"]), int(row["phase"])
    if phase < 1 or not 1 <= line <= len(records):
        raise ValueError("Invalid phase or inventory line")
    record = _normalize_record(records[line - 1])
    _validate_record(record, line)
    if record.keys() - REQUIRED_FIELDS - {"levels", "aggregation"} or record["file_paths"] != [row["path"]]:
        raise ValueError("Expected one matching local file")
    relative = Path(row["path"]).relative_to("/data")
    if ".." in relative.parts or not relative.parts:
        raise ValueError("Invalid archive path")
    path = root / relative
    record["file_paths"] = [str(path)]

    dataset = record["dataset"]
    definition = settings.name_docs[record["repository"]][dataset]
    variable = definition["variables"][record["variable"]]
    params = record["additional_parameters"]
    pressure = canonical_parameters({"pressure_level": row.get("pressure_hPa") or None})
    if (dataset != row["dataset"] or variable != row["variable"]
            or pressure["pressure_level"] != params.get("pressure_level")
            or ("region" in params and row.get("region") != params["region"])):
        raise ValueError("Dataset, variable or physical selectors differ from the inventory")
    defaults = settings.access.get("aggregation", {}).get(dataset, {})
    aggregation = next((key for key, names in defaults.items() if variable in names), None)
    if aggregation is None and dataset in {"emsst", "whoi_cdr"} and variable == "sea_surface_temperature":
        aggregation = "average"
    record.setdefault("aggregation", aggregation)
    cadence = normalize_temporal_resolution(record["temporal_resolution"])
    record.setdefault("levels", default_levels(cadence))
    product_policy(record, cadence, settings)

    start = pd.to_datetime(row["first_utc_observed_or_modeled"], utc=True)
    last = pd.to_datetime(row["last_utc_observed_or_modeled"], utc=True)
    kind = row["initial_batch"]
    if pd.isna(start) or pd.isna(last) or last < start or kind not in _PERIODS:
        raise ValueError("Invalid date range or initial batch size")
    return Span(phase, line, record, path, variable, start.tz_localize(None).normalize(),
                last.tz_localize(None).normalize() + _DAY, kind)


def read_schedule(manifest, schedule, archive_root, settings):
    """Join all selections before filtering phases so a mismatch cannot silently omit data."""
    records = list(iter_jsonl(Path(manifest)))
    if not records:
        raise ValueError(f"Missing or empty inventory: {manifest}")
    root = Path(archive_root).expanduser().absolute()
    spans = []
    intervals = defaultdict(list)
    with Path(schedule).open(encoding="utf-8-sig", newline="") as stream:
        for number, row in enumerate(csv.DictReader(stream), 2):
            try:
                span = _span(row, records, root, settings)
            except (KeyError, ValueError, TypeError) as error:
                raise ValueError(f"Schedule row {number}: {error}") from error
            key = span.path, dataset_variant_identity(span.record)[0], span.variable
            if any(span.start < other.stop and other.start < span.stop for other in intervals[key]):
                raise ValueError(f"Schedule row {number} overlaps another span of the same field")
            intervals[key].append(span)
            spans.append(span)
    missing = set(range(1, len(records) + 1)) - {span.line for span in spans}
    if missing:
        raise ValueError(f"Unscheduled inventory lines: {sorted(missing)}")
    return sorted(spans, key=lambda span: span.phase)


def _tiles(window, source, settings):
    """Share the estimator's and writer's original-grid cuts for every subdivision."""
    shape = source.grid.sizes["y"], source.grid.sizes["x"]
    return [piece for _, piece in aligned_tiles(window, shape, source.buckets, settings)]


def _bands(source, settings):
    """Group complete tile rows into polar bands and their exact complement."""
    window = source.window
    lat = source.grid.latitude.values
    if lat.ndim != 1:
        raise ValueError("Polar bands require a rectilinear grid")
    cuts = sorted({w.y for w in _tiles(window, source, settings)} | {window.bottom})
    south, north = (min(cuts, key=lambda y: abs(lat[min(y, len(lat) - 1)] - edge))
                    for edge in (-60, 60))
    lo, hi = sorted((south, north))

    def band(a, b):
        return Window(a, window.x, b, window.right)

    poles = [band(a, b) for a, b in ((hi, window.bottom), (window.y, lo)) if a < b]
    return poles, [band(lo, hi)] if lo < hi else []


def batches(span, source, settings):
    """Schedule actual UTC labels newest first, skipping empty periods and preserving gaps."""
    left, right = source.times.searchsorted([span.start, span.stop])
    times = source.times[left:right]
    if not len(times):
        raise ValueError(f"No observed timestamps in the scheduled range for line {span.line}")
    start, stop = times[0].normalize(), times[-1].normalize() + _DAY
    if span.kind == _FIVE_YEARS:
        while stop > start:
            first = max(start, pd.Timestamp(year=(stop - _DAY).year - 4, month=1, day=1))
            a, b = times.searchsorted([first, stop])
            if a < b:
                yield Batch(first, stop, source.window)
            stop = first
        return

    periods = times.to_period(_PERIODS[span.kind]).unique()[::-1]
    bands = _bands(source, settings) if span.kind == _POLAR else [[source.window]]
    for year in periods.year.unique():
        for windows in bands:
            for period in periods[periods.year == year]:
                for window in windows:
                    yield Batch(max(start, period.start_time), min(stop, (period + 1).start_time), window)


def split(batch, source, settings):
    """Bisect at year, month or day boundaries before falling back to individual tiles."""
    left, right = source.times.searchsorted([batch.start, batch.stop])
    if left == right:
        return ()
    first, last = source.times[left].normalize(), source.times[right - 1].normalize()
    if first.year != last.year:
        cut = pd.Timestamp(year=(first.year + last.year + 1) // 2, month=1, day=1)
    elif first.month != last.month:
        cut = pd.Timestamp(year=first.year, month=(first.month + last.month + 1) // 2, day=1)
    elif first != last:
        cut = first + _DAY * (((last - first).days + 1) // 2)
    else:
        tiles = _tiles(batch.window, source, settings)
        return tuple(Batch(batch.start, batch.stop, w) for w in tiles) if len(tiles) > 1 else ()
    return Batch(cut, batch.stop, batch.window), Batch(batch.start, cut, batch.window)
