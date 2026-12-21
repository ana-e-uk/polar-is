"""Gather NetCDF points with basic backend slices and paired NumPy indexing."""

import numpy as np


def _box(points):
    return tuple(slice(int(a.min()), int(a.max()) + 1) for a in points)


def _volume(box):
    return int(np.prod([s.stop - s.start for s in box]))


def _slices(variable, points, options, strategy):
    """Pick a single read for small or compact selections and group distant points by chunk."""
    small = options.get("small_bytes", 256 * 1024)
    maximum = options.get("max_slice_bytes", 32 * 1024 * 1024)
    density = options.get("dense_fraction", .75)
    if not 0 <= small <= maximum or maximum < 8 or not 0 < density <= 1:
        raise ValueError("Invalid access.netcdf_reads settings")
    item = variable.dtype.itemsize
    full = tuple(slice(0, n) for n in variable.shape)
    if strategy == "whole" or strategy == "auto" and variable.nbytes <= small:
        yield full, slice(None)
        return
    box = _box(points)
    size = _volume(box)
    if strategy == "box" or strategy == "auto" and size * item <= maximum and (
        size * item <= small or len(points[0]) >= size * density
    ):
        yield box, slice(None)
        return
    chunks = list(variable.encoding.get("chunksizes") or (16, 128, 256))
    while np.prod(chunks) * item > maximum:
        axis = int(np.argmax(chunks))
        chunks[axis] = (chunks[axis] + 1) // 2
    ids = np.ravel_multi_index(tuple(p // c for p, c in zip(points, chunks)),
                               tuple((n+c-1)//c for n, c in zip(variable.shape, chunks)))
    order = np.argsort(ids, kind="stable")
    groups = np.split(order, np.flatnonzero(np.diff(ids[order])) + 1)
    # One compressed chunk is the minimum unit the backend can decompress.
    if strategy == "auto" and size * item <= maximum:
        touched = np.prod([(s.stop-1)//c - s.start//c + 1 for s, c in zip(box, chunks)])
        if len(groups) >= density * touched:
            yield box, slice(None)
            return
    for group in groups:
        yield _box(tuple(p[group] for p in points)), group


def read_points(variable, points, options, *, strategy="auto"):
    """Read one field without making a Cartesian product of sparse coordinate lists."""
    if variable.dims != ("timestamp", "y", "x"):
        variable = variable.transpose("timestamp", "y", "x")
    result = np.empty(len(points[0]), dtype=float)
    for box, indices in _slices(variable, points, options, strategy):
        local = tuple(p[indices] - s.start for p, s in zip(points, box))
        result[indices] = variable.variable[box].values[local]
    return result
