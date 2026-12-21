"""Compare warm NetCDF selection strategies on temporary compressed Stage 1 products."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np
import xarray as xr

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from storage.ingest_data.product_partitions import write_netcdf
from storage.query_data.reads import _slices, read_points
from polaris.config import get_settings


def benchmark(path, shape, repeats=7):
    rng = np.random.default_rng(42)
    values = rng.normal(size=shape)
    write_netcdf(xr.Dataset({"value": (("timestamp", "y", "x"), values)}), path)
    options = get_settings().access.get("netcdf_reads", {})
    width = shape[1]
    diagonal = np.linspace(0, width - 1, 64, dtype=int)
    selections = {
        "sparse": (np.full(64, 2), diagonal, diagonal),
        "compact": np.s_[:8, :16, :16],
        "dense": np.s_[:12, :width, :width],
    }
    for name, points in selections.items():
        if name != "sparse":
            points = tuple(a.ravel() for a in np.mgrid[points])
        expected = values[points]
        times = {k: [] for k in ("whole", "box", "chunks", "auto")}
        for _ in range(repeats + 1):
            for mode in rng.permutation(list(times)):
                with xr.open_dataset(path, cache=False, engine="h5netcdf") as ds:
                    var = ds.value
                    start = perf_counter()
                    result = read_points(var, points, options, strategy=mode)
                    times[mode].append((perf_counter() - start) * 1000)
                    np.testing.assert_array_equal(result, expected)
                    if mode == "auto":
                        calls = len(list(_slices(var, points, options, mode)))
        print(f"{values.nbytes // 1024:>6} KiB {name:>7}  " + "  ".join(
            f"{k} {np.median(v[1:]):7.2f}" for k, v in times.items()
        ) + f" ms  auto slices {calls}", flush=True)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        for n in (32, 256, 512):
            benchmark(Path(directory) / "test.nc", (16, n, n))
