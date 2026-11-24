"""Minimal protobuf, MVT and PMTiles encoders, for building test fixtures."""
from __future__ import annotations

import gzip
import json
import struct


def varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("varint must be non-negative")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def zigzag(value: int) -> int:
    return (value << 1) if value >= 0 else ((-value << 1) - 1)


def tag(field: int, wire: int) -> bytes:
    return varint((field << 3) | wire)


def length_delimited(field: int, payload: bytes) -> bytes:
    return tag(field, 2) + varint(len(payload)) + payload


def varint_field(field: int, value: int) -> bytes:
    return tag(field, 0) + varint(value)


def packed(field: int, values: list[int]) -> bytes:
    return length_delimited(field, b"".join(varint(v) for v in values))


# MVT

MOVE_TO, LINE_TO, CLOSE_PATH = 1, 2, 7


def command(cmd: int, count: int) -> int:
    return (cmd & 0x7) | (count << 3)


def encode_point(x: int, y: int) -> list[int]:
    return [command(MOVE_TO, 1), zigzag(x), zigzag(y)]


def encode_rings(rings: list[list[tuple[int, int]]]) -> list[int]:
    """ClosePath leaves the cursor in place, so each MoveTo is relative to the
    previous ring's last point.
    """
    out: list[int] = []
    cx = cy = 0
    for ring in rings:
        points = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
        out += [command(MOVE_TO, 1),
                zigzag(points[0][0] - cx), zigzag(points[0][1] - cy)]
        cx, cy = points[0]
        out.append(command(LINE_TO, len(points) - 1))
        for x, y in points[1:]:
            out += [zigzag(x - cx), zigzag(y - cy)]
            cx, cy = x, y
        out.append(command(CLOSE_PATH, 1))
    return out


def encode_value(value) -> bytes:
    if isinstance(value, str):
        return length_delimited(1, value.encode("utf-8"))
    if isinstance(value, bool):
        return varint_field(7, int(value))
    if isinstance(value, int):
        return varint_field(6, zigzag(value))
    if isinstance(value, float):
        return tag(3, 1) + struct.pack("<d", value)
    raise TypeError(type(value))


def encode_feature(geom_type: int, geometry: list[int], attributes: dict,
                   keys: list[str], values: list, fid: int | None = None) -> bytes:
    tags: list[int] = []
    for key, value in attributes.items():
        if key not in keys:
            keys.append(key)
        if value not in values:
            values.append(value)
        tags += [keys.index(key), values.index(value)]
    out = b""
    if fid is not None:
        out += varint_field(1, fid)
    out += packed(2, tags)
    out += varint_field(3, geom_type)
    out += packed(4, geometry)
    return out


def encode_layer(name: str, features: list[tuple[int, list[int], dict]],
                 extent: int = 4096, version: int = 2) -> bytes:
    keys: list[str] = []
    values: list = []
    encoded = [encode_feature(gt, geom, attrs, keys, values)
               for gt, geom, attrs in features]
    out = length_delimited(1, name.encode("utf-8"))
    for blob in encoded:
        out += length_delimited(2, blob)
    for key in keys:
        out += length_delimited(3, key.encode("utf-8"))
    for value in values:
        out += length_delimited(4, encode_value(value))
    out += varint_field(5, extent)
    out += varint_field(15, version)
    return out


def encode_tile(layers: list[bytes]) -> bytes:
    return b"".join(length_delimited(3, layer) for layer in layers)


# PMTiles

def encode_directory(entries: list[tuple[int, int, int, int]]) -> bytes:
    """entries: (tile_id, offset, length, run_length), sorted by tile_id."""
    out = bytearray(varint(len(entries)))
    last = 0
    for tile_id, _off, _len, _run in entries:
        out += varint(tile_id - last)
        last = tile_id
    for _tid, _off, _len, run in entries:
        out += varint(run)
    for _tid, _off, length, _run in entries:
        out += varint(length)
    for i, (_tid, offset, _len, _run) in enumerate(entries):
        if i > 0 and offset == entries[i - 1][1] + entries[i - 1][2]:
            out += varint(0)  # sentinel: contiguous with the previous body
        else:
            out += varint(offset + 1)
    return bytes(out)


def build_archive(
    tiles: dict[tuple[int, int, int], bytes],
    metadata: dict | None = None,
    bounds: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0),
    use_leaf: bool = False,
) -> bytes:
    """Assemble a valid PMTiles v3 archive from {(z, x, y): body}."""
    from openttdgen.map.pmtiles import zxy_to_tile_id  # addressing only

    items = sorted((zxy_to_tile_id(z, x, y), body) for (z, x, y), body in tiles.items())

    data = bytearray()
    entries = []
    for tile_id, body in items:
        blob = gzip.compress(body)
        entries.append((tile_id, len(data), len(blob), 1))
        data += blob

    meta = gzip.compress(json.dumps(metadata or {}).encode("utf-8"))

    if use_leaf:
        leaf_blob = gzip.compress(encode_directory(entries))
        root_blob = gzip.compress(encode_directory(
            [(entries[0][0], 0, len(leaf_blob), 0)]))
    else:
        leaf_blob = b""
        root_blob = gzip.compress(encode_directory(entries))

    root_off = 127
    meta_off = root_off + len(root_blob)
    leaf_off = meta_off + len(meta)
    data_off = leaf_off + len(leaf_blob)

    zooms = [z for (z, _x, _y) in tiles]
    header = bytearray(127)
    header[0:8] = struct.pack("<7sB", b"PMTiles", 3)
    struct.pack_into("<11Q", header, 8,
                     root_off, len(root_blob), meta_off, len(meta),
                     leaf_off, len(leaf_blob), data_off, len(data),
                     len(items), len(entries), len(items))
    struct.pack_into("<6B", header, 96, 1, 2, 2, 1, min(zooms), max(zooms))
    struct.pack_into("<4i", header, 102,
                     int(bounds[0] * 1e7), int(bounds[1] * 1e7),
                     int(bounds[2] * 1e7), int(bounds[3] * 1e7))
    header[118] = max(zooms)
    struct.pack_into("<2i", header, 119,
                     int((bounds[0] + bounds[2]) / 2 * 1e7),
                     int((bounds[1] + bounds[3]) / 2 * 1e7))

    return bytes(header) + root_blob + meta + leaf_blob + bytes(data)