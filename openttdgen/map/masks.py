from __future__ import annotations

import math
import multiprocessing
import os
from dataclasses import dataclass

from . import mvt
from .pmtiles import Archive
from .project import Projection
from .raster import (
    Grid,
    bounds_of,
    bridge_diagonals,
    draw_polyline,
    fill_rings,
    stamp_bounds,
)

# kind=address in this layer is a point, not a footprint.
BUILDING_KINDS = frozenset({"building", "building_part"})

# Leaves out military and quarry, which are mostly open land.
BUILT_UP_LANDUSE = frozenset({
    "residential", "commercial", "industrial", "retail", "farmyard",
    "school", "university", "college", "kindergarten",
    "hospital", "pedestrian", "railway", "platform",
})

GREEN_LANDUSE = frozenset({
    "farmland", "meadow", "grass", "grassland", "scrub", "forest", "wood",
    "park", "garden", "allotments", "village_green", "cemetery", "orchard",
    "vineyard", "heath", "nature_reserve", "recreation_ground", "pitch",
    "playground", "wetland", "sand", "beach",
})

# Wooded land only. green also covers farmland and meadow.
TREE_LANDUSE = frozenset({"forest", "wood"})

# The sea is ocean, strait and bay, not water. Pools, fountains and reefs
# stay out.
WATER_AREA_KINDS = frozenset({
    "water", "ocean", "strait", "bay", "river", "lake", "canal", "basin",
    "reservoir", "pond", "riverbank", "dock", "harbour",
})

# Standing water, leveled flat. Other water may step downhill. Plain water is
# the generic natural=water polygon, usually a lake.
STILL_WATER_KINDS = frozenset({
    "water", "ocean", "strait", "bay", "lake", "basin", "reservoir", "pond",
    "dock", "harbour",
})

# Streams and ditches are much narrower than a tile and would cover the map.
WATER_LINE_KINDS = frozenset({"river", "canal"})
WATER_LINE_KINDS_ALL = frozenset({"river", "canal", "stream", "ditch", "drain"})

# path is pedestrian only. rail and aeroway are not roads.
ROAD_KINDS = frozenset({"highway", "major_road", "minor_road", "other"})
# Service roads are driveways and parking aisles, dropped by default.
EXCLUDED_ROAD_DETAIL = frozenset({"service"})

# Preset -> (kinds kept, extra kind_details dropped). Named after the smallest
# class kept: all streets, major is tertiary and up, main is primary and
# secondary, highway is motorways only.
ROAD_PRESETS = {
    "all": (ROAD_KINDS, frozenset()),
    "major": (frozenset({"highway", "major_road"}), frozenset()),
    "main": (frozenset({"highway", "major_road"}),
             frozenset({"tertiary", "tertiary_link"})),
    "highway": (frozenset({"highway"}), frozenset()),
}

LAYERS = ("buildings", "landuse", "water", "roads")


@dataclass
class MaskSet:
    projection: Projection
    buildings: Grid
    built_up: Grid
    green: Grid
    water: Grid
    roads: Grid | None = None
    trees: Grid | None = None
    still: Grid | None = None

    @property
    def names(self) -> tuple[str, ...]:
        base = ["buildings", "built_up", "green", "water"]
        for extra in ("roads", "trees", "still"):
            if getattr(self, extra) is not None:
                base.append(extra)
        return tuple(base)

    def grids(self) -> dict[str, Grid]:
        return {name: getattr(self, name) for name in self.names}

    def urban(self) -> Grid:
        return self.buildings.union(self.built_up)

    def summary(self) -> str:
        lines = [self.projection.describe()]
        mx, _my = self.projection.meters_per_tile
        km2_per_tile = (mx * mx) / 1e6
        for name, grid in self.grids().items():
            n = grid.count_nonzero()
            lines.append("  %-10s %9d tiles  %5.2f%%  %8.1f km2"
                         % (name, n, 100 * n / len(grid.data), n * km2_per_tile))
        return "\n".join(lines)


def _new_grid(projection: Projection) -> Grid:
    return Grid(projection.size_x, projection.size_y)


_LAYER_SET = frozenset(LAYERS)
_GRID_NAMES = ("buildings", "built_up", "green", "water", "still", "roads", "trees",
               "water_lines")


@dataclass(frozen=True)
class _Job:
    path: str
    projection: Projection
    water_lines: frozenset[str]
    road_kinds: frozenset[str]
    road_drop_details: frozenset[str]
    thinning: bool
    named_waterways: bool = False


# Per-process state. Each worker reads through its own archive handle.
_job: _Job | None = None
_archive: Archive | None = None


