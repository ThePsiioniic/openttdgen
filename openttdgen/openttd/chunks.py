from __future__ import annotations

from dataclasses import dataclass, field

from .binary import BinaryError, Reader, write_gamma, write_string

CH_RIFF = 0
CH_ARRAY = 1
CH_SPARSE_ARRAY = 2
CH_TABLE = 3
CH_SPARSE_TABLE = 4
CH_EXT_HDR = 15

# JGR's Patch Pack chunk extended header flags (src/sl/saveload.h).
SLCEHF_BIG_RIFF = 1 << 0
BIG_RIFF_FROM = 1 << 28

CH_TYPE_NAMES = {
    CH_RIFF: "RIFF",
    CH_ARRAY: "ARRAY",
    CH_SPARSE_ARRAY: "SPARSE_ARRAY",
    CH_TABLE: "TABLE",
    CH_SPARSE_TABLE: "SPARSE_TABLE",
}

# VarTypes, low nibble (src/saveload/saveload.h)
SLE_FILE_END = 0
SLE_FILE_I8 = 1
SLE_FILE_U8 = 2
SLE_FILE_I16 = 3
SLE_FILE_U16 = 4
SLE_FILE_I32 = 5
SLE_FILE_U32 = 6
SLE_FILE_I64 = 7
SLE_FILE_U64 = 8
SLE_FILE_STRINGID = 9
SLE_FILE_STRING = 10
SLE_FILE_STRUCT = 11
SLE_FILE_TYPE_MASK = 0x0F
SLE_FILE_HAS_LENGTH_FIELD = 0x10

_SCALARS = {
    SLE_FILE_I8: (1, True),
    SLE_FILE_U8: (1, False),
    SLE_FILE_I16: (2, True),
    SLE_FILE_U16: (2, False),
    SLE_FILE_I32: (4, True),
    SLE_FILE_U32: (4, False),
    SLE_FILE_I64: (8, True),
    SLE_FILE_U64: (8, False),
    SLE_FILE_STRINGID: (2, False),
}

_TYPE_NAMES = {
    SLE_FILE_I8: "i8", SLE_FILE_U8: "u8", SLE_FILE_I16: "i16", SLE_FILE_U16: "u16",
    SLE_FILE_I32: "i32", SLE_FILE_U32: "u32", SLE_FILE_I64: "i64", SLE_FILE_U64: "u64",
    SLE_FILE_STRINGID: "stringid", SLE_FILE_STRING: "string", SLE_FILE_STRUCT: "struct",
}


class ChunkError(Exception):
    pass


@dataclass
class Block:
    """One length-prefixed block inside an array-like chunk."""

    data: bytes
    index: int | None = None
    is_header: bool = False


@dataclass
class Field:
    type_byte: int
    name: str
    sub: list[Field] | None = None

    @property
    def base_type(self) -> int:
        return self.type_byte & SLE_FILE_TYPE_MASK

    @property
    def has_length_field(self) -> bool:
        return bool(self.type_byte & SLE_FILE_HAS_LENGTH_FIELD)

    def describe(self) -> str:
        name = _TYPE_NAMES.get(self.base_type, "?%d" % self.base_type)
        if self.has_length_field:
            name = "list<%s>" % name
        return "%s: %s" % (self.name, name)


@dataclass
class Chunk:
    id: bytes
    type: int
    body: bytes = field(repr=False, default=b"")

    @property
    def label(self) -> str:
        return self.id.decode("ascii", "replace")

    @property
    def type_name(self) -> str:
        return CH_TYPE_NAMES.get(self.type, "UNKNOWN(%d)" % self.type)

    @property
    def is_riff(self) -> bool:
        return self.type == CH_RIFF

    @property
    def is_sparse(self) -> bool:
        return self.type in (CH_SPARSE_ARRAY, CH_SPARSE_TABLE)

    @property
    def has_table_header(self) -> bool:
        return self.type in (CH_TABLE, CH_SPARSE_TABLE)

    def blocks(self) -> list[Block]:
        if self.is_riff:
            raise ChunkError("chunk %s is RIFF; use .body" % self.label)
        out: list[Block] = []
        r = Reader(self.body)
        first = self.has_table_header
        while True:
            length = r.gamma()
            if length == 0:
                break
            payload = r.read(length - 1)
            if first:
                out.append(Block(data=payload, is_header=True))
                first = False
                continue
            index = None
            if self.is_sparse:
                # The sparse index lives inside the element's own length.
                sub = Reader(payload)
                index = sub.gamma()
                payload = payload[sub.pos:]
            out.append(Block(data=payload, index=index))
        return out

    def table_header(self) -> list[Field] | None:
        if not self.has_table_header:
            return None
        blocks = self.blocks()
        if not blocks or not blocks[0].is_header:
            return None
        return parse_table_header(blocks[0].data)

    def header_bytes(self) -> bytes:
        if self.is_riff:
            return riff_header(self.id, self.type, len(self.body))
        return self.id + bytes([self.type & 0x0F])


