from __future__ import annotations

import array
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import config as configmod
from .map.masks import ROAD_PRESETS
from .map.pmtiles import Archive, PMTilesError
from .map.project import Projection
from .map.raster import Grid
from .map.road_bridges import bridge_zoom, build_bridge_mask
from .openttd.chunks import build_table_chunk, decode_record
from .openttd.container import ContainerError, resolve_level
from .openttd.savegame import Savegame
from .openttd.tiles import (
    MAP_FIELDS,
    MAX_TILE_HEIGHT,
    MP_INDUSTRY,
    MP_OBJECT,
    MP_RAILWAY,
    MP_STATION,
    MP_TUNNELBRIDGE,
    MP_VOID,
    MP_WATER,
    RESHAPEABLE,
    TILE_TYPE_NAMES,
    MapError,
)
from .scenario.bridges import (
    AXIS_X,
    DEFAULT_BRIDGE_TYPE,
    BridgeError,
    bridge_limits,
    build_bridge,
    build_tunnel,
    max_tunnel_length,
    plan_bridge,
    plan_tunnel,
    remove_bridge,
)
from .scenario.houses import renumber_town_tiles
from .scenario.plant import TOWN_CHUNK, check_map_size, plant_towns, reference_record
from .scenario.river_bridges import (
    DEFAULT_TOLERANCE,
    REAL_COVER,
    RiverBridgeError,
    RiverBridgePlan,
    apply_river_bridge,
    axis_name,
    find_missing_bridges,
    plan_river_bridge,
)
from .scenario.towns import TOWN_EDGE_MARGIN, Town
from .scenario.water import RIVER_M1, WATER_TYPE_BYTE
from .util.noise import cosmetic
from .util.pgm import read_pgm, write_pgm

SCN_SUFFIXES = (".scn", ".sav")
PGM_SUFFIXES = (".pgm",)
PMTILES_SUFFIXES = (".pmtiles",)
SCENARIO_SUFFIXES = (".yaml", ".yml")
# Tiles kept between two bridges that find_missing_bridges proposes.
DEFAULT_BRIDGE_SPACING = 4

MAX_TILES_PER_READ = 4096
MAX_RECORDS_PER_READ = 200
MAX_BRIDGES_PER_CALL = 500
DEFAULT_MAX_OPEN = 2

# Types whose town link is not in m2, so a renumber cannot reach it.
UNRENUMBERED_TILE_TYPES = (MP_STATION, MP_INDUSTRY, MP_OBJECT, MP_TUNNELBRIDGE)
UNFLOODABLE_TILE_TYPES = (MP_RAILWAY,) + UNRENUMBERED_TILE_TYPES

TILE_FIELDS = tuple(name for _, name, _ in MAP_FIELDS)

OVERVIEW_CHARS = {
    "void": " ", "clear": ".", "trees": "t", "water": "~", "road": "=",
    "house": "#", "railway": "+", "tunnelbridge": "B", "station": "S",
    "industry": "I", "object": "O",
}
# Ranking for stat=notable. The highest ranked tile in a block wins.
OVERVIEW_PRIORITY = ("void", "clear", "trees", "water", "road", "house",
                     "railway", "tunnelbridge", "station", "industry", "object")
HEIGHT_RAMP = "0123456789"
DEFAULT_OVERVIEW_COLS = 64
MAX_OVERVIEW_COLS = 192


def _priority_table() -> bytes:
    rank = {name: i for i, name in enumerate(OVERVIEW_PRIORITY)}
    table = bytearray(256)
    for kind, name in TILE_TYPE_NAMES.items():
        table[kind] = rank.get(name, 0)
    return bytes(table)


PRIORITY_TABLE = _priority_table()


def _reduce_blocks(data, width: int, height: int, factor: int,
                   how: str) -> tuple[list[int], int, int]:
    out_w = (width + factor - 1) // factor
    out_h = (height + factor - 1) // factor
    out: list[int] = []
    for oy in range(out_h):
        y0 = oy * factor
        y1 = min(height, y0 + factor)
        for ox in range(out_w):
            x0 = ox * factor
            x1 = min(width, x0 + factor)
            rows = [data[y * width + x0:y * width + x1] for y in range(y0, y1)]
            if how == "dominant":
                block = b"".join(rows)
                out.append(max(range(16), key=block.count))
            elif how == "max":
                out.append(max(max(r) for r in rows))
            elif how == "min":
                out.append(min(min(r) for r in rows))
            else:
                total = sum(sum(r) for r in rows)
                out.append(total // sum(len(r) for r in rows)
                           if how == "mean" else total)
    return out, out_w, out_h


class ScnError(Exception):
    pass


@dataclass
class Handle:
    name: str
    path: Path
    savegame: Savegame
    towns: list[dict] | None = None
    town_fields: list | None = None
    towns_edited: bool = False
    deleted: set[int] = field(default_factory=set)
    log: list[dict] = field(default_factory=list)
    blockers: dict[int, int] | None = None
    # Road bridges of the real map on the tile grid, from load_real_bridges.
    real_bridges: Grid | None = None

    @property
    def dirty(self) -> bool:
        return bool(self.log)


