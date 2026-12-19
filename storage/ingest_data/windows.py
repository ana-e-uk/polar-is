"""Refine canonical bucket windows without duplicating a source cell.

Bucket bounds are conservative. A series owns an exact half-open rectangle on
the native grid. A crop cutting an existing series splits its files inside the
staged store. Block fingerprints let us verify the intersection even when the
only retained values are daily sums.
"""

import hashlib
import math
from contextlib import ExitStack
from dataclasses import dataclass
from itertools import pairwise

import numpy as np
import xarray as xr

from storage.bucket_lookup import read_bucket_lookup
from storage.ingest_data.downloaded_manifest import _write_jsonl_atomically
from storage.ingest_data.product_partitions import (
    _read_jsonl,
    dataset_variant_identity,
    write_product_partitions,
)


@dataclass(frozen=True, order=True)
class Window:
    y: int
    x: int
    bottom: int
    right: int

    @classmethod
    def of(cls, row):
        y, x = row["grid_y_start"], row["grid_x_start"]
        ny, nx = row["shape"]
        return cls(y, x, y + ny, x + nx)

    def apply(self, row):
        return dict(
            row,
            grid_y_start=self.y,
            grid_x_start=self.x,
            shape=[self.bottom - self.y, self.right - self.x],
        )

    def intersection(self, other):
        y, x = max(self.y, other.y), max(self.x, other.x)
        bottom, right = min(self.bottom, other.bottom), min(self.right, other.right)
        if y < bottom and x < right:
            return Window(y, x, bottom, right)

    def subtract(self, other):
        """Return disjoint strips around the intersection."""
        cut = self.intersection(other)
        if not cut:
            return [self]
        strips = [
            Window(self.y, self.x, cut.y, self.right),
            Window(cut.bottom, self.x, self.bottom, self.right),
            Window(cut.y, self.x, cut.bottom, cut.x),
            Window(cut.y, cut.right, cut.bottom, self.right),
        ]
        return [w for w in strips if w.y < w.bottom and w.x < w.right]

    def slices(self, parent, factor=1):
        def span(start, stop, origin):
            if (start - origin) % factor:
                raise ValueError("Window cuts through a retained hierarchy cell")
            return slice((start - origin) // factor, math.ceil((stop - origin) / factor))

        return span(self.y, self.bottom, parent.y), span(self.x, self.right, parent.x)


def bucket_parts(info, settings):
    """Keep each hierarchy cell whole, even at a geographic bucket boundary."""
    rect = Window.of(info)
    if info["grid_type"] == "projected":
        # Projected bucket bounding boxes overlap. They remain lookup filters,
        # while native x/y intersections below determine exact ownership.
        return [rect]
    step = math.lcm(*settings.supported_coarseness_factors)
    ys, xs = {rect.y, rect.bottom}, {rect.x, rect.right}
    path = settings.bucket_lookup_dir / f"{info['grid_id']}.jsonl"
    for bucket in read_bucket_lookup(path):
        for edge in (bucket.grid_y_start, bucket.grid_y_stop):
            y = edge // step * step
            if rect.y < y < rect.bottom:
                ys.add(y)
        for edge in (bucket.grid_x_start, bucket.grid_x_stop):
            x = edge // step * step
            if rect.x < x < rect.right:
                xs.add(x)
    return [
        Window(y, x, bottom, right)
        for y, bottom in pairwise(sorted(ys))
        for x, right in pairwise(sorted(xs))
    ]


def _digest(array):
    return hashlib.blake2b(array.tobytes(), digest_size=16).digest()


def _blocks(field, step):
    """One fingerprint per independently splittable block, including edge cells."""
    ny, nx = field.shape
    return np.array(
        [
            [_digest(field[y : y + step, x : x + step]) for x in range(0, nx, step)]
            for y in range(0, ny, step)
        ],
        dtype="V16",
    )


def _save_blocks(root, row, blocks):
    # One binary array per month, in the sorted order of the observation keys.
    path = (root / row["relative_path"]).with_suffix(".npy")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".partial.npy")
    np.save(temporary, blocks, allow_pickle=False)
    temporary.replace(path)
    row["block_path"] = path.relative_to(root).as_posix()
    row["block_bytes"] = path.stat().st_size


def new_indices(array, row, root):
    """Validate replayed values, returning just the observations new to support."""
    previous = row["observations"]
    step = row["block_size"]
    blocks = {}
    if "block_path" in row:
        saved = np.load(root / row["block_path"], mmap_mode="r", allow_pickle=False)
        blocks.update(zip(sorted(previous), saved, strict=True))
    selected = []
    stamps = array.get_index("timestamp")
    offset = 0
    for size in array.chunksizes.get("timestamp", (len(stamps),)):
        chunk = array.isel(timestamp=slice(offset, offset + size)).values
        for i, values in enumerate(chunk, offset):
            field = np.array(values, dtype="<f8", copy=True)
            field[np.isnan(field)] = np.nan
            key = stamps[i].isoformat()
            if not row.get("verification_level") and max(field.shape) > step:
                fingerprints = _blocks(field, step)
                digest = _digest(fingerprints).hex()
                blocks[key] = fingerprints
            else:
                digest = _digest(field).hex()
            if key not in previous:
                previous[key] = digest
                selected.append(i)
            elif previous[key] != digest:
                raise ValueError(f"Conflicting observation at {key}")
        offset += size
    if selected and blocks:
        _save_blocks(root, row, np.stack([blocks[k] for k in sorted(blocks)]))
    return selected


