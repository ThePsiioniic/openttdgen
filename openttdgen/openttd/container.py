from __future__ import annotations

import lzma
import zlib
from dataclasses import dataclass
from pathlib import Path

TAG_TO_METHOD = {
    b"OTTN": "none",
    b"OTTZ": "zlib",
    b"OTTX": "lzma",
    b"OTTD": "lzo",
}
METHOD_TO_TAG = {v: k for k, v in TAG_TO_METHOD.items()}

# OpenTTD writes lzma preset 2 (saveload.cpp). Preset 6 is a sixth smaller and
# loads the same.
DEFAULT_LEVEL = {"none": None, "zlib": 6, "lzma": 6}

MAX_LEVEL = "max"
MAX_PRESET = {"zlib": 9, "lzma": 9 | lzma.PRESET_EXTREME}

LZO_ERROR = ("LZO-compressed savegames (tag 'OTTD') are not supported. "
             "Load and re-save the file in a modern OpenTTD to convert it.")

# Compressed bytes fed per step when reading only the start of a payload.
HEAD_BLOCK = 1 << 16


class ContainerError(Exception):
    pass


@dataclass
class Container:
    method: str
    version: int
    minor: int
    payload: bytes


def decompress(method: str, blob: bytes) -> bytes:
    if method == "none":
        return blob
    if method == "zlib":
        return zlib.decompress(blob)
    if method == "lzma":
        # FORMAT_AUTO matches OpenTTD's lzma_auto_decoder.
        return lzma.decompress(blob, format=lzma.FORMAT_AUTO)
    raise ContainerError(LZO_ERROR)


def decompress_head(method: str, fh, limit: int) -> bytes:
    # At most limit bytes, reading no more of fh than that takes.
    if method == "none":
        return fh.read(limit)
    if method == "lzma":
        return lzma.LZMAFile(fh, format=lzma.FORMAT_AUTO).read(limit)
    if method != "zlib":
        raise ContainerError(LZO_ERROR)
    decompressor = zlib.decompressobj()
    out = bytearray()
    while len(out) < limit and not decompressor.eof:
        data = decompressor.unconsumed_tail or fh.read(HEAD_BLOCK)
        if not data:
            break
        out += decompressor.decompress(data, limit - len(out))
    return bytes(out)


def resolve_level(method: str, level: int | str | None) -> int | None:
    if method not in DEFAULT_LEVEL:
        raise ContainerError(f"cannot write {method}-compressed savegames")
    if method == "none":
        return None
    if level is None:
        return DEFAULT_LEVEL[method]
    if level == MAX_LEVEL:
        return MAX_PRESET[method]
    if isinstance(level, int) and 0 <= level <= 9:
        return level
    raise ContainerError("compression level must be 0-9 or %r, not %r"
                         % (MAX_LEVEL, level))


def read_header(raw: bytes) -> tuple[str, int, int]:
    if len(raw) < 8:
        raise ContainerError("file is too short to be an OpenTTD savegame")
    tag = raw[:4]
    method = TAG_TO_METHOD.get(tag)
    if method is None:
        raise ContainerError(
            f"not an OpenTTD savegame/scenario: unknown format tag {tag!r} "
            f"(expected one of {', '.join(t.decode() for t in TAG_TO_METHOD)})"
        )
    header = int.from_bytes(raw[4:8], "big")
    return method, header >> 16, header & 0xFFFF


def read_container(path: str | Path) -> Container:
    raw = Path(path).read_bytes()
    method, version, minor = read_header(raw)
    return Container(method=method, version=version, minor=minor,
                     payload=decompress(method, raw[8:]))


def read_container_head(path: str | Path, limit: int) -> Container:
    # The payload stops after limit bytes, or earlier at its real end.
    with Path(path).open("rb") as fh:
        method, version, minor = read_header(fh.read(8))
        payload = decompress_head(method, fh, limit)
    return Container(method=method, version=version, minor=minor, payload=payload)


def _compressor(method: str, level: int | str | None):
    if method == "none":
        class _Passthrough:
            @staticmethod
            def compress(data):
                return data

            @staticmethod
            def flush():
                return b""
        return _Passthrough()
    if method == "zlib":
        return zlib.compressobj(resolve_level(method, level))
    if method == "lzma":
        return lzma.LZMACompressor(
            format=lzma.FORMAT_XZ,
            check=lzma.CHECK_CRC32,
            preset=resolve_level(method, level),
        )
    raise ContainerError("cannot write %s-compressed savegames" % method)


def _header_bytes(method: str, version: int, minor: int) -> bytes:
    header = ((version & 0xFFFF) << 16) | (minor & 0xFFFF)
    return METHOD_TO_TAG[method] + header.to_bytes(4, "big")


def write_container(
    path: str | Path,
    container: Container,
    method: str | None = None,
    level: int | str | None = None,
) -> None:
    write_container_stream(path, method or container.method, container.version,
                           container.minor, [container.payload], level)


def write_container_stream(
    path: str | Path,
    method: str,
    version: int,
    minor: int,
    parts,
    level: int | str | None = None,
) -> None:
    compressor = _compressor(method, level)
    with Path(path).open("wb") as fh:
        fh.write(_header_bytes(method, version, minor))
        for part in parts:
            if part:
                block = compressor.compress(part)
                if block:
                    fh.write(block)
        tail = compressor.flush()
        if tail:
            fh.write(tail)