def riff_header(chunk_id: bytes, ctype: int, length: int) -> bytes:
    if length >= 1 << 60:
        raise ChunkError("RIFF chunk %r too large: %d bytes" % (chunk_id, length))
    big = length >= BIG_RIFF_FROM
    out = bytearray(chunk_id)
    if big:
        out.append(CH_EXT_HDR)
        out += SLCEHF_BIG_RIFF.to_bytes(4, "big")
    out.append((ctype & 0x0F) | (((length >> 24) & 0x0F) << 4))
    out.append((length >> 16) & 0xFF)
    out += (length & 0xFFFF).to_bytes(2, "big")
    if big:
        out += (length >> 28).to_bytes(4, "big")
    return bytes(out)


def parse_chunks(payload: bytes) -> tuple[list[Chunk], bytes]:
    chunks: list[Chunk] = []
    r = Reader(payload)
    while (chunk := read_chunk(r)) is not None:
        chunks.append(chunk)
    return chunks, bytes(payload[r.pos:])


def read_chunk(r: Reader) -> Chunk | None:
    # None at the terminator.
    if r.remaining < 4:
        raise ChunkError("payload ended without a chunk terminator")
    chunk_id = r.read(4)
    if chunk_id == b"\x00\x00\x00\x00":
        return None
    type_byte = r.u8()
    ext_flags = 0
    if type_byte & 0x0F == CH_EXT_HDR:
        ext_flags = r.uint(4)
        type_byte = r.u8()
    ctype = type_byte & 0x0F
    if ext_flags & ~SLCEHF_BIG_RIFF or (ext_flags and ctype != CH_RIFF):
        raise ChunkError(
            "chunk %r: unknown extended header flags %#x at offset %d"
            % (chunk_id, ext_flags, r.pos - 1))
    if ctype == CH_RIFF:
        length = ((type_byte >> 4) << 24) | (r.u8() << 16) | r.u16()
        if ext_flags & SLCEHF_BIG_RIFF:
            length |= r.uint(4) << 28
        body = r.read(length)
    elif ctype in (CH_ARRAY, CH_SPARSE_ARRAY, CH_TABLE, CH_SPARSE_TABLE):
        start = r.pos
        while True:
            length = r.gamma()
            if length == 0:
                break
            r.read(length - 1)
        body = bytes(r.data[start:r.pos])  # includes the 0x00 terminator
    else:
        raise ChunkError(
            "chunk %r: unknown chunk type %d at offset %d"
            % (chunk_id, ctype, r.pos - 1)
        )
    return Chunk(id=chunk_id, type=ctype, body=body)


def iter_chunk_bytes(chunks: list[Chunk], tail: bytes = b""):
    for chunk in chunks:
        yield chunk.header_bytes()
        yield chunk.body
    yield b"\x00\x00\x00\x00"
    if tail:
        yield tail


def serialize_chunks(chunks: list[Chunk], tail: bytes = b"") -> bytes:
    out = bytearray()
    for part in iter_chunk_bytes(chunks, tail):
        out += part
    return bytes(out)


def _parse_header(r: Reader, depth: int = 0) -> list[Field]:
    fields: list[Field] = []
    while True:
        type_byte = r.u8()
        if type_byte == SLE_FILE_END:
            break
        fields.append(Field(type_byte=type_byte, name=r.string()))
    # Struct fields append their own header, in declaration order, after the
    # terminator of the list they appear in.
    for f in fields:
        if f.base_type == SLE_FILE_STRUCT and depth < 16:
            f.sub = _parse_header(r, depth + 1)
    return fields


