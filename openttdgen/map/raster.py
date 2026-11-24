"""Byte rasters, gzipped on disk, and the scan conversion that fills them."""
from __future__ import annotations

import gzip
import math
import operator
import struct
from pathlib import Path

from ..util.pgm import write_pgm

GRID_MAGIC = b"OTGGRID1"


class RasterError(Exception):
    pass


class Grid:

    __slots__ = ("data", "height", "width")

    def __init__(self, width: int, height: int, data: bytearray | None = None) -> None:
        if width <= 0 or height <= 0:
            raise RasterError("grid must have positive dimensions")
        self.width = width
        self.height = height
        if data is None:
            self.data = bytearray(width * height)
        else:
            if len(data) != width * height:
                raise RasterError("data is %d bytes, expected %d"
                                  % (len(data), width * height))
            self.data = data

    # Access

    def get(self, x: int, y: int) -> int:
        return self.data[y * self.width + x]

    def set(self, x: int, y: int, value: int = 1) -> None:
        self.data[y * self.width + x] = value

    def count_nonzero(self) -> int:
        return len(self.data) - self.data.count(0)

    def fill_rect(self, x0: int, y0: int, x1: int, y1: int, value: int = 1) -> None:
        x0 = max(0, x0)
        y0 = max(0, y0)
        x1 = min(self.width, x1)
        y1 = min(self.height, y1)
        if x1 <= x0 or y1 <= y0:
            return
        run = bytes([value]) * (x1 - x0)
        data = self.data
        width = self.width
        for y in range(y0, y1):
            start = y * width + x0
            data[start:start + (x1 - x0)] = run

    # Combination

    def union(self, other: Grid) -> Grid:
        return self._combine(other, operator.or_)

    def intersection(self, other: Grid) -> Grid:
        return self._combine(other, operator.and_)

    def difference(self, other: Grid) -> Grid:
        return self._combine(other, lambda a, b: a & ~b)

    def _combine(self, other: Grid, op) -> Grid:
        if (self.width, self.height) != (other.width, other.height):
            raise RasterError("grid sizes differ: %dx%d vs %dx%d"
                              % (self.width, self.height, other.width, other.height))
        a = int.from_bytes(self.data, "little")
        b = int.from_bytes(other.data, "little")
        return Grid(self.width, self.height,
                    bytearray(op(a, b).to_bytes(len(self.data), "little")))

    # Resampling

    def downsample(self, factor: int) -> Grid:
        if factor < 1:
            raise RasterError("factor must be >= 1")
        if factor == 1:
            return Grid(self.width, self.height, bytearray(self.data))
        out_w = (self.width + factor - 1) // factor
        out_h = (self.height + factor - 1) // factor
        out = Grid(out_w, out_h)
        data = self.data
        for oy in range(out_h):
            y0 = oy * factor
            y1 = min(self.height, y0 + factor)
            row = oy * out_w
            for ox in range(out_w):
                x0 = ox * factor
                x1 = min(self.width, x0 + factor)
                best = 0
                for y in range(y0, y1):
                    chunk = data[y * self.width + x0:y * self.width + x1]
                    m = max(chunk)
                    if m > best:
                        best = m
                        if best == 255:
                            break
                out.data[row + ox] = best
        return out

    # Persistence

    def save(self, path: str | Path) -> None:
        header = GRID_MAGIC + struct.pack("<II", self.width, self.height)
        with gzip.open(path, "wb", compresslevel=6) as fh:
            fh.write(header)
            fh.write(self.data)

    @classmethod
    def load(cls, path: str | Path) -> Grid:
        with gzip.open(path, "rb") as fh:
            header = fh.read(len(GRID_MAGIC) + 8)
            if header[:len(GRID_MAGIC)] != GRID_MAGIC:
                raise RasterError("not a grid file: %s" % path)
            width, height = struct.unpack("<II", header[len(GRID_MAGIC):])
            return cls(width, height, bytearray(fh.read()))

    def to_pgm(self, path: str | Path, normalize: bool = True) -> None:
        data = self.data
        if normalize:
            table = bytes([0] + [255] * 255)
            data = bytes(data).translate(table)
        write_pgm(path, self.width, self.height, bytes(data))


# Scan conversion


