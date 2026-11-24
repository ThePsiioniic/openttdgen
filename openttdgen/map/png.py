"""Minimal PNG reader for elevation tiles.

Handles 8-bit, non-interlaced grayscale, RGB and RGBA.
"""
from __future__ import annotations

import struct
import zlib

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# Color type -> samples per pixel.
_CHANNELS = {0: 1, 2: 3, 4: 2, 6: 4}


class PNGError(Exception):
    pass


def decode(data: bytes) -> tuple[int, int, int, bytearray]:
    """Return (width, height, channels, pixels) with pixels row-major."""
    if data[:8] != PNG_MAGIC:
        raise PNGError("not a PNG")

    pos = 8
    width = height = depth = color = 0
    interlace = 0
    idat: list[bytes] = []
    seen_header = False

    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        payload = data[pos + 8:pos + 8 + length]
        pos += 12 + length  # length, type, payload, CRC

        if kind == b"IHDR":
            (width, height, depth, color,
             _compression, _filter, interlace) = struct.unpack(">IIBBBBB", payload)
            seen_header = True
        elif kind == b"IDAT":
            idat.append(payload)
        elif kind == b"IEND":
            break

    if not seen_header:
        raise PNGError("PNG has no header chunk")
    if depth != 8:
        raise PNGError("only 8-bit PNGs are supported, got %d" % depth)
    if interlace:
        raise PNGError("interlaced PNGs are not supported")
    if color not in _CHANNELS:
        raise PNGError("unsupported color type %d" % color)

    channels = _CHANNELS[color]
    stride = width * channels
    raw = zlib.decompress(b"".join(idat))
    expected = height * (stride + 1)
    if len(raw) < expected:
        raise PNGError("PNG data is short: %d bytes, expected %d"
                       % (len(raw), expected))

    return width, height, channels, _unfilter(raw, height, stride, channels)


def _unfilter(raw: bytes, height: int, stride: int, bpp: int) -> bytearray:
    out = bytearray(height * stride)
    previous = bytearray(stride)
    pos = 0
    for y in range(height):
        method = raw[pos]
        pos += 1
        line = bytearray(raw[pos:pos + stride])
        pos += stride

        if method == 0:
            pass
        elif method == 1:                                   # Sub
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif method == 2:                                   # Up
            for i in range(stride):
                line[i] = (line[i] + previous[i]) & 0xFF
        elif method == 3:                                   # Average
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + previous[i]) >> 1)) & 0xFF
        elif method == 4:                                   # Paeth
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                up = previous[i]
                upleft = previous[i - bpp] if i >= bpp else 0
                guess = left + up - upleft
                da, db, dc = abs(guess - left), abs(guess - up), abs(guess - upleft)
                if da <= db and da <= dc:
                    pick = left
                elif db <= dc:
                    pick = up
                else:
                    pick = upleft
                line[i] = (line[i] + pick) & 0xFF
        else:
            raise PNGError("unknown filter %d on row %d" % (method, y))

        out[y * stride:(y + 1) * stride] = line
        previous = line
    return out