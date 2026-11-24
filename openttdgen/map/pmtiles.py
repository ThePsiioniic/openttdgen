"""PMTiles v3 reader.

Spec: https://github.com/protomaps/PMTiles/blob/main/spec/v3/spec.md
"""
from __future__ import annotations

import gzip
import json
import math
import struct
from dataclasses import dataclass
from pathlib import Path

from .mvt import varint

MAGIC = b"PMTiles"
HEADER_SIZE = 127

COMPRESSION_NAMES = {0: "unknown", 1: "none", 2: "gzip", 3: "brotli", 4: "zstd"}
TILE_TYPE_NAMES = {0: "unknown", 1: "mvt", 2: "png", 3: "jpeg", 4: "webp", 5: "avif"}


class PMTilesError(Exception):
    pass


# Tile ids


def zoom_base(z: int) -> int:
    return ((1 << (2 * z)) - 1) // 3


def hilbert_xy_to_d(n: int, x: int, y: int) -> int:
    d = 0
    s = n >> 1
    while s > 0:
        rx = 1 if x & s else 0
        ry = 1 if y & s else 0
        d += s * s * ((3 * rx) ^ ry)
        if ry == 0:
            if rx == 1:
                x = s - 1 - x
                y = s - 1 - y
            x, y = y, x
        s >>= 1
    return d


def hilbert_d_to_xy(n: int, d: int) -> tuple[int, int]:
    x = y = 0
    t = d
    s = 1
    while s < n:
        rx = 1 & (t >> 1)
        ry = 1 & (t ^ rx)
        if ry == 0:
            if rx == 1:
                x = s - 1 - x
                y = s - 1 - y
            x, y = y, x
        x += s * rx
        y += s * ry
        t >>= 2
        s <<= 1
    return x, y


def zxy_to_tile_id(z: int, x: int, y: int) -> int:
    n = 1 << z
    if not (0 <= x < n and 0 <= y < n):
        raise PMTilesError("tile %d/%d/%d is outside the zoom level" % (z, x, y))
    return zoom_base(z) + hilbert_xy_to_d(n, x, y)


def tile_id_to_zxy(tile_id: int) -> tuple[int, int, int]:
    if tile_id < 0:
        raise PMTilesError("negative tile id")
    z = 0
    while tile_id >= zoom_base(z + 1):
        z += 1
    x, y = hilbert_d_to_xy(1 << z, tile_id - zoom_base(z))
    return z, x, y


# Web Mercator


def lonlat_to_tile(lon: float, lat: float, z: int) -> tuple[int, int]:
    n = 1 << z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def tile_to_lonlat(z: int, x: int, y: int, px: float = 0.0, py: float = 0.0,
                   extent: int = 4096) -> tuple[float, float]:
    n = 1 << z
    lon = (x + px / extent) / n * 360.0 - 180.0
    ly = math.pi * (1.0 - 2.0 * (y + py / extent) / n)
    return lon, math.degrees(math.atan(math.sinh(ly)))


# Decompression


def _decompress(kind: int, blob: bytes) -> bytes:
    if kind in (0, 1):
        return blob
    if kind == 2:
        return gzip.decompress(blob)
    if kind == 3:
        try:
            import brotli  # type: ignore
        except ImportError as exc:
            raise PMTilesError("archive uses brotli; pip install brotli") from exc
        return brotli.decompress(blob)
    if kind == 4:
        try:
            from compression import zstd  # Python 3.14+
            return zstd.decompress(blob)
        except ImportError:
            pass
        try:
            import zstandard  # type: ignore
        except ImportError as exc:
            raise PMTilesError("archive uses zstd; pip install zstandard") from exc
        return zstandard.ZstdDecompressor().decompress(blob)
    raise PMTilesError("unknown compression id %d" % kind)


# Header and directories


@dataclass
class Header:
    spec_version: int
    root_offset: int
    root_length: int
    metadata_offset: int
    metadata_length: int
    leaf_offset: int
    leaf_length: int
    data_offset: int
    data_length: int
    n_addressed_tiles: int
    n_tile_entries: int
    n_tile_contents: int
    clustered: bool
    internal_compression: int
    tile_compression: int
    tile_type: int
    min_zoom: int
    max_zoom: int
    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float
    center_zoom: int
    center_lon: float
    center_lat: float

    @property
    def tile_type_name(self) -> str:
        return TILE_TYPE_NAMES.get(self.tile_type, "id%d" % self.tile_type)

    @property
    def tile_compression_name(self) -> str:
        return COMPRESSION_NAMES.get(self.tile_compression, "?")

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        """(min_lon, min_lat, max_lon, max_lat)."""
        return self.min_lon, self.min_lat, self.max_lon, self.max_lat

    @classmethod
    def parse(cls, raw: bytes) -> Header:
        if len(raw) < HEADER_SIZE:
            raise PMTilesError("header is %d bytes, expected %d" % (len(raw), HEADER_SIZE))
        if raw[:7] != MAGIC:
            raise PMTilesError("not a PMTiles archive: magic is %r" % raw[:7])
        spec_version = raw[7]
        if spec_version != 3:
            raise PMTilesError("only PMTiles v3 is supported, got v%d" % spec_version)
        q = struct.unpack_from("<11Q", raw, 8)
        clustered, internal_compression, tile_compression, tile_type, minz, maxz = \
            struct.unpack_from("<6B", raw, 96)
        min_lon, min_lat, max_lon, max_lat = struct.unpack_from("<4i", raw, 102)
        center_zoom = raw[118]
        center_lon, center_lat = struct.unpack_from("<2i", raw, 119)
        return cls(
            spec_version=spec_version,
            root_offset=q[0], root_length=q[1],
            metadata_offset=q[2], metadata_length=q[3],
            leaf_offset=q[4], leaf_length=q[5],
            data_offset=q[6], data_length=q[7],
            n_addressed_tiles=q[8], n_tile_entries=q[9], n_tile_contents=q[10],
            clustered=bool(clustered),
            internal_compression=internal_compression,
            tile_compression=tile_compression,
            tile_type=tile_type,
            min_zoom=minz, max_zoom=maxz,
            min_lon=min_lon / 1e7, min_lat=min_lat / 1e7,
            max_lon=max_lon / 1e7, max_lat=max_lat / 1e7,
            center_zoom=center_zoom,
            center_lon=center_lon / 1e7, center_lat=center_lat / 1e7,
        )