class ScnService:
    def __init__(self, roots=None, max_open: int = DEFAULT_MAX_OPEN) -> None:
        self.roots = [Path(r).expanduser().resolve() for r in (roots or [Path.cwd()])]
        self.max_open = max_open
        self.handles: dict[str, Handle] = {}
        self._counter = 0

    # Paths and handles

    def _resolve(self, path, must_exist: bool = True,
                 suffixes=SCN_SUFFIXES, want_dir: bool = False) -> Path:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = self.roots[0] / candidate
        candidate = candidate.resolve()
        for root in self.roots:
            if candidate == root or root in candidate.parents:
                break
        else:
            raise ScnError(
                "%s is outside the allowed roots (%s)"
                % (candidate, ", ".join(str(r) for r in self.roots)))
        if suffixes and candidate.suffix.lower() not in suffixes:
            raise ScnError("%s does not end in %s"
                           % (candidate, " or ".join(suffixes)))
        if must_exist:
            if want_dir and not candidate.is_dir():
                raise ScnError("no directory at %s" % candidate)
            if not want_dir and not candidate.is_file():
                raise ScnError("no file at %s" % candidate)
        return candidate

    def _handle(self, name: str) -> Handle:
        handle = self.handles.get(name)
        if handle is None:
            raise ScnError(
                "no open scenario %r (open: %s)"
                % (name, ", ".join(self.handles) or "none"))
        self.handles[name] = self.handles.pop(name)  # most recently used last
        return handle

    def _evict(self) -> None:
        while len(self.handles) >= self.max_open:
            for name, handle in self.handles.items():
                if not handle.dirty:
                    del self.handles[name]
                    break
            else:
                raise ScnError(
                    "%d scenarios are open and every one has unsaved changes; "
                    "save or close one first (open: %s)"
                    % (len(self.handles), ", ".join(self.handles)))

    def _describe(self, handle: Handle) -> dict:
        sg = handle.savegame
        out = {
            "handle": handle.name,
            "path": str(handle.path),
            "compression": sg.method,
            "savegame_version": sg.version,
            "minor_version": sg.minor,
            "chunks": len(sg.chunks),
            "dirty": handle.dirty,
            "pending_town_deletes": len(handle.deleted),
        }
        try:
            tiles = sg.map
            out["size_x"] = tiles.size_x
            out["size_y"] = tiles.size_y
            out["num_tiles"] = tiles.num_tiles
        except MapError as exc:
            out["map_error"] = str(exc)
        return out

    @staticmethod
    def _region(tiles, x: int, y: int, width: int, height: int) -> None:
        tiles.index(x, y)
        if width < 1 or height < 1:
            raise ScnError("width and height must be at least 1")
        tiles.index(x + width - 1, y + height - 1)

    # Session

    def list_scenarios(self, directory: str = ".") -> dict:
        root = self._resolve(directory, suffixes=None, want_dir=True)
        found = sorted(p for p in root.iterdir()
                       if p.suffix.lower() in SCN_SUFFIXES)
        return {"directory": str(root),
                "scenarios": [{"name": p.name, "bytes": p.stat().st_size}
                              for p in found]}

    def open_scn(self, path: str) -> dict:
        resolved = self._resolve(path)
        for handle in self.handles.values():
            if handle.path == resolved:
                return self._describe(self._handle(handle.name))
        self._evict()
        self._counter += 1
        name = "scn%d" % self._counter
        handle = Handle(name=name, path=resolved,
                        savegame=Savegame.load(resolved))
        self.handles[name] = handle
        return self._describe(handle)

    def list_open(self) -> dict:
        return {"open": [self._describe(h) for h in self.handles.values()],
                "max_open": self.max_open}

    def close_scn(self, handle: str, discard: bool = False) -> dict:
        h = self._handle(handle)
        if h.dirty and not discard:
            raise ScnError(
                "%s has %d unsaved changes; save it first or pass "
                "discard=true to throw them away" % (handle, len(h.log)))
        del self.handles[handle]
        return {"closed": handle, "discarded_changes": len(h.log) if discard else 0}

    def changes(self, handle: str) -> dict:
        h = self._handle(handle)
        pending = sorted(h.deleted)
        return {"handle": handle, "dirty": h.dirty, "changes": h.log,
                "pending_town_deletes": pending}

    # Reading

    def inspect_scn(self, handle: str) -> dict:
        h = self._handle(handle)
        out = self._describe(h)
        out["chunk_table"] = [
            {"id": c.label, "type": c.type_name, "bytes": len(c.body)}
            for c in h.savegame.chunks]
        if h.savegame.tail:
            out["trailing_bytes"] = len(h.savegame.tail)
        try:
            out["tile_types"] = h.savegame.map.type_histogram()
        except MapError as exc:
            out["map_error"] = str(exc)
        return out

    def read_chunk(self, handle: str, chunk_id: str, offset: int = 0,
                   limit: int = 20) -> dict:
        h = self._handle(handle)
        chunk = h.savegame.get(chunk_id)
        if chunk is None:
            raise ScnError("no chunk %r in %s" % (chunk_id, h.path.name))
        limit = max(1, min(limit, MAX_RECORDS_PER_READ))
        out = {"id": chunk.label, "type": chunk.type_name,
               "bytes": len(chunk.body)}
        if chunk.is_riff:
            window = chunk.body[offset:offset + limit * 16]
            out["hex"] = window.hex(" ", 4)
            out["truncated"] = offset + len(window) < len(chunk.body)
            return out

        fields = chunk.table_header()
        if fields is not None:
            out["fields"] = [f.describe() for f in fields]
        elements = [b for b in chunk.blocks() if not b.is_header]
        out["elements"] = len(elements)
        window = elements[offset:offset + limit]
        out["records"] = [
            decode_record(fields, b.data) if fields else b.data[:48].hex(" ")
            for b in window]
        out["offset"] = offset
        out["truncated"] = offset + len(window) < len(elements)
        return out

    def read_tiles(self, handle: str, x: int, y: int, width: int, height: int,
                   fields=None) -> dict:
        h = self._handle(handle)
        tiles = h.savegame.map
        fields = list(fields or ("type", "height"))
        unknown = [f for f in fields if f not in TILE_FIELDS]
        if unknown:
            raise ScnError("unknown tile fields %s; known: %s"
                           % (unknown, ", ".join(TILE_FIELDS)))
        missing = [f for f in fields if f not in tiles.arrays]
        if missing:
            raise ScnError("this savegame has no %s array" % ", ".join(missing))
        if width < 1 or height < 1:
            raise ScnError("width and height must be at least 1")
        if width * height > MAX_TILES_PER_READ:
            raise ScnError(
                "%d tiles asked for, limit is %d; read a smaller region"
                % (width * height, MAX_TILES_PER_READ))
        self._region(tiles, x, y, width, height)

        arrays = [tiles.arrays[f] for f in fields]
        rows = []
        for row in range(height):
            base = tiles.index(x, y + row)
            rows.append([[a[base + col] for a in arrays] for col in range(width)])
        out = {"x": x, "y": y, "width": width, "height": height,
               "fields": fields, "rows": rows}
        if "type" in fields:
            out["type_legend"] = {str(k << 4): v for k, v in TILE_TYPE_NAMES.items()}
        return out

    def height_stats(self, handle: str, x: int = 0, y: int = 0,
                     width: int = 0, height: int = 0) -> dict:
        h = self._handle(handle)
        tiles = h.savegame.map
        values = tiles.height.values
        if width or height:
            width = width or 1
            height = height or 1
            self._region(tiles, x, y, width, height)
            counts = Counter()
            for row in range(height):
                base = tiles.index(x, y + row)
                counts.update(values[base:base + width])
            region = {"x": x, "y": y, "width": width, "height": height}
        else:
            counts = Counter(values)
            region = {"x": 0, "y": 0,
                      "width": tiles.size_x, "height": tiles.size_y}
        total = sum(counts.values())
        weighted = sum(level * n for level, n in counts.items())
        return {"region": region, "tiles": total,
                "min": min(counts), "max": max(counts),
                "mean": round(weighted / total, 3) if total else 0,
                "histogram": {str(k): counts[k] for k in sorted(counts)}}

    def overview(self, handle: str, field: str = "type", x: int = 0, y: int = 0,
                 width: int = 0, height: int = 0,
                 cols: int = DEFAULT_OVERVIEW_COLS, stat: str = "max") -> dict:
        h = self._handle(handle)
        tiles = h.savegame.map
        if not 1 <= cols <= MAX_OVERVIEW_COLS:
            raise ScnError("cols must be 1..%d" % MAX_OVERVIEW_COLS)
        allowed = ("dominant", "notable") if field == "type" else ("max", "min", "mean")
        if stat == "max" and field == "type":
            stat = "dominant"
        if stat not in allowed:
            raise ScnError("stat for field %r must be one of %s"
                           % (field, ", ".join(allowed)))

        width = width or tiles.size_x - x
        height = height or tiles.size_y - y
        self._region(tiles, x, y, width, height)

        coverage = field not in ("type", "height")
        if coverage and field not in OVERVIEW_CHARS:
            raise ScnError(
                "field must be type, height, or a tile type to measure the "
                "coverage of: %s" % ", ".join(sorted(OVERVIEW_CHARS)))

        if field == "height":
            source = tiles.height.values
        else:
            source = tiles.type_nibbles()
            if coverage:
                wanted = next(k for k, n in TILE_TYPE_NAMES.items() if n == field)
                source = source.translate(
                    bytes(1 if i == wanted else 0 for i in range(256)))
            elif stat == "notable":
                source = source.translate(PRIORITY_TABLE)

        whole = (x, y, width, height) == (0, 0, tiles.size_x, tiles.size_y)
        if whole:
            data = source
        else:
            data = bytearray()
            for row in range(height):
                base = (y + row) * tiles.size_x + x
                data += source[base:base + width]

        factor = max(1, -(-max(width, height) // cols))
        how = "sum" if coverage else ("max" if stat == "notable" else stat)
        values, out_w, out_h = _reduce_blocks(data, width, height, factor, how)

        out = {"field": field, "stat": how,
               "region": {"x": x, "y": y, "width": width, "height": height},
               "factor": factor, "cols": out_w, "rows": out_h,
               "tiles_per_block": factor * factor}
        if field == "type":
            if stat == "notable":
                names = [OVERVIEW_PRIORITY[v] for v in values]
                note = ("each character is the most notable tile in its block, "
                        "not the commonest, so anything built shows up; at a "
                        "large factor that means almost every block does")
            else:
                names = [TILE_TYPE_NAMES.get(v, "clear") for v in values]
                note = "each character is the commonest tile in its block"
            chars = [OVERVIEW_CHARS.get(n, "?") for n in names]
            used = set(chars)
            out["legend"] = {OVERVIEW_CHARS[n]: n for n in OVERVIEW_PRIORITY
                             if OVERVIEW_CHARS[n] in used}
            out["note"] = note
        elif coverage:
            # Scaled to the busiest block, not to 100%. A town covers only a
            # few percent of a large block and would round to zero.
            peak = max(values)
            chars = [HEIGHT_RAMP[v * 9 // peak if peak else 0] for v in values]
            area = min(factor, width) * min(factor, height)
            out["peak_block"] = {"tiles": peak, "of": area,
                                 "percent": round(100 * peak / area, 2)}
            out["legend"] = {"0": "no %s" % field,
                             "9": "%.2f%% %s, the busiest block here"
                                  % (100 * peak / area, field)}
            out["note"] = ("digit is the share of the block that is %s, "
                           "relative to the busiest block in this region"
                           % field)
        else:
            lo, hi = min(values), max(values)
            span = hi - lo
            chars = [HEIGHT_RAMP[(v - lo) * 9 // span if span else 0]
                     for v in values]
            out["height_range"] = {"min": lo, "max": hi}
            out["legend"] = {"0": "height %d" % lo, "9": "height %d" % hi}
        out["map"] = ["".join(chars[r * out_w:(r + 1) * out_w])
                      for r in range(out_h)]
        return out

    def export_heights(self, handle: str, out_path: str) -> dict:
        h = self._handle(handle)
        target = self._resolve(out_path, must_exist=False, suffixes=PGM_SUFFIXES)
        tiles = h.savegame.map
        write_pgm(target, tiles.size_x, tiles.size_y, tiles.heights())
        return {"path": str(target), "width": tiles.size_x,
                "height": tiles.size_y}

    # Tile edits

    def _writable(self, handle: Handle):
        tiles = handle.savegame.map
        for required in ("type", "height"):
            if tiles.arrays[required].packed:
                raise MapError("%s is bit-packed in this savegame and cannot "
                               "be edited here" % required)
        return tiles

    def set_height_region(self, handle: str, x: int, y: int, width: int,
                          height: int, value: int) -> dict:
        h = self._handle(handle)
        tiles = self._writable(h)
        if not 0 <= value <= MAX_TILE_HEIGHT:
            raise ScnError("height %d out of range 0..%d"
                           % (value, MAX_TILE_HEIGHT))
        self._region(tiles, x, y, width, height)

        changed = skipped_void = 0
        risky: dict[int, int] = {}
        for row in range(height):
            base = tiles.index(x, y + row)
            for col in range(width):
                tile = base + col
                if tiles.is_void(tile):
                    skipped_void += 1
                    continue
                if tiles.height[tile] == value:
                    continue
                kind = tiles.tile_type(tile)
                if kind not in RESHAPEABLE:
                    risky[kind] = risky.get(kind, 0) + 1
                tiles.height[tile] = value
                changed += 1
        result = {"changed": changed, "skipped_void": skipped_void,
                  "reshaped_not_clear": self._named(risky)}
        h.log.append({"op": "set_height_region", "x": x, "y": y,
                      "width": width, "height": height, "value": value,
                      "changed": changed})
        return result

    def import_heights(self, handle: str, pgm_path: str,
                       max_height: int = 30) -> dict:
        h = self._handle(handle)
        tiles = self._writable(h)
        source = self._resolve(pgm_path, suffixes=PGM_SUFFIXES)
        width, height, data = read_pgm(source)
        if (width, height) != (tiles.size_x, tiles.size_y):
            raise ScnError(
                "heightmap is %dx%d but the map is %dx%d; sizes must match"
                % (width, height, tiles.size_x, tiles.size_y))
        changed, skipped_void, risky = tiles.import_heights(data, max_height)
        h.log.append({"op": "import_heights", "source": str(source),
                      "changed": changed})
        return {"changed": changed, "skipped_void": skipped_void,
                "reshaped_not_clear": self._named(risky)}

    def make_clear_region(self, handle: str, x: int, y: int, width: int,
                          height: int) -> dict:
        h = self._handle(handle)
        tiles = self._writable(h)
        self._region(tiles, x, y, width, height)

        cleared = skipped_void = 0
        for row in range(height):
            base = tiles.index(x, y + row)
            for col in range(width):
                tile = base + col
                if tiles.is_void(tile):
                    skipped_void += 1
                    continue
                tiles.make_clear(tile)
                cleared += 1
        h.blockers = None
        h.log.append({"op": "make_clear_region", "x": x, "y": y,
                      "width": width, "height": height, "cleared": cleared})
        return {"cleared": cleared, "skipped_void": skipped_void}

    def make_sea_region(self, handle: str, x: int, y: int, width: int,
                        height: int, level: int) -> dict:
        h = self._handle(handle)
        tiles = self._writable(h)
        if not 0 <= level <= MAX_TILE_HEIGHT:
            raise ScnError("level %d out of range 0..%d" % (level, MAX_TILE_HEIGHT))
        self._region(tiles, x, y, width, height)

        kinds = tiles.type_nibbles()
        rows = [tiles.index(x, y + row) for row in range(height)]
        found: Counter[int] = Counter()
        for base in rows:
            line = kinds[base:base + width]
            for kind in set(line):
                found[kind] += line.count(kind)
        blocked = {k: n for k, n in found.items() if k in UNFLOODABLE_TILE_TYPES}
        if blocked:
            raise ScnError(
                "the rectangle holds %s tiles, which have state outside the map "
                "arrays that flooding would orphan" % self._named(blocked))

        # Heights are corners, so the tiles just west and north slope into the sea.
        ring: list[int] = []
        if x > 0:
            ring += [tiles.index(x - 1, y + row) for row in range(max(-1, -y), height)]
        if y > 0:
            north = tiles.index(x, y - 1)
            ring += range(north, north + width)
        shore = sum(1 for t in ring if kinds[t] not in (MP_WATER, MP_VOID))

        run = bytes([level]) * width
        for base in rows:
            tiles.height.values[base:base + width] = run
            line = kinds[base:base + width]
            start = 0
            while start < width:
                end = line.find(MP_VOID, start)
                if end == -1:
                    end = width
                if start < end:
                    self._flood(tiles, base + start, base + end)
                start = end + 1

        replaced = {k: n for k, n in found.items() if k not in (MP_WATER, MP_VOID)}
        h.log.append({"op": "make_sea_region", "x": x, "y": y, "width": width,
                      "height": height, "level": level})
        return {"flooded": self._named(replaced),
                "water_releveled": found.get(MP_WATER, 0),
                "skipped_void": found.get(MP_VOID, 0),
                "shore_reshaped": shore}

    @staticmethod
    def _flood(tiles, start: int, end: int) -> None:
        count = end - start
        types = tiles.type.values
        types[start:end] = bytes(WATER_TYPE_BYTE | (t & 0x0F) for t in types[start:end])
        tiles.m1.values[start:end] = bytes([RIVER_M1]) * count
        tiles.m4.values[start:end] = bytes(cosmetic(t, tiles.size_x) & 0xFF
                                           for t in range(start, end))
        for name in ("m2", "m3", "m5", "m6", "m7", "m8"):
            arr = tiles.arrays.get(name)
            if arr is None or arr.packed:
                continue
            arr.values[start:end] = (bytes(count) if arr.width == 1
                                     else array.array("H", bytes(2 * count)))

    def set_tile(self, handle: str, x: int, y: int, fields: dict) -> dict:
        h = self._handle(handle)
        tiles = self._writable(h)
        tile = tiles.index(x, y)
        if tiles.is_void(tile):
            raise ScnError("tile (%d, %d) is void; writing to the map's outer "
                           "ring crashes the game" % (x, y))
        unknown = [k for k in fields if k not in TILE_FIELDS]
        if unknown:
            raise ScnError("unknown tile fields %s; known: %s"
                           % (unknown, ", ".join(TILE_FIELDS)))
        written = {}
        for name, value in fields.items():
            arr = tiles.arrays.get(name)
            if arr is None:
                raise ScnError("this savegame has no %s array" % name)
            limit = MAX_TILE_HEIGHT if name == "height" else (1 << 8 * arr.width) - 1
            if not 0 <= int(value) <= limit:
                raise ScnError("%s must be 0..%d, got %d" % (name, limit, int(value)))
            written[name] = int(value)
        for name, value in written.items():
            tiles.arrays[name][tile] = value
        if "type" in written:
            h.blockers = None
        h.log.append({"op": "set_tile", "x": x, "y": y, "fields": written})
        return {"tile": tile, "x": x, "y": y, "fields": written}

    def check_bridge(self, handle: str, x0: int, y0: int, x1: int, y1: int) -> dict:
        h = self._handle(handle)
        problems, plan = plan_bridge(h.savegame.map, x0, y0, x1, y1,
                                     **bridge_limits(h.savegame))
        if plan is None:
            return {"buildable": False, "problems": problems}
        return {"buildable": True, "span": plan.span, "deck": plan.deck,
                "axis": "x" if plan.axis == AXIS_X else "y",
                "tiles_beneath": len(plan.middles)}

    def build_bridge(self, handle: str, x0: int, y0: int, x1: int, y1: int,
                     bridge_type: int = DEFAULT_BRIDGE_TYPE,
                     link_roads: bool = True) -> dict:
        h = self._handle(handle)
        self._writable(h)
        result = build_bridge(h.savegame, x0, y0, x1, y1,
                              bridge_type=bridge_type, link_roads=link_roads)
        # Ramps are tunnelbridge tiles, which the town delete guard counts.
        h.blockers = None
        h.log.append({"op": "build_bridge", "from": [x0, y0], "to": [x1, y1],
                      "span": result.span, "bridge_type": bridge_type})
        return {"span": result.span, "deck": result.deck,
                "axis": "x" if result.axis == AXIS_X else "y",
                "bridge_type": result.bridge_type,
                "head_a": list(result.head_a), "head_b": list(result.head_b),
                "tiles_marked": result.marked,
                "roads_linked": result.roads_linked}

    def remove_bridge(self, handle: str, x: int, y: int) -> dict:
        h = self._handle(handle)
        self._writable(h)
        result = remove_bridge(h.savegame, x, y)
        h.blockers = None
        h.log.append({"op": "remove_bridge", "from": list(result.head_a),
                      "to": list(result.head_b), "span": result.span})
        return {"head_a": list(result.head_a), "head_b": list(result.head_b),
                "span": result.span, "ramps_left_as_road": result.roads_left}

    def check_tunnel(self, handle: str, x0: int, y0: int, x1: int, y1: int) -> dict:
        h = self._handle(handle)
        problems, plan = plan_tunnel(h.savegame.map, x0, y0, x1, y1,
                                     max_span=max_tunnel_length(h.savegame))
        if plan is None:
            return {"buildable": False, "problems": problems}
        return {"buildable": True, "span": plan.span, "level": plan.level,
                "axis": "x" if plan.axis == AXIS_X else "y",
                "tiles_bored_under": len(plan.middles)}

    def build_tunnel(self, handle: str, x0: int, y0: int, x1: int, y1: int,
                     link_roads: bool = True) -> dict:
        h = self._handle(handle)
        self._writable(h)
        result = build_tunnel(h.savegame, x0, y0, x1, y1, link_roads=link_roads)
        h.blockers = None
        h.log.append({"op": "build_tunnel", "from": [x0, y0], "to": [x1, y1],
                      "span": result.span, "tunn_index": result.index})
        return {"span": result.span, "level": result.level,
                "axis": "x" if result.axis == AXIS_X else "y",
                "tunn_index": result.index,
                "head_n": list(result.head_n), "head_s": list(result.head_s),
                "roads_linked": result.roads_linked}

    # River bridges

    def _area(self, tiles, x: int, y: int, width: int, height: int):
        if not width and not height:
            return 0, 0, tiles.size_x, tiles.size_y
        self._region(tiles, x, y, width, height)
        return x, y, width, height

    def _river_bridge_row(self, handle: Handle, plan: RiverBridgePlan,
                      detail: bool = False) -> dict:
        tiles = handle.savegame.map
        n = tiles.size_x

        def xy(tile):
            return [tile % n, tile // n]

        row = {"ends": [xy(t) for t in plan.ends],
               "bridge": [xy(t) for t in plan.ramps],
               "span": plan.span, "axis": axis_name(plan),
               "new_road_tiles": len(plan.roads),
               "stub_tiles_cleared": len(plan.stubs)}
        try:
            _fields, towns = self._town_cache(handle)
        except ScnError:
            towns = []
        town = tiles.m2[plan.ends[0]]
        if town < len(towns):
            row["town"] = towns[town].get("name")
        if detail:
            row["new_roads"] = [xy(t) for t in sorted(plan.roads)]
            row["stubs"] = [xy(t) for t in plan.stubs]
            row["roads_changed"] = [xy(t) for t in sorted(plan.edits)]
        return row

    def _apply_river_bridge(self, handle: Handle, plan: RiverBridgePlan,
                        bridge_type: int) -> dict:
        # Read before building: the ends may be cleared as stubs.
        row = self._river_bridge_row(handle, plan, detail=True)
        apply_river_bridge(handle.savegame, plan, bridge_type=bridge_type)
        handle.blockers = None
        handle.log.append({"op": "build_river_bridge", "ends": row["ends"],
                           "bridge": row["bridge"], "span": plan.span,
                           "new_road_tiles": len(plan.roads),
                           "bridge_type": bridge_type})
        return row

    def _real_bridge_source(self, pmtiles: str) -> Path:
        if pmtiles:
            return self._resolve(pmtiles, suffixes=PMTILES_SUFFIXES)
        source = str(configmod.load()["source"])
        if "://" in source or not Path(source).is_file():
            raise ScnError(
                "'source:' in %s is not a local file (%s). Pass pmtiles, for "
                "example the region archive in the pmtiles cache"
                % (configmod.CONFIG_NAME, source))
        return Path(source)

    def load_real_bridges(self, handle: str, scenario: str = "", bbox: str = "",
                          diagonal: bool = False, pmtiles: str = "",
                          zoom: int = 0, roads: str = "") -> dict:
        h = self._handle(handle)
        tiles = h.savegame.map
        if tiles.size_x != tiles.size_y:
            raise ScnError("the map is %dx%d; the projection needs a square map"
                           % (tiles.size_x, tiles.size_y))
        try:
            if scenario:
                path = self._resolve(scenario, suffixes=SCENARIO_SUFFIXES)
                settings = configmod.parse(path.read_text(encoding="utf-8-sig"), str(path))
                bbox = bbox or str(settings.get("bbox") or "")
                diagonal = diagonal or settings.get("diagonal") is True
                roads = roads or str(settings.get("roads") or "")
            roads = roads or "all"
            if roads not in ROAD_PRESETS:
                raise ScnError("roads must be one of %s, got %r"
                               % (", ".join(ROAD_PRESETS), roads))
            kinds, drop_details = ROAD_PRESETS[roads]
            if not bbox:
                raise ScnError("give the bbox the scenario was generated from, "
                               "or its scenario file")
            projection = Projection.for_bounds(configmod.parse_bbox(bbox), tiles.size_x,
                                               diagonal=diagonal)
            source = self._real_bridge_source(pmtiles)
            archive = Archive(source)
            zoom = zoom or bridge_zoom(archive, projection)
            grid = build_bridge_mask(archive, projection, zoom=zoom, kinds=kinds,
                                     drop_details=drop_details)
        except (configmod.ConfigError, PMTilesError) as exc:
            raise ScnError(str(exc)) from exc
        h.real_bridges = grid
        return {"real_bridge_tiles": grid.count_nonzero(), "zoom": zoom,
                "source": str(source), "bbox": bbox, "diagonal": diagonal, "roads": roads,
                "projection": projection.describe()}

    def _bridge_filter(self, handle: Handle, real_only: bool, tolerance: int,
                       min_spacing: int, min_cover: float) -> dict:
        if tolerance < 0 or min_spacing < 0:
            raise ScnError("tolerance and min_spacing cannot be negative")
        if not 0.0 < min_cover <= 1.0:
            raise ScnError("min_cover must be above 0 and at most 1")
        real = handle.real_bridges if real_only else None
        return {"real": real, "tolerance": tolerance, "spacing": min_spacing,
                "cover": min_cover}

    def find_missing_bridges(self, handle: str, x: int = 0, y: int = 0, width: int = 0,
                       height: int = 0, limit: int = 50, real_only: bool = True,
                       tolerance: int = DEFAULT_TOLERANCE,
                       min_spacing: int = DEFAULT_BRIDGE_SPACING,
                       min_cover: float = REAL_COVER) -> dict:
        h = self._handle(handle)
        tiles = h.savegame.map
        x, y, width, height = self._area(tiles, x, y, width, height)
        limit = max(1, min(limit, MAX_BRIDGES_PER_CALL))
        chosen = self._bridge_filter(h, real_only, tolerance, min_spacing, min_cover)
        plans = find_missing_bridges(tiles, x, y, width, height,
                               limits=bridge_limits(h.savegame), limit=limit, **chosen)
        return {"found": len(plans), "truncated": len(plans) >= limit,
                "matched_to_real_bridges": chosen["real"] is not None,
                "bridges": [self._river_bridge_row(h, p) for p in plans]}

    def check_river_bridge(self, handle: str, x0: int, y0: int, x1: int, y1: int) -> dict:
        h = self._handle(handle)
        problems, plan = plan_river_bridge(h.savegame.map, x0, y0, x1, y1,
                                       limits=bridge_limits(h.savegame))
        if plan is None:
            return {"buildable": False, "problems": problems}
        return {"buildable": True, **self._river_bridge_row(h, plan, detail=True)}

    def build_river_bridge(self, handle: str, x0: int, y0: int, x1: int, y1: int,
                       bridge_type: int = DEFAULT_BRIDGE_TYPE,
                       clear_stubs: bool = True) -> dict:
        h = self._handle(handle)
        self._writable(h)
        problems, plan = plan_river_bridge(h.savegame.map, x0, y0, x1, y1,
                                       limits=bridge_limits(h.savegame),
                                       prune=clear_stubs)
        if plan is None:
            raise RiverBridgeError("; ".join(problems))
        return self._apply_river_bridge(h, plan, bridge_type)

    def build_missing_bridges(self, handle: str, x: int = 0, y: int = 0, width: int = 0,
                        height: int = 0, limit: int = 50,
                        bridge_type: int = DEFAULT_BRIDGE_TYPE,
                        real_only: bool = True,
                        tolerance: int = DEFAULT_TOLERANCE,
                        min_spacing: int = DEFAULT_BRIDGE_SPACING,
                        min_cover: float = REAL_COVER) -> dict:
        h = self._handle(handle)
        tiles = self._writable(h)
        x, y, width, height = self._area(tiles, x, y, width, height)
        limit = max(1, min(limit, MAX_BRIDGES_PER_CALL))
        chosen = self._bridge_filter(h, real_only, tolerance, min_spacing, min_cover)
        plans = find_missing_bridges(tiles, x, y, width, height,
                               limits=bridge_limits(h.savegame), limit=limit, **chosen)
        built, failed = [], []
        for plan in plans:
            try:
                row = self._apply_river_bridge(h, plan, bridge_type)
            except (RiverBridgeError, BridgeError) as exc:
                failed.append({"ends": self._river_bridge_row(h, plan)["ends"],
                               "problem": str(exc)})
                continue
            del row["new_roads"], row["stubs"], row["roads_changed"]
            built.append(row)
        return {"built": len(built), "failed": failed,
                "truncated": len(plans) >= limit,
                "matched_to_real_bridges": chosen["real"] is not None,
                "bridges": built}

    @staticmethod
    def _named(counts: dict[int, int]) -> dict[str, int]:
        return {TILE_TYPE_NAMES.get(k, "type%d" % k): v
                for k, v in sorted(counts.items(), key=lambda kv: -kv[1])}

    # Towns

    def _town_cache(self, handle: Handle):
        if handle.towns is None:
            chunk = handle.savegame.get(TOWN_CHUNK)
            if chunk is None:
                raise ScnError("scenario has no %s chunk"
                               % TOWN_CHUNK.decode())
            fields = chunk.table_header()
            if fields is None:
                raise ScnError("could not read the %s table header"
                               % TOWN_CHUNK.decode())
            if chunk.is_sparse:
                raise ScnError("the %s chunk is a sparse table, which is not "
                               "supported" % TOWN_CHUNK.decode())
            handle.town_fields = fields
            handle.towns = [decode_record(fields, b.data)
                            for b in chunk.blocks() if not b.is_header]
        return handle.town_fields, handle.towns

    def read_towns(self, handle: str, offset: int = 0, limit: int = 50) -> dict:
        h = self._handle(handle)
        _fields, towns = self._town_cache(h)
        size_x = h.savegame.map.size_x
        limit = max(1, min(limit, MAX_RECORDS_PER_READ))
        window = list(enumerate(towns))[offset:offset + limit]

        surviving = 0
        new_index = {}
        for index in range(len(towns)):
            if index not in h.deleted:
                new_index[index] = surviving
                surviving += 1

        rows = []
        for index, record in window:
            xy = record.get("xy")
            row = {"index": index, "name": record.get("name"),
                   "larger_town": record.get("larger_town")}
            if isinstance(xy, int):
                row["xy"] = xy
                row["x"] = xy % size_x
                row["y"] = xy // size_x
            if index in h.deleted:
                row["deleted"] = True
            elif new_index[index] != index:
                row["index_after_save"] = new_index[index]
            rows.append(row)
        return {"towns": len(towns), "surviving": surviving, "offset": offset,
                "truncated": offset + len(window) < len(towns), "rows": rows}

    def _live_town(self, handle: Handle, index: int) -> dict:
        _fields, towns = self._town_cache(handle)
        if not 0 <= index < len(towns):
            raise ScnError("town index %d out of range 0..%d"
                           % (index, len(towns) - 1))
        if index in handle.deleted:
            raise ScnError("town %d is already marked for deletion" % index)
        return towns[index]

    def rename_town(self, handle: str, index: int, name: str) -> dict:
        h = self._handle(handle)
        record = self._live_town(h, index)
        if "name" not in record:
            raise ScnError("the %s record has no name field"
                           % TOWN_CHUNK.decode())
        before = record["name"]
        record["name"] = name
        for key in ("townnamegrfid", "townnametype", "townnameparts"):
            if key in record:
                record[key] = 0
        h.towns_edited = True
        h.log.append({"op": "rename_town", "index": index, "name": name})
        return {"index": index, "was": before, "now": name}

    def move_town(self, handle: str, index: int, x: int, y: int) -> dict:
        h = self._handle(handle)
        record = self._live_town(h, index)
        tiles = h.savegame.map
        low, high_x = TOWN_EDGE_MARGIN, tiles.size_x - TOWN_EDGE_MARGIN - 1
        high_y = tiles.size_y - TOWN_EDGE_MARGIN - 1
        if not (low <= x <= high_x and low <= y <= high_y):
            raise ScnError(
                "town center (%d, %d) must stay %d tiles from the map edge, so "
                "within %d..%d by %d..%d; the game's own growth code reads "
                "outside the tile array otherwise"
                % (x, y, TOWN_EDGE_MARGIN, low, high_x, low, high_y))
        before = record.get("xy")
        record["xy"] = tiles.index(x, y)
        h.towns_edited = True
        h.log.append({"op": "move_town", "index": index, "x": x, "y": y})
        return {"index": index, "was": before, "now": record["xy"]}

    def delete_town(self, handle: str, index: int, force: bool = False) -> dict:
        h = self._handle(handle)
        _fields, towns = self._town_cache(h)
        self._live_town(h, index)
        if len(towns) - len(h.deleted) <= 1:
            raise ScnError("town %d is the last one left; a scenario with no "
                           "towns is not worth writing" % index)
        blockers = self._unrenumberable(h)
        if blockers and not force:
            raise ScnError(
                "this map has %s tiles, whose town link is not stored in m2 "
                "and so cannot be renumbered here; deleting a town would "
                "leave them pointing at the wrong one. Pass force=true to "
                "delete anyway" % self._named(blockers))
        h.deleted.add(index)
        h.towns_edited = True
        h.log.append({"op": "delete_town", "index": index,
                      "name": towns[index].get("name")})
        return {"index": index, "name": towns[index].get("name"),
                "pending_town_deletes": len(h.deleted),
                "surviving": len(towns) - len(h.deleted),
                "applied_on_save": True,
                "warning": self._named(blockers) if blockers else None}

    def undelete_town(self, handle: str, index: int) -> dict:
        h = self._handle(handle)
        if index not in h.deleted:
            raise ScnError("town %d is not marked for deletion" % index)
        h.deleted.discard(index)
        h.log.append({"op": "undelete_town", "index": index})
        return {"index": index, "pending_town_deletes": len(h.deleted)}

    def _unrenumberable(self, handle: Handle) -> dict[int, int]:
        # Cached so repeated deletes don't each scan the whole map.
        if handle.blockers is None:
            kinds = handle.savegame.map.type_nibbles()
            handle.blockers = {t: n for t in UNRENUMBERED_TILE_TYPES
                               if (n := kinds.count(t))}
        return handle.blockers

    def replace_towns(self, handle: str, towns_json: str) -> dict:
        h = self._handle(handle)
        self._writable(h)
        if h.towns_edited:
            raise ScnError(
                "this handle has town edits pending; save or close it before "
                "replacing the whole town list, whose indices would not match")
        source = self._resolve(towns_json, suffixes=(".json",))
        payload = json.loads(source.read_text(encoding="utf-8"))
        try:
            size_x, size_y = payload["stats"]["size_x"], payload["stats"]["size_y"]
            towns = [Town.from_dict(r) for r in payload["towns"]]
        except (KeyError, TypeError) as exc:
            raise ScnError("%s is not a town list from the towns command: %s"
                           % (source.name, exc)) from exc
        check_map_size(h.savegame, size_x, size_y)
        result = plant_towns(h.savegame, towns, template=reference_record(h.savegame))
        # The old towns' tiles carry indices into the list just replaced.
        cleared = self._renumber_town_tiles(h, {})["tiles_cleared"]
        h.towns = None
        h.log.append({"op": "replace_towns", "source": str(source),
                      "towns": result.towns, "tiles_cleared": cleared})
        return {"towns": result.towns, "previous_towns": result.previous_towns,
                "tiles_cleared": cleared}

    # Deferred renumber

    def _renumber_town_tiles(self, handle: Handle, mapping: dict[int, int]) -> dict:
        tiles = handle.savegame.map
        for required in ("m2", "m1", "m5"):
            if required not in tiles.arrays:
                raise ScnError(
                    "this savegame has no %s array, so the town index a house "
                    "or road tile carries cannot be renumbered" % required)
        return renumber_town_tiles(tiles, mapping)

    def _flush_towns(self, handle: Handle) -> dict:
        if not handle.towns_edited or handle.towns is None:
            return {}
        fields, towns = handle.town_fields, handle.towns
        survivors = [r for i, r in enumerate(towns) if i not in handle.deleted]

        out = {"towns_before": len(towns), "towns_after": len(survivors)}
        if handle.deleted:
            mapping = {}
            for index in range(len(towns)):
                if index not in handle.deleted:
                    mapping[index] = len(mapping)
            out.update(self._renumber_town_tiles(handle, mapping))
            out["towns_deleted"] = len(handle.deleted)

        rebuilt = build_table_chunk(TOWN_CHUNK, fields, survivors)
        for index, current in enumerate(handle.savegame.chunks):
            if current.id == TOWN_CHUNK:
                handle.savegame.chunks[index] = rebuilt
                break
        return out

    # Writing

    def save_scn(self, handle: str, out_path: str, compression: str | None = None,
                 level: int | str | None = None, overwrite: bool = False) -> dict:
        h = self._handle(handle)
        target = self._resolve(out_path, must_exist=False)
        if target.exists() and not overwrite:
            raise ScnError("%s already exists; pass overwrite=true to replace it"
                           % target)
        try:
            resolve_level(compression or h.savegame.method, level)
        except ContainerError as exc:
            raise ScnError(str(exc)) from exc
        try:
            flushed = self._flush_towns(h)
        except MapError as exc:
            raise ScnError(str(exc)) from exc
        h.deleted.clear()
        h.towns_edited = False
        h.towns = None

        h.savegame.save(target, method=compression, level=level)
        applied = len(h.log)
        h.path = target
        h.log.clear()
        return {"path": str(target), "bytes": target.stat().st_size,
                "changes_applied": applied, "towns": flushed}