def parse_table_header(data: bytes) -> list[Field] | None:
    try:
        return _parse_header(Reader(data))
    except Exception:
        return None


def _read_field(r: Reader, field: Field):
    base = field.base_type
    if base == SLE_FILE_STRING:
        return r.string()
    if base == SLE_FILE_STRUCT:
        if field.sub is None:
            raise ChunkError("struct field %r has no sub-header" % field.name)
        count = r.gamma() if field.has_length_field else 1
        rows = [_read_record(r, field.sub) for _ in range(count)]
        return rows if field.has_length_field else rows[0]
    size, signed = _SCALARS[base]
    if field.has_length_field:
        # The gamma is an element count, not a byte count. Checked on NGRF.param.
        count = r.gamma()
        return [r.sint(size) if signed else r.uint(size) for _ in range(count)]
    return r.sint(size) if signed else r.uint(size)


def _read_record(r: Reader, fields: list[Field]) -> dict:
    return {f.name: _read_field(r, f) for f in fields}


RAW_KEY = "_raw"
EXTRA_KEY = "_extra"


def decode_record(fields: list[Field], data: bytes) -> dict:
    r = Reader(data)
    out: dict = {}
    try:
        for f in fields:
            out[f.name] = _read_field(r, f)
    except BinaryError:
        return {RAW_KEY: bytes(data)}
    if r.pos != len(data):
        out[EXTRA_KEY] = bytes(data[r.pos:])
    return out


def _write_field(out: bytearray, field: Field, value) -> None:
    base = field.base_type
    if base == SLE_FILE_STRING:
        raw = (value or "").encode("utf-8") if isinstance(value, str) else bytes(value or b"")
        out += write_gamma(len(raw)) + raw
        return
    if base == SLE_FILE_STRUCT:
        if field.sub is None:
            raise ChunkError("struct field %r has no sub-header" % field.name)
        rows = value if field.has_length_field else [value]
        rows = list(rows or [])
        if field.has_length_field:
            out += write_gamma(len(rows))
        for row in rows:
            _write_record(out, field.sub, row)
        return
    size, signed = _SCALARS[base]
    if field.has_length_field:
        values = list(value or [])
        out += write_gamma(len(values))
        for item in values:
            out += int(item).to_bytes(size, "big", signed=signed)
        return
    out += int(value).to_bytes(size, "big", signed=signed)


def _write_record(out: bytearray, fields: list[Field], values: dict) -> None:
    for f in fields:
        if f.name not in values:
            raise ChunkError("record is missing field %r" % f.name)
        _write_field(out, f, values[f.name])


def encode_record(fields: list[Field], values: dict) -> bytes:
    if RAW_KEY in values:
        return bytes(values[RAW_KEY])
    out = bytearray()
    _write_record(out, fields, values)
    extra = values.get(EXTRA_KEY)
    if extra:
        out += extra
    return bytes(out)


def encode_table_header(fields: list[Field]) -> bytes:
    out = bytearray()
    _write_header(out, fields)
    return bytes(out)


def _write_header(out: bytearray, fields: list[Field]) -> None:
    for f in fields:
        out.append(f.type_byte)
        out += write_string(f.name)
    out.append(SLE_FILE_END)
    for f in fields:
        if f.base_type == SLE_FILE_STRUCT:
            if f.sub is None:
                raise ChunkError("struct field %r has no sub-header" % f.name)
            _write_header(out, f.sub)


def _framed(payload: bytes) -> bytes:
    return write_gamma(len(payload) + 1) + payload


def build_table_chunk(chunk_id: bytes, fields: list[Field], records,
                      sparse: bool = False) -> Chunk:
    body = bytearray(_framed(encode_table_header(fields)))
    for record in records:
        if sparse:
            index, values = record
            body += _framed(write_gamma(index) + encode_record(fields, values))
        else:
            body += _framed(encode_record(fields, record))
    body += b"\x00"
    return Chunk(id=chunk_id, type=CH_SPARSE_TABLE if sparse else CH_TABLE,
                 body=bytes(body))