@dataclass
class Entry:
    tile_id: int
    offset: int
    length: int
    run_length: int

    @property
    def is_leaf(self) -> bool:
        return self.run_length == 0


def parse_directory(buf: bytes) -> list[Entry]:
    pos = 0
    count, pos = varint(buf, pos)

    tile_ids = [0] * count
    last = 0
    for i in range(count):
        delta, pos = varint(buf, pos)
        last += delta
        tile_ids[i] = last

    run_lengths = [0] * count
    for i in range(count):
        run_lengths[i], pos = varint(buf, pos)

    lengths = [0] * count
    for i in range(count):
        lengths[i], pos = varint(buf, pos)

    offsets = [0] * count
    for i in range(count):
        raw, pos = varint(buf, pos)
        # 0 means this body sits right after the previous one.
        if raw == 0 and i > 0:
            offsets[i] = offsets[i - 1] + lengths[i - 1]
        else:
            offsets[i] = max(0, raw - 1)

    return [Entry(tile_ids[i], offsets[i], lengths[i], run_lengths[i])
            for i in range(count)]


def _find_entry(entries: list[Entry], tile_id: int) -> Entry | None:
    lo, hi = 0, len(entries) - 1
    found = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if entries[mid].tile_id <= tile_id:
            found = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if found < 0:
        return None
    entry = entries[found]
    if entry.is_leaf:
        return entry
    if tile_id < entry.tile_id + entry.run_length:
        return entry
    return None


class Archive:

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._f = self.path.open("rb")
        try:
            self.header = Header.parse(self._f.read(HEADER_SIZE))
            self.root = parse_directory(self._read_internal(
                self.header.root_offset, self.header.root_length))
        except Exception:
            self._f.close()
            raise
        self._leaf_cache: dict[tuple[int, int], list[Entry]] = {}
        self._metadata: dict | None = None

    # Lifecycle

    def close(self) -> None:
        self._f.close()

    def __enter__(self) -> Archive:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # Raw reads

    def _read(self, offset: int, length: int) -> bytes:
        self._f.seek(offset)
        blob = self._f.read(length)
        if len(blob) != length:
            raise PMTilesError("short read at %d: wanted %d, got %d"
                               % (offset, length, len(blob)))
        return blob

    def _read_internal(self, offset: int, length: int) -> bytes:
        return _decompress(self.header.internal_compression, self._read(offset, length))

    # Metadata

    @property
    def metadata(self) -> dict:
        if self._metadata is None:
            raw = self._read_internal(self.header.metadata_offset,
                                      self.header.metadata_length)
            self._metadata = json.loads(raw)
        return self._metadata

    @property
    def vector_layers(self) -> list[dict]:
        return self.metadata.get("vector_layers", [])

    # Tiles

    def _leaf(self, offset: int, length: int) -> list[Entry]:
        key = (offset, length)
        cached = self._leaf_cache.get(key)
        if cached is None:
            cached = parse_directory(self._read_internal(
                self.header.leaf_offset + offset, length))
            self._leaf_cache[key] = cached
        return cached

    def tile_by_id(self, tile_id: int) -> bytes | None:
        entries = self.root
        for _ in range(4):  # the spec allows nesting; four levels is plenty
            entry = _find_entry(entries, tile_id)
            if entry is None:
                return None
            if not entry.is_leaf:
                blob = self._read(self.header.data_offset + entry.offset, entry.length)
                return _decompress(self.header.tile_compression, blob)
            entries = self._leaf(entry.offset, entry.length)
        raise PMTilesError("leaf directories nested too deeply")

    def tile(self, z: int, x: int, y: int) -> bytes | None:
        return self.tile_by_id(zxy_to_tile_id(z, x, y))

    def iter_entries(self) -> list[Entry]:
        out: list[Entry] = []
        stack = [self.root]
        while stack:
            for entry in stack.pop():
                if entry.is_leaf:
                    stack.append(self._leaf(entry.offset, entry.length))
                else:
                    out.append(entry)
        out.sort(key=lambda e: e.tile_id)
        return out

    def iter_tiles(self, zoom: int | None = None):
        for entry in self.iter_entries():
            for tile_id in range(entry.tile_id, entry.tile_id + entry.run_length):
                z, x, y = tile_id_to_zxy(tile_id)
                if zoom is None or z == zoom:
                    yield z, x, y

    def tiles_in_bounds(self, zoom: int, bounds: tuple[float, float, float, float]):
        min_lon, min_lat, max_lon, max_lat = bounds
        x0, y0 = lonlat_to_tile(min_lon, max_lat, zoom)
        x1, y1 = lonlat_to_tile(max_lon, min_lat, zoom)
        for x in range(min(x0, x1), max(x0, x1) + 1):
            for y in range(min(y0, y1), max(y0, y1) + 1):
                yield zoom, x, y

    def zoom_histogram(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        for entry in self.iter_entries():
            z = tile_id_to_zxy(entry.tile_id)[0]
            counts[z] = counts.get(z, 0) + entry.run_length
        return dict(sorted(counts.items()))