from __future__ import annotations

import array
import sys

from .binary import Reader
from .chunks import CH_RIFF, Chunk, decode_record, parse_table_header

# TileType, stored in bits 4..7 of the type byte.
MP_CLEAR = 0
MP_RAILWAY = 1
MP_ROAD = 2
MP_HOUSE = 3
MP_TREES = 4
MP_STATION = 5
MP_WATER = 6
MP_VOID = 7
MP_INDUSTRY = 8
MP_TUNNELBRIDGE = 9
MP_OBJECT = 10

TILE_TYPE_NAMES = {
    MP_CLEAR: "clear", MP_RAILWAY: "railway", MP_ROAD: "road", MP_HOUSE: "house",
    MP_TREES: "trees", MP_STATION: "station", MP_WATER: "water", MP_VOID: "void",
    MP_INDUSTRY: "industry", MP_TUNNELBRIDGE: "tunnelbridge", MP_OBJECT: "object",
}

# ClearGround, bits 2..4 of m5 on MP_CLEAR tiles.
CLEAR_GRASS = 0

OWNER_NONE = 0x10

MAX_TILE_HEIGHT = 255

# GetTileSlope corner bits. North is this tile, west is +1, east is +size_x,
# south is +size_x+1.
SLOPE_W, SLOPE_S, SLOPE_E, SLOPE_N = 1, 2, 4, 8

# Tile types whose height can change without breaking the game.
RESHAPEABLE = (MP_CLEAR, MP_TREES)

# Type byte -> TileType, for reducing a whole map with bytes.translate.
HIGH_NIBBLE = bytes((i >> 4) & 0x0F for i in range(256))

# (chunk id, attribute name, bytes per tile)
MAP_FIELDS = (
    (b"MAPT", "type", 1),
    (b"MAPH", "height", 1),
    (b"MAPO", "m1", 1),
    (b"MAP2", "m2", 2),
    (b"M3LO", "m3", 1),
    (b"M3HI", "m4", 1),
    (b"MAP5", "m5", 1),
    (b"MAPE", "m6", 1),
    (b"MAP7", "m7", 1),
    (b"MAP8", "m8", 2),
)


class MapError(Exception):
    pass


def tile_slope(heights, tile: int, size_x: int) -> int:
    north = heights[tile]
    west = heights[tile + 1]
    east = heights[tile + size_x]
    south = heights[tile + size_x + 1]
    lowest = min(north, west, east, south)
    slope = 0
    for height, bit in ((north, SLOPE_N), (east, SLOPE_E),
                        (south, SLOPE_S), (west, SLOPE_W)):
        rise = height - lowest
        if rise:
            slope += ((rise - 1) << 4) + bit
    return slope


class MapArray:
    def __init__(self, chunk: Chunk, num_tiles: int, width: int) -> None:
        self.chunk = chunk
        self.num_tiles = num_tiles
        self.width = width
        self.packed = len(chunk.body) != num_tiles * width
        self._values: array.array | bytearray | None = None

    @property
    def values(self) -> array.array | bytearray:
        if self._values is None:
            if self.packed:
                raise MapError(
                    "%s is bit-packed in this savegame version and cannot be "
                    "edited here; re-save the file in a modern OpenTTD first"
                    % self.chunk.label
                )
            if self.width == 1:
                self._values = bytearray(self.chunk.body)
            else:
                values = array.array("H")
                values.frombytes(self.chunk.body)
                if sys.byteorder == "little":
                    values.byteswap()
                self._values = values
        return self._values

    def __getitem__(self, i: int) -> int:
        return self.values[i]

    def __setitem__(self, i: int, value: int) -> None:
        self.values[i] = value

    def flush(self) -> None:
        if self._values is None or self.packed:
            return  # never touched, so the chunk body is still authoritative
        if self.width == 1:
            self.chunk.body = bytes(self._values)
        else:
            # Swap in place and back rather than copying the whole array.
            swap = sys.byteorder == "little"
            if swap:
                self._values.byteswap()
            try:
                self.chunk.body = self._values.tobytes()
            finally:
                if swap:
                    self._values.byteswap()


def read_map_dimensions(chunk: Chunk, version: int) -> tuple[int, int]:
    """MAPS is RIFF on old saves, TABLE since v293."""
    if chunk.type == CH_RIFF:
        r = Reader(chunk.body)
        size = 2 if version < 6 else 4  # widened to uint32 in SLV_6
        return r.uint(size), r.uint(size)

    blocks = chunk.blocks()
    if len(blocks) < 2 or not blocks[0].is_header:
        raise MapError("MAPS chunk has no table header and no element")
    fields = parse_table_header(blocks[0].data)
    if not fields:
        raise MapError("could not parse the MAPS table header")
    record = decode_record(fields, blocks[1].data)
    try:
        return int(record["dim_x"]), int(record["dim_y"])
    except (KeyError, TypeError, ValueError) as exc:
        raise MapError("MAPS chunk is missing dim_x/dim_y: %r" % (record,)) from exc


