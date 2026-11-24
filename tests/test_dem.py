from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen.map import png
from openttdgen.map.dem import (
    DEFAULT_METERS_PER_LEVEL,
    TILE_PIXELS,
    ElevationField,
    TerrainTiles,
    sample_elevation,
    to_levels,
)
from openttdgen.map.project import Projection
from openttdgen.scenario.terrain import count_slope_breaks, enforce_slope_limit

BOUNDS = (9.10, 48.70, 9.20, 48.80)


# PNG

def build_png(width: int, height: int, rows: list[bytes], color: int = 2,
              filters: list[int] | None = None) -> bytes:
    """Assemble a PNG from already-filtered scanlines."""
    filters = filters or [0] * height
    raw = b"".join(bytes([f]) + row for f, row in zip(filters, rows, strict=True))

    def chunk(kind: bytes, payload: bytes) -> bytes:
        body = kind + payload
        return (struct.pack(">I", len(payload)) + body
                + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))

    return (png.PNG_MAGIC
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, color, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def test_paeth_filter() -> None:
    rows = [bytes([10, 10, 10]), bytes([5, 5, 5])]
    _w, _h, _c, pixels = png.decode(build_png(1, 2, rows, filters=[0, 4]))
    assert list(pixels) == [10, 10, 10, 15, 15, 15]


# Terrarium decoding

class FakeTiles(TerrainTiles):
    """Serves a constant-elevation tile without touching the network."""

    def __init__(self, meters: float = 300.0) -> None:
        super().__init__(cache_dir="unused")
        self.meters = meters

    def raw(self, z, x, y):  # pragma: no cover - never called
        raise AssertionError("should not fetch")

    def heights(self, z, x, y):
        return [self.meters] * (TILE_PIXELS * TILE_PIXELS)


def test_terrarium_encoding() -> None:
    tiles = TerrainTiles(cache_dir="unused")
    row = bytes([128, 100, 0]) * TILE_PIXELS
    tiles.raw = lambda z, x, y: build_png(TILE_PIXELS, TILE_PIXELS,
                                          [row] * TILE_PIXELS)
    heights = tiles.heights(12, 0, 0)
    assert len(heights) == TILE_PIXELS * TILE_PIXELS
    assert heights[0] == pytest.approx(100.0)


# Levels

def field_from(values: list[float], size: int) -> ElevationField:
    proj = Projection.for_bounds(BOUNDS, size=size, crop_to_square=False)
    return ElevationField(projection=proj, meters=values,
                          tiles_fetched=0, tiles_cached=0)


def test_default_step_is_a_fixed_number_of_meters() -> None:
    step = DEFAULT_METERS_PER_LEVEL
    field = field_from([0.0, 2 * step, 5 * step, 40 * step], 2)
    levels, base, used = to_levels(field, max_height=30, min_level=0)
    assert used == step
    assert base == 0.0
    assert levels == [0, 2, 5, 30], "quantized by the step, clamped at the limit"


# The flood floor

def test_the_lowest_ground_is_lifted_off_sea_level() -> None:
    """OpenTTD floods land at height 0 from any sea touching it."""
    from openttdgen.map.dem import DEFAULT_MIN_LEVEL
    step = DEFAULT_METERS_PER_LEVEL
    levels, _base, _step = to_levels(field_from([0.0, step, 2 * step], 2),
                                     max_height=30)
    assert DEFAULT_MIN_LEVEL >= 1
    assert min(levels) == DEFAULT_MIN_LEVEL


# Slopes


def test_enforce_slope_limit_shaves_a_spike() -> None:
    levels = [0] * 25
    levels[12] = 7                       # a lone tower in the middle
    changed = enforce_slope_limit(levels, 5)
    assert changed > 0
    assert count_slope_breaks(levels, 5, 5) == 0
    assert levels[12] == 1, "lowered to one step above its neighbors"


def test_sample_elevation_covers_every_tile_of_a_diagonal_map() -> None:
    """A DEM tile arrives turned 45 degrees, so its footprint needs all four
    corners.
    """
    proj = Projection.for_bounds(BOUNDS, size=32, crop_to_square=False,
                                 diagonal=True)
    field = sample_elevation(proj, tiles=FakeTiles(412.0), zoom=12)
    assert len(field) == proj.num_tiles
    assert field.range() == (412.0, 412.0), "some tiles were never sampled"


# The sea floor. min_level is explicit, so the expected levels do not follow
# DEFAULT_MIN_LEVEL.

def test_a_deep_sea_does_not_decide_the_scale_for_the_land() -> None:
    """Without a floor the sea bed would spend the height budget."""
    step = DEFAULT_METERS_PER_LEVEL
    field = field_from([-2000.0, 0.0, 5 * step, 10 * step], 2)
    levels, base, _step = to_levels(field, max_height=30, min_level=1)
    assert base == 0.0
    assert levels[1:] == [1, 6, 11], "land keeps its relief"
    assert levels[0] == 1, "the sea bed sits on the floor"


def test_worker_processes_sample_the_same_field_as_one(tmp_path: Path) -> None:
    from openttdgen.map.pmtiles import lonlat_to_tile

    zoom = 12
    proj = Projection.for_bounds(BOUNDS, size=48, crop_to_square=False)
    x0, y0 = lonlat_to_tile(BOUNDS[0], BOUNDS[3], zoom)
    x1, y1 = lonlat_to_tile(BOUNDS[2], BOUNDS[1], zoom)
    # Rows climb 1 m each from a per-tile base, so a swapped tile or row shows.
    for n, tx in enumerate(range(min(x0, x1), max(x0, x1) + 1)):
        for ty in range(min(y0, y1), max(y0, y1) + 1):
            rows = [bytes([128, (i + 10 * n) % 256, 0]) * TILE_PIXELS
                    for i in range(TILE_PIXELS)]
            path = tmp_path / str(zoom) / str(tx) / ("%d.png" % ty)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(build_png(TILE_PIXELS, TILE_PIXELS, rows))

    one = sample_elevation(proj, tiles=TerrainTiles(cache_dir=tmp_path), zoom=zoom)
    many = sample_elevation(proj, tiles=TerrainTiles(cache_dir=tmp_path), zoom=zoom,
                            workers=2)

    assert many.meters == one.meters
    assert len(set(one.meters)) > 1
    assert many.tiles_cached == one.tiles_cached > 1 and many.tiles_fetched == 0