def fill_rings(grid: Grid, rings, value: int = 1) -> None:
    height = grid.height
    buckets: dict[int, list[float]] = {}

    for ring in rings:
        for i in range(len(ring) - 1):
            x0, y0 = ring[i]
            x1, y1 = ring[i + 1]
            if y0 == y1:
                continue
            if y0 < y1:
                ya, xa, yb, xb = y0, x0, y1, x1
            else:
                ya, xa, yb, xb = y1, x1, y0, x0
            y_start = int(math.ceil(ya - 0.5))
            y_end = int(math.ceil(yb - 0.5)) - 1
            y_start = max(y_start, 0)
            y_end = min(y_end, height - 1)
            if y_end < y_start:
                continue
            slope = (xb - xa) / (yb - ya)
            for y in range(y_start, y_end + 1):
                crossing = xa + (y + 0.5 - ya) * slope
                bucket = buckets.get(y)
                if bucket is None:
                    buckets[y] = [crossing]
                else:
                    bucket.append(crossing)

    width = grid.width
    data = grid.data
    run = bytes([value])
    for y, crossings in buckets.items():
        crossings.sort()
        row = y * width
        for i in range(0, len(crossings) - 1, 2):
            xa = int(math.ceil(crossings[i] - 0.5))
            xb = int(math.ceil(crossings[i + 1] - 0.5))
            if xb <= 0 or xa >= width:
                continue
            xa = max(xa, 0)
            xb = min(xb, width)
            if xb > xa:
                data[row + xa:row + xb] = run * (xb - xa)


def stamp_bounds(grid: Grid, x0: float, y0: float, x1: float, y1: float,
                 value: int = 1) -> None:
    ix0 = int(math.floor(x0))
    iy0 = int(math.floor(y0))
    ix1 = int(math.floor(x1)) + 1
    iy1 = int(math.floor(y1)) + 1
    grid.fill_rect(ix0, iy0, ix1, iy1, value)


def draw_polyline(grid: Grid, points, value: int = 1) -> None:
    for i in range(len(points) - 1):
        _draw_segment(grid, points[i][0], points[i][1],
                      points[i + 1][0], points[i + 1][1], value)


def _draw_segment(grid: Grid, x0: float, y0: float, x1: float, y1: float,
                  value: int) -> None:
    """Bresenham, one axis per step. Roads and rivers join only along tile edges."""
    x, y = int(x0), int(y0)
    target_x, target_y = int(x1), int(y1)
    dx, dy = abs(target_x - x), abs(target_y - y)
    if dx + dy > 1 << 20:  # a degenerate coordinate, not a real line
        return
    step_x = 1 if target_x > x else -1
    step_y = 1 if target_y > y else -1
    error = dx - dy
    width, height = grid.width, grid.height
    data = grid.data
    while True:
        if 0 <= x < width and 0 <= y < height:
            data[y * width + x] = value
        if x == target_x and y == target_y:
            return
        doubled = 2 * error
        if doubled > -dy and x != target_x:
            error -= dy
            x += step_x
        else:
            error += dx
            y += step_y


def neighbor_counts(grid: Grid) -> bytes:
    width = grid.width
    size = len(grid.data)
    base = int.from_bytes(bytes(grid.data), "little")
    total = 0
    for shift in (1, -1, width, -width, width + 1, width - 1,
                  -width + 1, -width - 1):
        bits = shift * 8
        total += (base << bits) if bits > 0 else (base >> -bits)
    return total.to_bytes(size + 2 * width + 8, "little")[:size]


def erode(grid: Grid, rounds: int = 1, min_neighbors: int = 5) -> Grid:
    if rounds <= 0:
        return Grid(grid.width, grid.height, bytearray(grid.data))
    if not 1 <= min_neighbors <= 8:
        raise RasterError("min_neighbors must be 1..8")

    # A cell survives if it is set and has enough neighbors.
    table = bytes(1 if (value & 1) and (value >> 1) >= min_neighbors else 0
                  for value in range(256))
    out = Grid(grid.width, grid.height, bytearray(grid.data))
    width = grid.width
    for _ in range(rounds):
        counts = neighbor_counts(out)
        size = len(out.data)
        combined = (2 * int.from_bytes(counts, "little")
                    + int.from_bytes(bytes(out.data), "little"))
        packed = combined.to_bytes(size + 8, "little")[:size]
        out.data = bytearray(packed.translate(table))
        # Shifting wraps across row ends, so clear the side columns.
        for y in range(out.height):
            out.data[y * width] = 0
            out.data[y * width + width - 1] = 0
    return out


def _keeps_network(data: bytearray, tile: int, width: int) -> bool:
    height = len(data) // width
    x0, y0 = tile % width, tile // width

    def at(x: int, y: int) -> int:
        if 0 <= x < width and 0 <= y < height:
            return data[y * width + x]
        return 0

    neighbors = [(x0 + dx) + (y0 + dy) * width
                  for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))
                  if at(x0 + dx, y0 + dy)]
    if len(neighbors) <= 1:
        return True

    window = set()
    for dy in range(-2, 3):
        for dx in range(-2, 3):
            x, y = x0 + dx, y0 + dy
            if (dx or dy) and at(x, y):
                window.add(y * width + x)

    seen = {neighbors[0]}
    stack = [neighbors[0]]
    while stack:
        spot = stack.pop()
        sx = spot % width
        for step, keep in ((1, sx + 1 < width), (-1, sx > 0),
                           (width, True), (-width, True)):
            nxt = spot + step
            if keep and nxt in window and nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return all(spot in seen for spot in neighbors)