class TileMap:
    # Set from MAP_FIELDS in __init__, declared here for type checkers.
    type: MapArray
    height: MapArray
    m1: MapArray
    m2: MapArray
    m3: MapArray
    m4: MapArray
    m5: MapArray
    m6: MapArray
    m7: MapArray
    m8: MapArray

    def __init__(self, chunks: dict[bytes, Chunk], version: int) -> None:
        if b"MAPS" not in chunks:
            raise MapError("savegame has no MAPS chunk")
        self.size_x, self.size_y = read_map_dimensions(chunks[b"MAPS"], version)
        if self.size_x <= 0 or self.size_y <= 0:
            raise MapError("nonsensical map size %dx%d" % (self.size_x, self.size_y))
        self.num_tiles = self.size_x * self.size_y

        self.arrays: dict[str, MapArray] = {}
        for chunk_id, name, width in MAP_FIELDS:
            chunk = chunks.get(chunk_id)
            if chunk is None:
                continue  # m8 and friends are absent in older savegames
            if not chunk.is_riff:
                raise MapError("%s is not a RIFF chunk" % chunk_id.decode())
            arr = MapArray(chunk, self.num_tiles, width)
            self.arrays[name] = arr
            setattr(self, name, arr)

        for required in ("type", "height"):
            if required not in self.arrays:
                raise MapError("savegame is missing the %s map array" % required)

    # Indexing

    def index(self, x: int, y: int) -> int:
        if not (0 <= x < self.size_x and 0 <= y < self.size_y):
            raise IndexError("tile (%d, %d) outside %dx%d map"
                             % (x, y, self.size_x, self.size_y))
        return y * self.size_x + x

    # Tile fields

    def tile_type(self, tile: int) -> int:
        return (self.type[tile] >> 4) & 0x0F

    def set_tile_type(self, tile: int, tile_type: int) -> None:
        self.type[tile] = (self.type[tile] & 0x0F) | ((tile_type & 0x0F) << 4)

    def is_void(self, tile: int) -> bool:
        return self.tile_type(tile) == MP_VOID

    def get_height(self, tile: int) -> int:
        return self.height[tile]

    def set_height(self, tile: int, value: int) -> None:
        if not 0 <= value <= MAX_TILE_HEIGHT:
            raise ValueError("height %d out of range 0..%d" % (value, MAX_TILE_HEIGHT))
        self.height[tile] = value

    def make_clear(self, tile: int, ground: int = CLEAR_GRASS, density: int = 3) -> None:
        self.set_tile_type(tile, MP_CLEAR)
        for name, value in (
            ("m1", OWNER_NONE),
            ("m2", 0),
            ("m3", 0),
            ("m4", 0),
            ("m5", ((ground & 0x07) << 2) | (density & 0x03)),
            ("m6", 0),
            ("m7", 0),
            ("m8", 0),
        ):
            arr = self.arrays.get(name)
            if arr is not None and not arr.packed:
                arr[tile] = value

    def import_heights(self, data: bytes, max_height: int) -> tuple[int, int, dict[int, int]]:
        changed = skipped_void = 0
        risky: dict[int, int] = {}
        for tile in range(self.num_tiles):
            if self.is_void(tile):
                skipped_void += 1
                continue
            new = min(data[tile], max_height)
            if new == self.height[tile]:
                continue
            kind = self.tile_type(tile)
            if kind not in RESHAPEABLE:
                risky[kind] = risky.get(kind, 0) + 1
            self.height[tile] = new
            changed += 1
        return changed, skipped_void, risky

    # Bulk helpers

    def heights(self) -> bytes:
        return bytes(self.height.values)

    def type_nibbles(self) -> bytes:
        return self.type.values.translate(HIGH_NIBBLE)

    def type_histogram(self) -> dict[str, int]:
        kinds = self.type_nibbles()
        counts = {t: n for t in range(16) if (n := kinds.count(t))}
        return {
            TILE_TYPE_NAMES.get(t, "type%d" % t): n
            for t, n in sorted(counts.items(), key=lambda kv: -kv[1])
        }

    def flush(self) -> None:
        for arr in self.arrays.values():
            arr.flush()
