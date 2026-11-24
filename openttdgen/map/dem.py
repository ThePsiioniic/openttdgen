"""Elevation from AWS Terrain Tiles, resampled onto the OpenTTD grid.

Terrarium PNGs, meters = R * 256 + G + B / 256 - 32768, cached on disk by z/x/y.
"""
from __future__ import annotations

import math
import multiprocessing
import urllib.error
import urllib.request
from array import array
from dataclasses import dataclass
from pathlib import Path

from . import png
from .pmtiles import lonlat_to_tile, tile_to_lonlat
from .project import Projection

TERRARIUM_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
TILE_PIXELS = 256

DEFAULT_METERS_PER_LEVEL = 50.0

DEFAULT_MIN_LEVEL = 3
DEFAULT_MAX_LEVEL = 240
SEA_LEVEL_METERS = 0.0
N_SETTLE_PASSES = 30
ABSOLUTE_MAX_HEIGHT = 8848.86   # Mt. Everest


class DEMError(Exception):
    pass


def zoom_for(projection: Projection) -> int:
    meters_per_tile = projection.meters_per_tile[0]
    center_lat = (projection.bounds[1] + projection.bounds[3]) / 2.0
    equator = 2 * math.pi * 6378137.0
    for z in range(1, 16):
        resolution = equator * math.cos(math.radians(center_lat)) / (TILE_PIXELS << z)
        if resolution <= meters_per_tile:
            return z
    return 15


@dataclass
class ElevationField:
    projection: Projection
    meters: list[float]
    tiles_fetched: int
    tiles_cached: int

    def __len__(self) -> int:
        return len(self.meters)

    def range(self) -> tuple[float, float]:
        return min(self.meters), max(self.meters)

    def summary(self) -> str:
        low, high = self.range()
        return ("elevation %.0f..%.0f m over %d tiles (%d fetched, %d cached)"
                % (low, high, len(self.meters), self.tiles_fetched, self.tiles_cached))


