"""Minimal binary PGM (P5) reader and writer, for editing terrain in an image editor."""
from __future__ import annotations

from pathlib import Path


class PGMError(Exception):
    pass


def write_pgm(path: str | Path, width: int, height: int, data: bytes) -> None:
    if len(data) != width * height:
        raise PGMError("expected %d bytes, got %d" % (width * height, len(data)))
    header = ("P5\n%d %d\n255\n" % (width, height)).encode("ascii")
    Path(path).write_bytes(header + data)


def _next_token(data: bytes, pos: int) -> tuple[bytes, int]:
    while pos < len(data):
        if data[pos:pos + 1].isspace():
            pos += 1
        elif data[pos:pos + 1] == b"#":
            while pos < len(data) and data[pos:pos + 1] != b"\n":
                pos += 1
        else:
            break
    start = pos
    while pos < len(data) and not data[pos:pos + 1].isspace():
        pos += 1
    if start == pos:
        raise PGMError("truncated PGM header")
    return data[start:pos], pos


def read_pgm(path: str | Path) -> tuple[int, int, bytes]:
    raw = Path(path).read_bytes()
    magic, pos = _next_token(raw, 0)
    if magic != b"P5":
        raise PGMError("only binary PGM (P5) is supported, got %r" % magic)
    width_tok, pos = _next_token(raw, pos)
    height_tok, pos = _next_token(raw, pos)
    maxval_tok, pos = _next_token(raw, pos)
    width, height, maxval = int(width_tok), int(height_tok), int(maxval_tok)
    if maxval > 255:
        raise PGMError("16-bit PGM is not supported (maxval %d)" % maxval)
    pos += 1  # exactly one whitespace byte separates header from raster
    data = raw[pos:pos + width * height]
    if len(data) != width * height:
        raise PGMError("PGM raster is short: expected %d bytes, got %d"
                       % (width * height, len(data)))
    return width, height, data