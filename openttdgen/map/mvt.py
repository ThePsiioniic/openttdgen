from __future__ import annotations

import struct
from dataclasses import dataclass

POINT = 1
LINESTRING = 2
POLYGON = 3

_CMD_MOVE_TO = 1
_CMD_LINE_TO = 2
_CMD_CLOSE_PATH = 7


class MVTError(Exception):
    pass


def varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def _fields(buf: bytes, start: int = 0, end: int | None = None):
    if end is None:
        end = len(buf)
    pos = start
    while pos < end:
        key, pos = varint(buf, pos)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, pos = varint(buf, pos)
            yield field, wire, value
        elif wire == 2:
            length, pos = varint(buf, pos)
            yield field, wire, buf[pos:pos + length]
            pos += length
        elif wire == 5:
            yield field, wire, buf[pos:pos + 4]
            pos += 4
        elif wire == 1:
            yield field, wire, buf[pos:pos + 8]
            pos += 8
        else:
            raise MVTError("unsupported wire type %d at %d" % (wire, pos))


def _packed(buf: bytes) -> list[int]:
    out: list[int] = []
    pos = 0
    end = len(buf)
    while pos < end:
        value, pos = varint(buf, pos)
        out.append(value)
    return out


def _zigzag(value: int) -> int:
    return (value >> 1) ^ -(value & 1)


def _parse_value(buf: bytes):
    for field, _wire, value in _fields(buf):
        if field == 1:
            return bytes(value).decode("utf-8", "replace")
        if field == 2:
            return struct.unpack("<f", value)[0]
        if field == 3:
            return struct.unpack("<d", value)[0]
        if field in (4, 5):
            return value
        if field == 6:
            return _zigzag(value)
        if field == 7:
            return bool(value)
    return None


def decode_geometry(commands: list[int], geom_type: int) -> list[list[tuple[int, int]]]:
    parts: list[list[tuple[int, int]]] = []
    current: list[tuple[int, int]] | None = None
    x = y = 0
    i = 0
    n = len(commands)
    while i < n:
        header = commands[i]
        i += 1
        command = header & 0x7
        count = header >> 3
        if command == _CMD_MOVE_TO:
            if i + 2 * count > n:
                raise MVTError("truncated MoveTo")
            for _ in range(count):
                x += _zigzag(commands[i])
                y += _zigzag(commands[i + 1])
                i += 2
                if geom_type == POINT:
                    if current is None:
                        current = []
                        parts.append(current)
                    current.append((x, y))
                else:
                    current = [(x, y)]
                    parts.append(current)
        elif command == _CMD_LINE_TO:
            if current is None:
                raise MVTError("LineTo before MoveTo")
            if i + 2 * count > n:
                raise MVTError("truncated LineTo")
            for _ in range(count):
                x += _zigzag(commands[i])
                y += _zigzag(commands[i + 1])
                i += 2
                current.append((x, y))
        elif command == _CMD_CLOSE_PATH:
            if current is None:
                raise MVTError("ClosePath before MoveTo")
            if current[0] != current[-1]:
                current.append(current[0])
        else:
            raise MVTError("unknown geometry command %d" % command)
    return parts


class Feature:

    __slots__ = ("attributes", "id", "type", "_commands", "_geometry")

    def __init__(self, id: int | None, type: int, attributes: dict,
                 geometry: list[list[tuple[int, int]]] | None = None,
                 commands: bytes | None = None) -> None:
        self.id = id
        self.type = type
        self.attributes = attributes
        self._geometry = geometry
        self._commands = commands

    @property
    def geometry(self) -> list[list[tuple[int, int]]]:
        if self._geometry is None:
            commands = _packed(self._commands) if self._commands else []
            self._geometry = decode_geometry(commands, self.type)
        return self._geometry

    def first_point(self) -> tuple[int, int] | None:
        if not self.geometry or not self.geometry[0]:
            return None
        return self.geometry[0][0]


@dataclass
class Layer:
    name: str
    version: int
    extent: int
    features: list[Feature]

    def __iter__(self):
        return iter(self.features)


def _decode_layer(buf: bytes) -> Layer:
    name = ""
    version = 1
    extent = 4096
    keys: list[str] = []
    values: list = []
    raw_features: list[bytes] = []

    for field, _wire, value in _fields(buf):
        if field == 1:
            name = bytes(value).decode("utf-8", "replace")
        elif field == 2:
            raw_features.append(value)
        elif field == 3:
            keys.append(bytes(value).decode("utf-8", "replace"))
        elif field == 4:
            values.append(_parse_value(value))
        elif field == 5:
            extent = value
        elif field == 15:
            version = value

    features = []
    for raw in raw_features:
        fid = None
        gtype = 0
        tags: list[int] = []
        commands = b""
        for field, _wire, value in _fields(raw):
            if field == 1:
                fid = value
            elif field == 2:
                tags = _packed(value)
            elif field == 3:
                gtype = value
            elif field == 4:
                commands = value
        attributes = {}
        for i in range(0, len(tags) - 1, 2):
            ki, vi = tags[i], tags[i + 1]
            if ki < len(keys) and vi < len(values):
                attributes[keys[ki]] = values[vi]
        features.append(Feature(fid, gtype, attributes, commands=commands))

    return Layer(name=name, version=version, extent=extent, features=features)


def decode_tile(buf: bytes, layers: set[str] | None = None) -> dict[str, Layer]:
    out: dict[str, Layer] = {}
    for field, _wire, value in _fields(buf):
        if field != 3:
            continue
        if layers is not None and _peek_layer_name(value) not in layers:
            continue
        layer = _decode_layer(value)
        out[layer.name] = layer
    return out


def _peek_layer_name(buf: bytes) -> str:
    for field, _wire, value in _fields(buf):
        if field == 1:
            return bytes(value).decode("utf-8", "replace")
    return ""