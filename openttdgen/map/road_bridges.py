from __future__ import annotations

import multiprocessing
import os

from . import mvt
from .masks import EXCLUDED_ROAD_DETAIL, ROAD_KINDS, _paint, _plan, _project
from .pmtiles import Archive
from .project import Projection
from .raster import Grid, draw_polyline

# Roads carry is_bridge from this zoom up.
MIN_BRIDGE_ZOOM = 12
# Meters per map tile up to which a zoom is read. Coarser maps need less detail.
ZOOM_BY_SCALE = ((25.0, 15), (50.0, 14), (100.0, 13))

_LAYERS = frozenset({"roads"})

# Per-process state, as in masks.
_archive: Archive | None = None
_projection: Projection | None = None
_kinds: frozenset[str] = ROAD_KINDS
_drop_details: frozenset[str] = frozenset()


def bridge_zoom(archive: Archive, projection: Projection) -> int:
    scale = max(projection.meters_per_tile)
    zoom = MIN_BRIDGE_ZOOM
    for limit, candidate in ZOOM_BY_SCALE:
        if scale <= limit:
            zoom = candidate
            break
    return max(MIN_BRIDGE_ZOOM, min(zoom, archive.header.max_zoom))


def _start_worker(path: str, projection: Projection, kinds: frozenset[str],
                  drop_details: frozenset[str], archive: Archive | None = None) -> None:
    global _archive, _projection, _kinds, _drop_details
    _archive = archive if archive is not None else Archive(path)
    _projection = projection
    _kinds = kinds
    _drop_details = drop_details


def is_road_bridge(feature, kinds: frozenset[str] = ROAD_KINDS,
                   drop_details: frozenset[str] = frozenset()) -> bool:
    attributes = feature.attributes
    detail = attributes.get("kind_detail")
    return (feature.type == mvt.LINESTRING
            and bool(attributes.get("is_bridge"))
            and attributes.get("kind") in kinds
            and detail not in drop_details
            and detail not in EXCLUDED_ROAD_DETAIL)


def _rasterize_band(task) -> tuple:
    tiles, (x0, y0, w, h) = task
    grid = Grid(w, h)
    for z, x, y in tiles:
        body = _archive.tile(z, x, y)
        if body is None:
            continue
        layer = mvt.decode_tile(body, layers=_LAYERS).get("roads")
        if layer is None:
            continue
        axx, axy, bx, ayx, ayy, by = _projection.mvt_transform(z, x, y, layer.extent)
        t = (axx, axy, bx - x0, ayx, ayy, by - y0)
        for feature in layer:
            if not is_road_bridge(feature, _kinds, _drop_details) or not feature.geometry:
                continue
            for part in _project(feature.geometry, t):
                draw_polyline(grid, part)
    block = bytes(grid.data) if grid.count_nonzero() else None
    return (x0, y0, w, h), len(tiles), block


def build_bridge_mask(archive: Archive, projection: Projection, zoom: int | None = None,
                      workers: int | None = None, progress=None,
                      kinds: frozenset[str] = ROAD_KINDS,
                      drop_details: frozenset[str] = frozenset()) -> Grid:
    if zoom is None:
        zoom = bridge_zoom(archive, projection)
    tasks = _plan(archive.tiles_in_bounds(zoom, projection.bounds), projection)
    total = sum(len(tiles) for tiles, _ in tasks)
    grid = Grid(projection.size_x, projection.size_y)

    if workers is None:
        workers = os.cpu_count() or 1
    workers = max(1, min(workers, len(tasks)))

    def merge(results) -> None:
        done = 0
        for window, count, block in results:
            if block is not None:
                _paint(grid, window, block)
            done += count
            if progress is not None:
                progress(done, total)

    if workers == 1:
        _start_worker(str(archive.path), projection, kinds, drop_details, archive)
        merge(map(_rasterize_band, tasks))
    else:
        with multiprocessing.Pool(workers, initializer=_start_worker,
                                  initargs=(str(archive.path), projection, kinds,
                                            drop_details)) as pool:
            merge(pool.imap_unordered(_rasterize_band, tasks))
    return grid