def _start_worker(job: _Job, archive: Archive | None = None) -> None:
    global _job, _archive
    _job = job
    _archive = archive if archive is not None else Archive(job.path)


def _tile_window(projection: Projection, z: int, x: int, y: int,
                 extent: int = 4096) -> tuple[int, int, int, int]:
    """The grid rectangle a source tile lands on, plus one tile of margin."""
    axx, axy, bx, ayx, ayy, by = projection.mvt_transform(z, x, y, extent)
    xs, ys = [], []
    for px, py in ((0, 0), (extent, 0), (0, extent), (extent, extent)):
        xs.append(axx * px + axy * py + bx)
        ys.append(ayx * px + ayy * py + by)
    return (max(0, math.floor(min(xs)) - 1), max(0, math.floor(min(ys)) - 1),
            min(projection.size_x, math.ceil(max(xs)) + 1),
            min(projection.size_y, math.ceil(max(ys)) + 1))


def _plan(tiles, projection: Projection) -> list:
    """Group tiles into bands of grid neighbors, each with the window it paints."""
    placed = []
    for z, x, y in tiles:
        x0, y0, x1, y1 = _tile_window(projection, z, x, y)
        if x1 > x0 and y1 > y0:
            placed.append(((y0 + y1, x0 + x1), (z, x, y), (x0, y0, x1, y1)))
    placed.sort()
    per_band = max(1, int(math.sqrt(len(placed))))
    tasks = []
    for i in range(0, len(placed), per_band):
        band = placed[i:i + per_band]
        x0 = min(w[0] for _, _, w in band)
        y0 = min(w[1] for _, _, w in band)
        x1 = max(w[2] for _, _, w in band)
        y1 = max(w[3] for _, _, w in band)
        tasks.append(([t for _, t, _ in band], (x0, y0, x1 - x0, y1 - y0)))
    return tasks


def _rasterize_band(task) -> tuple:
    """Rasterize one band into grids the size of its window."""
    tiles, (x0, y0, w, h) = task
    job, archive = _job, _archive
    grids = {name: Grid(w, h) for name in _GRID_NAMES}
    if job.thinning:
        grids["everything"] = Grid(w, h)
    for z, x, y in tiles:
        body = archive.tile(z, x, y)
        if body is None:
            continue
        for name, layer in mvt.decode_tile(body, layers=_LAYER_SET).items():
            axx, axy, bx, ayx, ayy, by = job.projection.mvt_transform(z, x, y, layer.extent)
            t = (axx, axy, bx - x0, ayx, ayy, by - y0)
            if name == "buildings":
                _rasterize_buildings(layer, grids["buildings"], t)
            elif name == "landuse":
                _rasterize_landuse(layer, grids["built_up"], grids["green"],
                                   grids["trees"], t)
            elif name == "water":
                _rasterize_water(layer, grids["water"], grids["still"],
                                 grids["water_lines"], t, job.water_lines,
                                 job.named_waterways)
            elif name == "roads":
                _rasterize_roads(layer, grids["roads"], t, job.road_kinds,
                                 job.road_drop_details)
                if job.thinning:
                    _rasterize_roads(layer, grids["everything"], t)
    blocks = {name: bytes(g.data) for name, g in grids.items() if g.count_nonzero()}
    return (x0, y0, w, h), len(tiles), blocks


def _paint(grid: Grid, window: tuple[int, int, int, int], block: bytes) -> None:
    """OR a band's window into the grid. Neighboring windows overlap."""
    x0, y0, w, h = window
    width, data = grid.width, grid.data
    if x0 == 0 and w == width:
        start, end = y0 * width, (y0 + h) * width
        merged = (int.from_bytes(data[start:end], "little")
                  | int.from_bytes(block, "little"))
        data[start:end] = merged.to_bytes(end - start, "little")
        return
    for r in range(h):
        row = block[r * w:(r + 1) * w]
        if row.count(0) == w:
            continue
        start = (y0 + r) * width + x0
        merged = (int.from_bytes(data[start:start + w], "little")
                  | int.from_bytes(row, "little"))
        data[start:start + w] = merged.to_bytes(w, "little")