def thin_blocks(grid: Grid, max_rounds: int = 8) -> tuple[Grid, int]:
    """Break up solid 2x2 blocks, which look like courtyards rather than roads."""
    out = Grid(grid.width, grid.height, bytearray(grid.data))
    data = out.data
    width = out.width
    removed = 0

    for _ in range(max_rounds):
        blocks = []
        # Keep a margin so the 5x5 connectivity window always fits.
        for y in range(2, out.height - 2):
            row = y * width
            for x in range(2, width - 2):
                here = row + x
                if (data[here] and data[here + 1]
                        and data[here + width] and data[here + width + 1]):
                    blocks.append(here)
        if not blocks:
            break

        cut = 0
        for here in blocks:
            corners = (here, here + 1, here + width, here + width + 1)
            if not all(data[c] for c in corners):
                continue  # an earlier removal already broke this block up
            # Prefer the corner that carries least of the network.
            ranked = sorted(corners, key=lambda t: sum(
                1 for step in (1, -1, width, -width) if data[t + step]))
            for candidate in ranked:
                if _keeps_network(data, candidate, width):
                    data[candidate] = 0
                    cut += 1
                    break
        removed += cut
        if cut == 0:
            break

    return out, removed


def bridge_diagonals(grid: Grid, value: int = 1) -> int:
    """Join tiles that touch only at a corner, so the mask is 4-connected."""
    width, height = grid.width, grid.height
    data = grid.data
    added = 0

    def neighbors(spot: int, x: int) -> int:
        count = 0
        if x > 0 and data[spot - 1]:
            count += 1
        if x + 1 < width and data[spot + 1]:
            count += 1
        if spot >= width and data[spot - width]:
            count += 1
        if spot + width < len(data) and data[spot + width]:
            count += 1
        return count

    for y in range(height - 1):
        row = y * width
        for x in range(width):
            here = row + x
            if not data[here]:
                continue
            for dx in (1, -1):
                nx = x + dx
                if not 0 <= nx < width:
                    continue
                corner = here + width + dx
                if not data[corner]:
                    continue
                side = here + dx           # same row, next column
                below = here + width       # same column, next row
                if data[side] or data[below]:
                    continue               # already joined through a tile
                pick = (side if neighbors(side, nx) >= neighbors(below, x)
                        else below)
                data[pick] = value
                added += 1
    return added


def small_clusters(grid: Grid, min_size: int) -> list[int]:
    """Flat indices of tiles in a 4-connected run shorter than min_size."""
    if min_size <= 1:
        return []

    # Flatten to 0/1 so find() can skip empty runs at C speed.
    data = bytes(grid.data).translate(bytes([0] + [1] * 255))
    width, total = grid.width, len(data)
    seen = bytearray(total)
    small: list[int] = []

    start = data.find(1)
    while start != -1:
        here = start
        start = data.find(1, start + 1)
        if seen[here]:
            continue

        seen[here] = 1
        size = 1
        # Dropped once the run is known to be big enough to keep.
        cluster: list[int] | None = [here]
        frontier = [here]
        while frontier:
            tile = frontier.pop()
            x = tile % width
            neighbors = []
            if tile >= width:
                neighbors.append(tile - width)
            if tile + width < total:
                neighbors.append(tile + width)
            if x > 0:
                neighbors.append(tile - 1)
            if x + 1 < width:
                neighbors.append(tile + 1)
            for other in neighbors:
                if seen[other] or not data[other]:
                    continue
                seen[other] = 1
                size += 1
                frontier.append(other)
                if cluster is not None:
                    if size >= min_size:
                        cluster = None
                    else:
                        cluster.append(other)

        if cluster is not None:
            small.extend(cluster)

    return small


def count_blocks(grid: Grid) -> int:
    data = grid.data
    width = grid.width
    return sum(1 for y in range(grid.height - 1) for x in range(width - 1)
               if data[y * width + x] and data[y * width + x + 1]
               and data[(y + 1) * width + x] and data[(y + 1) * width + x + 1])


def bounds_of(parts) -> tuple[float, float, float, float]:
    xs_min = ys_min = float("inf")
    xs_max = ys_max = float("-inf")
    for part in parts:
        for x, y in part:
            xs_min = min(xs_min, x)
            xs_max = max(xs_max, x)
            ys_min = min(ys_min, y)
            ys_max = max(ys_max, y)
    return xs_min, ys_min, xs_max, ys_max