def _split_fingerprints(row, parent, children, products, root, stack):
    """Read native values only if their retention replaced the block sidecar."""
    if level := row.get("verification_level"):
        product = next(
            p for p in products
            if p["temporal_resolution"] == level and p["coarseness_factor"] == 1
            and p["time_start"][:7] == row["month"]
        )
        data = stack.enter_context(xr.open_dataset(root / product["relative_path"], chunks={}))
        for child, info in children.items():
            y, x = child.slices(parent)
            info["observations"] = {}
            new_indices(data[row["variable"]].isel(y=y, x=x), info, root)
            if info["observations"].keys() != row["observations"].keys():
                raise ValueError("Retained native product is missing observations")
        return

    if "block_path" not in row:
        raise ValueError("Crop must align to the stored spatial blocks")
    blocks = np.load(root / row["block_path"], mmap_mode="r", allow_pickle=False)
    for child, info in children.items():
        y, x = child.slices(parent, row["block_size"])
        part = blocks[:, y, x]
        if part.shape[1:] == (1, 1):
            hashes = [a.tobytes().hex() for a in part]
            info.pop("block_path")
            info.pop("block_bytes")
        else:
            hashes = [_digest(a).hex() for a in part]
            _save_blocks(root, info, part)
        info["observations"] = dict(zip(sorted(row["observations"]), hashes, strict=True))


def split_series(parent, children, history, rows, settings):
    """Replace the parent with exact slices of existing support and products."""
    from storage.ingest_data.incremental import _save_month, source_identity

    root = settings.products_dir.parent
    partitions = _read_jsonl(settings.product_index)
    old = [p for p in partitions if p["series_id"] == history[0]["series_id"]]
    written = []
    for row in history:
        with ExitStack() as stack:
            stats = stack.enter_context(xr.open_dataset(root / row["relative_path"], chunks={}))
            parts = {child: child.apply(row) for child in children}
            for info in parts.values():
                series = info["series_id"] = source_identity(info)
                info["relative_path"] = f"support/{series}/{row['month']}.nc"
            _split_fingerprints(row, parent, parts, old, root, stack)
            for child, info in parts.items():
                y, x = child.slices(parent)
                _save_month(stats.isel(y=y, x=x), info, settings)
                rows.append(info)
        rows.remove(row)
        (root / row["relative_path"]).unlink()
        if "block_path" in row:
            (root / row["block_path"]).unlink()
    for product in old:
        factor = product["coarseness_factor"]
        with xr.open_dataset(root / product["relative_path"], chunks={}) as data:
            for child in children:
                info = child.apply(history[0])
                info["series_id"] = source_identity(info)
                y, x = child.slices(parent, factor)
                written.extend(
                    write_product_partitions(
                        data.isel(y=y, x=x), info,
                        grid_id=info["grid_id"],
                        grid_shape=info["shape"],
                        time_unit=product["temporal_resolution"],
                        temporal_resolution=product["cadence"],
                        coarseness_factor=factor,
                        settings=settings,
                    )
                )
        (root / product["relative_path"]).unlink()
    if old:
        kept = [
            p for p in _read_jsonl(settings.product_index)
            if p["series_id"] != history[0]["series_id"]
        ]
        _write_jsonl_atomically(settings.product_index, kept)
    return written


def partition_input(info, rows, settings):
    """Split only intersecting windows. A timestamp never has two owners."""
    variant = dataset_variant_identity(info)[0]
    existing = {}
    for row in rows:
        if row["variable"] != info["variable"] or dataset_variant_identity(row)[0] != variant:
            continue
        if row["grid_id"] != info["grid_id"]:
            raise ValueError("Conflicting canonical grid")
        if row["phase_seconds"] != info["phase_seconds"]:
            raise ValueError("Inconsistent native timestamp alignment")
        existing.setdefault(Window.of(row), []).append(row)

    uncovered = bucket_parts(info, settings)
    matched, written = [], []
    for parent, history in existing.items():
        cut = parent.intersection(Window.of(info))
        if not cut:
            continue
        if cut != parent:
            children = [cut, *parent.subtract(cut)]
            written.extend(split_series(parent, children, history, rows, settings))
        matched.append(cut)
        uncovered = [piece for w in uncovered for piece in w.subtract(cut)]
    return sorted(matched + uncovered), written