class TerrainTiles:

    def __init__(self, cache_dir: str | Path = "demcache",
                 url: str = TERRARIUM_URL, timeout: float = 30.0) -> None:
        self.cache_dir = Path(cache_dir)
        self.url = url
        self.timeout = timeout
        self.fetched = 0
        self.cached = 0

    def _path(self, z: int, x: int, y: int) -> Path:
        return self.cache_dir / str(z) / str(x) / ("%d.png" % y)

    def raw(self, z: int, x: int, y: int) -> bytes:
        path = self._path(z, x, y)
        if path.exists():
            self.cached += 1
            return path.read_bytes()
        request = urllib.request.Request(
            self.url.format(z=z, x=x, y=y),
            headers={"User-Agent": "openttdgen/0.1"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = response.read()
        except urllib.error.URLError as exc:
            raise DEMError("could not fetch %d/%d/%d: %s" % (z, x, y, exc)) from exc
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".part")
        partial.write_bytes(data)
        partial.replace(path)
        self.fetched += 1
        return data

    def heights(self, z: int, x: int, y: int) -> list[float]:
        width, height, channels, pixels = png.decode(self.raw(z, x, y))
        if width != TILE_PIXELS or height != TILE_PIXELS:
            raise DEMError("expected a %dx%d tile, got %dx%d"
                           % (TILE_PIXELS, TILE_PIXELS, width, height))
        out = [0.0] * (width * height)
        for i in range(width * height):
            base = i * channels
            out[i] = min((pixels[base] * 256.0 + pixels[base + 1]
                      + pixels[base + 2] / 256.0 - 32768.0), ABSOLUTE_MAX_HEIGHT)
        return out


def _grid_box(projection: Projection, zoom: int, tx: int, ty: int):
    # All four corners, since a diagonal map turns the tile 45 degrees.
    corners = [projection.lonlat_to_grid(
                   *tile_to_lonlat(zoom, tx, ty, px, py, TILE_PIXELS))
               for px, py in ((0, 0), (TILE_PIXELS, 0),
                              (0, TILE_PIXELS), (TILE_PIXELS, TILE_PIXELS))]
    gx_lo, gx_hi = min(c[0] for c in corners), max(c[0] for c in corners)
    gy_lo, gy_hi = min(c[1] for c in corners), max(c[1] for c in corners)
    if (gx_hi < 0 or gy_hi < 0
            or gx_lo >= projection.size_x or gy_lo >= projection.size_y):
        return None
    return gx_lo, gx_hi, gy_lo, gy_hi


def _sample_tile(projection: Projection, zoom: int, tx: int, ty: int,
                 box, heights, grid: list[float]) -> None:
    gx_lo, gx_hi, gy_lo, gy_hi = box
    scale = 1 << zoom
    size_x, size_y = projection.size_x, projection.size_y
    for gx in range(max(0, int(gx_lo)), min(size_x, int(gx_hi) + 1)):
        for gy in range(max(0, int(gy_lo)), min(size_y, int(gy_hi) + 1)):
            lon, lat = projection.grid_to_lonlat(gx + 0.5, gy + 0.5)
            # Position inside this DEM tile, in pixels.
            world_x = (lon + 180.0) / 360.0 * scale
            world_y = ((1.0 - math.asinh(math.tan(math.radians(lat)))
                        / math.pi) / 2.0) * scale
            px = math.floor((world_x - tx) * TILE_PIXELS)
            py = math.floor((world_y - ty) * TILE_PIXELS)
            if 0 <= px < TILE_PIXELS and 0 <= py < TILE_PIXELS:
                grid[gy * size_x + gx] = heights[py * TILE_PIXELS + px]


# One TerrainTiles per worker process, set up by _start_worker.
_worker_tiles: TerrainTiles | None = None


def _start_worker(cache_dir: str, url: str, timeout: float) -> None:
    global _worker_tiles
    _worker_tiles = TerrainTiles(cache_dir, url, timeout)


def _decode(job: tuple[int, int, int]) -> tuple:
    zoom, tx, ty = job
    tiles = _worker_tiles
    before = tiles.fetched
    # An array pickles as one block, a list of floats does not.
    return tx, ty, tiles.fetched > before, array("d", tiles.heights(zoom, tx, ty))


def sample_elevation(projection: Projection, tiles: TerrainTiles | None = None,
                     zoom: int | None = None, progress=None,
                     workers: int = 1) -> ElevationField:
    tiles = tiles or TerrainTiles()
    if zoom is None:
        zoom = zoom_for(projection)

    min_lon, min_lat, max_lon, max_lat = projection.bounds
    x0, y0 = lonlat_to_tile(min_lon, max_lat, zoom)
    x1, y1 = lonlat_to_tile(max_lon, min_lat, zoom)
    needed = [(tx, ty)
              for tx in range(min(x0, x1), max(x0, x1) + 1)
              for ty in range(min(y0, y1), max(y0, y1) + 1)]

    # Skip tiles outside a diagonal map before fetching them.
    boxes = {}
    for tx, ty in needed:
        box = _grid_box(projection, zoom, tx, ty)
        if box is not None:
            boxes[tx, ty] = box
    done = len(needed) - len(boxes)
    if progress is not None and done:
        progress(done, len(needed))

    grid = [0.0] * projection.num_tiles

    def sample(results) -> None:
        nonlocal done
        for tx, ty, fetched, heights in results:
            if fetched is not None:
                if fetched:
                    tiles.fetched += 1
                else:
                    tiles.cached += 1
            _sample_tile(projection, zoom, tx, ty, boxes[tx, ty], heights, grid)
            done += 1
            if progress is not None:
                progress(done, len(needed))

    workers = max(1, min(workers, len(boxes)))
    if workers == 1:
        sample((tx, ty, None, tiles.heights(zoom, tx, ty)) for tx, ty in boxes)
    else:
        # Workers fetch with their own TerrainTiles. This one only keeps count.
        with multiprocessing.Pool(workers, initializer=_start_worker,
                                  initargs=(str(tiles.cache_dir), tiles.url,
                                            tiles.timeout)) as pool:
            sample(pool.imap_unordered(_decode, [(zoom, tx, ty) for tx, ty in boxes]))

    return ElevationField(projection=projection, meters=grid,
                          tiles_fetched=tiles.fetched, tiles_cached=tiles.cached)


def to_levels(field: ElevationField, max_height: int = 30,
              meters_per_level: float | None = None,
              base_meters: float | None = None,
              min_level: int = DEFAULT_MIN_LEVEL,
              sea_level_meters: float | None = SEA_LEVEL_METERS,
              ) -> tuple[list[int], float, float]:
    """Quantize meters at a fixed step, not stretched to fit the range.

    Returns (levels, base, step).
    """
    low, high = field.range()
    # Clamp to sea level so a deep sea or nodata pixel cannot set the base,
    # unless the whole region lies below it, like the Dead Sea.
    floor = low
    if sea_level_meters is not None and high > sea_level_meters:
        floor = max(low, sea_level_meters)
    base = floor if base_meters is None else base_meters
    if meters_per_level is None:
        meters_per_level = DEFAULT_METERS_PER_LEVEL
    if meters_per_level <= 0:
        raise DEMError("meters_per_level must be positive")
    if not 0 <= min_level <= max_height:
        raise DEMError("min_level must be between 0 and max_height")

    # min_level lifts land off height 0, which the game floods. The ceiling stays.
    span =max_height - min_level
    levels = [0] * len(field.meters)
    for i, meters in enumerate(field.meters):
        meters = max(meters, floor)
        value = int(round((meters - base) / meters_per_level))
        value = 0 if value < 0 else (min(value, span))
        levels[i] = value + min_level
    return levels, base, meters_per_level