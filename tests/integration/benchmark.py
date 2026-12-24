"""Reproduce isolated calibration, validation and read measurements on real inputs."""

from collections import Counter
from contextlib import redirect_stdout
import json
from pathlib import Path
import resource
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from storage.ingest_data.estimate import estimate_file, preview_ingestion
from storage.ingest_data.product_partitions import _read_jsonl
from storage.limits import storage_bytes
from storage.query_data import reads
from storage.query_data.executor import execute_plan
from storage.query_data.query_data import plan_query
from .local_data import CARRA, ERA, POLICY, extract, ingest, query, record, source_path, store


# Keep the validation windows separate from the January calibration data.
CASES = {
    "era_1": (ERA, "01", 1, slice(121, 241), slice(0, 240)),
    "era_4": (ERA, "01", 4, slice(121, 241), slice(0, 240)),
    "era_12": (ERA, "01", 12, slice(121, 241), slice(0, 240)),
    "carra_1": (CARRA, "01", 1, slice(None), slice(None)),
    "era_validation": (ERA, "04", 7, slice(121, 241), slice(240, 720)),
    "carra_validation": (CARRA, "04", 3, slice(None), slice(None)),
    "era_month": (ERA, "04", 30, slice(121, 241), slice(0, 240)),
    "era_global": (ERA, "04", 1, slice(None), slice(None)),
}


def query_metrics(s, request):
    """Measure planned products and decoded NetCDF selections, including guard reads."""
    counts = Counter()
    original = reads._slices

    def tracked(variable, *args):
        for box, indices in original(variable, *args):
            counts["slices"] += 1
            counts["decoded_field_bytes"] += reads._volume(box) * variable.dtype.itemsize
            counts["whole_fields"] += int(reads._volume(box) == variable.size)
            yield box, indices

    start = perf_counter()
    plan = plan_query(request, s)
    planned = perf_counter()
    with patch.object(reads, "_slices", tracked):
        groups = execute_plan(plan, s).groups
    end = perf_counter()
    inputs = Counter()
    for coverage in plan.coverage.groups:
        for sel in coverage.layout.selections:
            for ref in sel.inputs:
                row = coverage.group.blocks[ref.block]
                inputs[f"{row['temporal_resolution']}/{row['coarseness_factor']}"] += 1
    return dict(function=request["function"], time_unit=request["time_unit"],
                factor=request["coarseness_factor"], plan_ms=round(1000*(planned-start), 2),
                execute_ms=round(1000*(end-planned), 2), selections=inputs,
                partitions=sum(len(g.source.partition_ids) for g in groups), reads=counts,
                outputs=sum(g.data[request["variable"]].size for g in groups))


def incremental_metrics(s, path, row):
    """Compare the discarded preview with the actual storage change."""
    policy = {k: v for k, v in row.items() if k != "file_paths"}
    before = storage_bytes(s)
    with redirect_stdout(sys.stderr):
        predicted = preview_ingestion(path, policy, settings=s)
        assert storage_bytes(s) == before
        actual = ingest(s, row)
    assert predicted["storage_delta_bytes"] == actual["storage_delta_bytes"]
    return dict(preview=predicted, actual_delta_bytes=actual["storage_delta_bytes"])


