"""Time disposable sparse NetCDF ingests and one-day queries with small and large catalogs."""

from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np
import pandas as pd

root = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(root), str(root / "tests")]
from test_access import query, settings_for_access
from test_ingestion_v1 import batch, levels

from storage.catalog import stable_128_bit_id
from storage.catalog_store import open_catalog
from storage.query_data.executor import execute_query
from storage.query_data.query_data import plan_query


def milliseconds(operation, repeats=1):
    times = []
    for _ in range(repeats):
        start = perf_counter()
        operation()
        times.append(1000 * (perf_counter() - start))
    return median(times)


def add_history(settings, tiles=1):
    """Add 12,000 synthetic catalog entries, keeping real NetCDF only for the newest query."""
    with open_catalog(settings, write=True) as catalog:
        row, = catalog.products()
        info, = catalog.support()
        for tile in range(tiles):
            x = tile * info["shape"][1]
            series = stable_128_bit_id(dict(tile=tile)) if tile else row["series_id"]
            catalog.save_series(row["dataset_variant_id"], dict(info, series_id=series, grid_x_start=x))
            for i in range(12000 // tiles):
                date = datetime(1000 + i // 12, 1 + i % 12, 1).isoformat()
                pid = stable_128_bit_id(dict(series=series, time=date))
                path = row["relative_path"].replace(row["partition_id"], pid)
                catalog.save_product(dict(row, series_id=series, partition_id=pid,
                                          relative_path=path, grid_x_start=x,
                                          grid_x_stop=x + info["shape"][1], time_start=date,
                                          time_end=date, time_ranges=[[date, date]]))


def measure(directory, *, tiles=0):
    settings = settings_for_access(directory)
    settings.combined_dataset["enabled"] = False
    policy = levels((1, "source")) if tiles else levels((1, "source"), (2, "source"), (4, "source"))

    def ingest(start, months):
        # The first adjacent pair establishes daily cadence in a deliberately sparse file.
        dates = pd.date_range("2020-01-01", periods=months, freq="MS").union(pd.date_range(start, periods=2))
        with redirect_stdout(StringIO()):
            batch(settings, directory / start, dates, 7, policy, cadence="1D")

    result = {}
    if tiles:
        ingest("2020-01-01", 1)
        add_history(settings, tiles)
    else:
        result["initial_ms"] = milliseconds(lambda: ingest("2020-01-01", 60))
        result["increment_ms"] = milliseconds(lambda: ingest("2020-01-02", 1))
    q = query(time_unit="Day", function="timeseries")
    with open_catalog(settings) as catalog:
        result["partitions"] = catalog.partition_count()
        if tiles:
            result["tiles"] = tiles
            variant = catalog.variables()[0]["dataset_variant_id"]
            for label, year in [("oldest", 1000), ("middle", 1000 + 500 // tiles), ("latest", 2020)]:
                def lookup(year=year):
                    return catalog.products(variant=variant, variable="temp", windows=[(0, 1, 0, 1)],
                                            start=f"{year}-01-01", stop=f"{year}-01-02")
                assert len(lookup()) == 1
                result[label + "_lookup_ms"] = milliseconds(lookup, 50)
    result["candidates"] = len(plan_query(q, settings, refine=False).index_records)
    np.testing.assert_allclose(execute_query(q, settings).groups[0].data.temp, 7)
    result["plan_ms"] = milliseconds(lambda: plan_query(q, settings, refine=False), 50)
    result["execute_ms"] = milliseconds(lambda: execute_query(q, settings), 12)
    result["catalog_bytes"] = settings.catalog_db.stat().st_size
    return result


if __name__ == "__main__":
    for tiles in (0, 1, 100):
        with TemporaryDirectory() as directory:
            runs = [measure(Path(directory) / str(i), tiles=tiles) for i in range(3)]
        print({k: round(median(r[k] for r in runs), 3) for k in runs[0]})
