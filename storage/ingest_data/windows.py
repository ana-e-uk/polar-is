"""Assign native source indices to fixed, nonoverlapping storage windows."""

import math
from dataclasses import dataclass
from itertools import pairwise

from storage.bucket_lookup import read_bucket_lookup


@dataclass(frozen=True)
class Window:
    """Half-open bounds in the original source grid."""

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

    def slices(self, parent):
        """Translate a contained window to positional indices in its parent."""
        return slice(self.y - parent.y, self.bottom - parent.y), slice(
            self.x - parent.x, self.right - parent.x
        )


def bucket_parts(info, grid_shape, settings):
    """Cut the full grid at aligned bucket edges, then select tiles touching this crop."""
    path = settings.bucket_lookup_dir / f"{info['grid_id']}.jsonl"
    yield from aligned_tiles(Window.of(info), grid_shape, read_bucket_lookup(path), settings)


def aligned_tiles(crop, grid_shape, buckets, settings):
    """Share the physical tile boundaries with read-only ingestion estimates."""
    step = math.lcm(*settings.supported_coarseness_factors)
    ny, nx = grid_shape
    ys, xs = {0, ny}, {0, nx}
    # Projected bucket rectangles may overlap. Their edges define cuts, never
    # multiple owners of the same cell. Only the true grid edge can be short.
    for bucket in buckets:
        for axis, cuts, size in (("y", ys, ny), ("x", xs, nx)):
            for side in ("start", "stop"):
                edge = getattr(bucket, f"grid_{axis}_{side}")
                if edge < size:
                    cuts.add(edge // step * step)
    for y, bottom in pairwise(sorted(ys)):
        for x, right in pairwise(sorted(xs)):
            tile = Window(y, x, bottom, right)
            overlap = tile.intersection(crop)
            if overlap:
                yield tile, overlap