def report(case):
    key, month, days, y, x = CASES[case]
    start = f"2025-{month}-01"
    with TemporaryDirectory() as work:
        root = Path(work)
        s = store(root / "data")
        data = extract(key, start, f"2025-{month}-{days:02}", y, x)
        path = root / "input.nc"
        row = record(path, data, key)
        prediction = estimate_file(path, row["temporal_resolution"], row,
                                   grid_name="era5" if key == ERA else "carra-east")
        before = perf_counter()
        with redirect_stdout(sys.stderr):
            ingest(s, row)
        elapsed = perf_counter() - before
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform != "darwin":
            peak *= 1024
        products = Counter()
        for item in _read_jsonl(s.product_index):
            products[f"{item['temporal_resolution']}/{item['coarseness_factor']}"] += item["size_bytes"]
        components = dict(
            products=sum(products.values()),
            continuation=sum(f.stat().st_size for f in (root / "data/support").rglob("*.nc")),
            grid_and_buckets=sum(f.stat().st_size for folder in (s.grids_dir, s.bucket_lookup_dir)
                                 for f in folder.iterdir() if f.is_file()),
        )
        total = storage_bytes(s)
        components["indexes"] = total - sum(components.values())
        assert components["indexes"] > 0
        metrics = []
        if case == "era_month":
            for fn in ("get-data", "timeseries", "heatmap", "find-time", "find-area"):
                q = query(function=fn, time_start=start, time_end="2025-04-30", time_unit="Day")
                if fn.startswith("find"):
                    q.update(predicate="gt", filter_value=500)
                metrics.append(query_metrics(s, q))
            for factor in (1, 4):
                metrics.append(query_metrics(s, query(time_unit="Hour", time_start=start,
                                                       time_end=start, coarseness_factor=factor)))
        if case == "carra_validation":
            lat, lon = (float(data[k][480, 220]) for k in ("latitude", "longitude"))
            q = query(dataset=key, time_unit="Source", time_start=start, time_end=start,
                      additional_parameters=row["additional_parameters"],
                      region=dict(west=lon-.1, east=lon+.1, south=lat-.1, north=lat+.1))
            metrics.append(query_metrics(s, q))
            metrics.append(query_metrics(s, dict(q, coarseness_factor=4)))
        rewrites = {}
        if case == "era_4":
            rewrites["replay"] = incremental_metrics(s, path, row)
            extra = extract(key, "2025-01-03", "2025-01-06", y, x)
            next_path = root / "overlap.nc"
            rewrites["overlap"] = incremental_metrics(s, next_path, record(next_path, extra))
        return dict(input_bytes=path.stat().st_size, seconds=round(elapsed, 3),
                    peak_process_bytes=peak, managed_bytes=total, breakdown=components,
                    product_bytes=products, ratio=round(total/path.stat().st_size, 3),
                    predicted_bytes=prediction["estimated_added_bytes"],
                    predicted_seconds=prediction["estimated_seconds"], queries=metrics,
                    rewrites=rewrites)


def compare_retention(key):
    """Time the same 2025 crop with and without explicit native retention in fresh stores."""
    if key == ERA:
        data = extract(key, "2025-01-01", "2025-01-07", slice(121, 241), slice(0, 240))
        origin = None
    else:
        data = extract(key, "2025-01-01", "2025-01-03", slice(528, 872), slice(0, 348))
        origin = (528, 0)
    policies = {
        "default": POLICY,
        "retain_2025": [dict(level, years=[2025]) if "years" in level else level for level in POLICY],
    }
    results = {name: dict(seconds=[]) for name in policies}
    with TemporaryDirectory() as work:
        root = Path(work)
        row = record(root / "sample.nc", data, key, origin=origin)
        for repeat in range(3):
            for name in (reversed(policies) if repeat % 2 else policies):
                s = store(root / f"{repeat}-{name}")
                with redirect_stdout(sys.stderr):
                    start = perf_counter()
                    published = ingest(s, dict(row, levels=policies[name]))
                    elapsed = perf_counter() - start
                result = results[name]
                result["seconds"].append(round(elapsed, 3))
                result["managed_bytes"] = published["managed_bytes_after"]
    for result in results.values():
        result["median_seconds"] = median(result["seconds"])
    return results


def benchmark():
    """Run one fresh interpreter per case so peak RSS does not leak between cases."""
    rows = {}
    for name in CASES:
        output = subprocess.check_output([sys.executable, "-B", "-m", "tests.integration.benchmark", name])
        rows[name] = json.loads(output)
    files = {k: estimate_file(source_path(k), cadence, grid_name=grid)
             for k, cadence, grid in [(ERA, "1H", "era5"), (CARRA, "3H", "carra-east")]}
    return dict(policy=POLICY, runs=rows, full_file_estimates=files,
                comparison={key: compare_retention(key) for key in (ERA, CARRA)})


if __name__ == "__main__":
    print(json.dumps(report(sys.argv[1]) if len(sys.argv) > 1 else benchmark(), indent=2))