def build_masks(
    archive: Archive,
    projection: Projection,
    zoom: int = 15,
    water_lines: frozenset[str] = WATER_LINE_KINDS,
    road_kinds: frozenset[str] = ROAD_KINDS,
    road_drop_details: frozenset[str] = frozenset(),
    progress=None,
    workers: int | None = None,
    named_waterways: bool = False,
    town_waterways: bool = True,
) -> MaskSet:
    """Rasterize the source tiles covering the projection bounds, in parallel."""
    thinning = road_kinds != ROAD_KINDS or bool(road_drop_details)
    job = _Job(str(archive.path), projection, water_lines, road_kinds,
               road_drop_details, thinning, named_waterways)
    tasks = _plan(archive.tiles_in_bounds(zoom, projection.bounds), projection)
    total = sum(len(tiles) for tiles, _ in tasks)

    grids = {name: _new_grid(projection) for name in _GRID_NAMES}
    if thinning:
        # The full network, merged back into settled land after all tiles are read.
        grids["everything"] = _new_grid(projection)

    if workers is None:
        workers = os.cpu_count() or 1
    workers = max(1, min(workers, len(tasks)))

    def merge(results) -> None:
        done = 0
        for window, count, blocks in results:
            for name, block in blocks.items():
                _paint(grids[name], window, block)
            done += count
            if progress is not None:
                progress(done, total)

    if workers == 1:
        _start_worker(job, archive)
        merge(map(_rasterize_band, tasks))
    else:
        with multiprocessing.Pool(workers, initializer=_start_worker,
                                  initargs=(job,)) as pool:
            merge(pool.imap_unordered(_rasterize_band, tasks))

    lines = grids["water_lines"]
    if not town_waterways:
        lines = lines.difference(grids["buildings"].union(grids["built_up"]))
    water = grids["water"].union(lines)

    # The game needs two tiles where a river bends corner to corner.
    bridge_diagonals(water)

    roads = grids["roads"]
    if thinning:
        # Presets thin only the countryside. Built-up landuse covers whole
        # blocks, so it keeps the side streets that footprints would miss.
        roads =roads.union(grids["everything"].intersection(
            grids["buildings"].union(grids["built_up"])))

    return MaskSet(projection=projection, buildings=grids["buildings"],
                   built_up=grids["built_up"], green=grids["green"],
                   water=water, roads=roads, trees=grids["trees"],
                   still=grids["still"])


def _project(parts, t):
    axx, axy, bx, ayx, ayy, by = t
    return [[(axx * px + axy * py + bx, ayx * px + ayy * py + by)
             for px, py in part] for part in parts]


def _rasterize_buildings(layer, grid: Grid, t) -> None:
    for feature in layer:
        if feature.type != mvt.POLYGON:
            continue
        if feature.attributes.get("kind") not in BUILDING_KINDS:
            continue
        if not feature.geometry:
            continue
        parts = _project(feature.geometry, t)
        x0, y0, x1, y1 = bounds_of(parts)
        # A sub-tile footprint would scan-fill to nothing.
        if x1 - x0 < 2.0 and y1 - y0 < 2.0:
            stamp_bounds(grid, x0, y0, x1, y1)
        else:
            fill_rings(grid, parts)


def _rasterize_landuse(layer, built_up: Grid, green: Grid, trees: Grid,
                       t) -> None:
    for feature in layer:
        if feature.type != mvt.POLYGON:
            continue
        kind = feature.attributes.get("kind")
        if kind in BUILT_UP_LANDUSE:
            target = built_up
        elif kind in GREEN_LANDUSE:
            target = green
        else:
            continue
        if not feature.geometry:
            continue
        rings = _project(feature.geometry, t)
        fill_rings(target, rings)
        if kind in TREE_LANDUSE:
            fill_rings(trees, rings)


def _rasterize_water(layer, grid: Grid, still: Grid, lines: Grid, t,
                     line_kinds: frozenset[str], named_only: bool = False) -> None:
    for feature in layer:
        kind = feature.attributes.get("kind")
        if feature.type == mvt.POLYGON:
            if kind not in WATER_AREA_KINDS or not feature.geometry:
                continue
            rings = _project(feature.geometry, t)
            fill_rings(grid, rings)
            if kind in STILL_WATER_KINDS:
                fill_rings(still, rings)
        elif feature.type == mvt.LINESTRING:
            if kind not in line_kinds or not feature.geometry:
                continue
            if named_only and not feature.attributes.get("name"):
                continue
            for part in _project(feature.geometry, t):
                draw_polyline(lines, part)


def _rasterize_roads(layer, grid: Grid, t,
                     kinds: frozenset[str] = ROAD_KINDS,
                     drop_details: frozenset[str] = frozenset()) -> None:
    for feature in layer:
        if feature.type != mvt.LINESTRING:
            continue
        if feature.attributes.get("kind") not in kinds:
            continue
        detail = feature.attributes.get("kind_detail")
        if detail in drop_details or detail in EXCLUDED_ROAD_DETAIL:
            continue
        if not feature.geometry:
            continue
        for part in _project(feature.geometry, t):
            draw_polyline(grid, part)
