from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen import Savegame, serialize_chunks
from openttdgen.openttd.binary import write_gamma, write_string
from openttdgen.openttd.chunks import (
    CH_ARRAY,
    CH_RIFF,
    CH_SPARSE_ARRAY,
    CH_TABLE,
    Chunk,
    parse_chunks,
)
from openttdgen.openttd.container import (
    MAX_LEVEL,
    Container,
    ContainerError,
    read_container,
    read_container_head,
    resolve_level,
    write_container,
)
from openttdgen.openttd.tiles import MP_CLEAR, MP_VOID, MapError
from openttdgen.scenario.plant import MAP_SIZE_HEAD, map_size
from openttdgen.util.pgm import read_pgm, write_pgm

SIZE_X = SIZE_Y = 64
NUM_TILES = SIZE_X * SIZE_Y
SL_VERSION = 300


def _block(payload: bytes) -> bytes:
    """Frame one array element: gamma(len + 1) + payload."""
    return write_gamma(len(payload) + 1) + payload


def _maps_chunk() -> Chunk:
    header = b"\x06" + write_string("dim_x") + b"\x06" + write_string("dim_y") + b"\x00"
    element = SIZE_X.to_bytes(4, "big") + SIZE_Y.to_bytes(4, "big")
    body = _block(header) + _block(element) + b"\x00"
    return Chunk(id=b"MAPS", type=CH_TABLE, body=body)


def _synthetic_payload() -> bytes:
    tile_types = bytearray(NUM_TILES)
    for y in range(SIZE_Y):
        for x in range(SIZE_X):
            if x == SIZE_X - 1 or y == SIZE_Y - 1:
                tile_types[y * SIZE_X + x] = MP_VOID << 4
            else:
                tile_types[y * SIZE_X + x] = MP_CLEAR << 4

    heights = bytes((i * 7) % 16 for i in range(NUM_TILES))

    chunks = [_maps_chunk()]
    chunks.append(Chunk(b"MAPT", CH_RIFF, bytes(tile_types)))
    chunks.append(Chunk(b"MAPH", CH_RIFF, heights))
    for cid in (b"MAPO", b"M3LO", b"M3HI", b"MAP5", b"MAPE", b"MAP7"):
        chunks.append(Chunk(cid, CH_RIFF, bytes(NUM_TILES)))
    for cid in (b"MAP2", b"MAP8"):
        chunks.append(Chunk(cid, CH_RIFF, bytes(NUM_TILES * 2)))

    # An opaque array chunk and a sparse one, to prove pass-through framing.
    chunks.append(Chunk(b"TOWN", CH_ARRAY,
                        _block(b"\x01\x02\x03") + _block(b"\x04\x05") + b"\x00"))
    chunks.append(Chunk(b"STNS", CH_SPARSE_ARRAY,
                        _block(write_gamma(5) + b"\xaa\xbb")
                        + _block(write_gamma(9000) + b"\xcc") + b"\x00"))
    return serialize_chunks(chunks)


@pytest.fixture
def scenario(tmp_path: Path) -> Path:
    path = tmp_path / "template.scn"
    write_container(path, Container("none", SL_VERSION, 0, _synthetic_payload()))
    return path


# Container and chunks

def test_container_roundtrip_all_methods(tmp_path: Path) -> None:
    payload = _synthetic_payload()
    for method in ("none", "zlib", "lzma"):
        path = tmp_path / ("t-%s.scn" % method)
        write_container(path, Container(method, SL_VERSION, 0, payload))
        got = read_container(path)
        assert got.method == method
        assert got.version == SL_VERSION
        assert got.payload == payload


@pytest.mark.parametrize("method", ["none", "zlib", "lzma"])
def test_container_head_is_a_prefix(tmp_path: Path, method: str) -> None:
    payload = _synthetic_payload()
    path = tmp_path / ("h-%s.scn" % method)
    write_container(path, Container(method, SL_VERSION, 0, payload))
    head = read_container_head(path, 100)
    assert (head.method, head.version, head.payload) == (method, SL_VERSION, payload[:100])
    assert read_container_head(path, len(payload) + 100).payload == payload


@pytest.mark.parametrize("method", ["none", "zlib", "lzma"])
def test_map_size_reads_past_a_large_chunk(tmp_path: Path, method: str) -> None:
    chunks, _ = parse_chunks(_synthetic_payload())
    # Larger than the first read, so MAPS is only found on a retry.
    chunks.insert(0, Chunk(b"SLXI", CH_RIFF, os.urandom(MAP_SIZE_HEAD * 2)))
    path = tmp_path / ("m-%s.scn" % method)
    write_container(path, Container(method, SL_VERSION, 0, serialize_chunks(chunks)))
    assert map_size(path) == (SIZE_X, SIZE_Y)


def test_map_size_without_maps(tmp_path: Path) -> None:
    path = tmp_path / "nomaps.scn"
    payload = serialize_chunks([Chunk(b"TOWN", CH_ARRAY, _block(b"\x01") + b"\x00")])
    write_container(path, Container("lzma", SL_VERSION, 0, payload))
    with pytest.raises(MapError, match="no MAPS chunk"):
        map_size(path)


def test_max_level_still_reads(scenario: Path, tmp_path: Path) -> None:
    out = tmp_path / "max.scn"
    Savegame.load(scenario).save(out, method="lzma", level=MAX_LEVEL)
    assert read_container(out).payload == _synthetic_payload()


def test_bad_levels_are_refused() -> None:
    for level in (10, -1, "best"):
        with pytest.raises(ContainerError, match="0-9 or 'max'"):
            resolve_level("lzma", level)
    with pytest.raises(ContainerError, match="cannot write lzo"):
        resolve_level("lzo", None)


def test_chunk_stream_is_byte_identical(scenario: Path) -> None:
    sg = Savegame.load(scenario, keep_original=True)
    assert sg.is_byte_identical()


def test_big_riff_header_matches_the_patch_pack() -> None:
    """Expected bytes copied from a 16384 map, whose MAPT is exactly 2^28 bytes."""
    from openttdgen.openttd.chunks import riff_header
    assert riff_header(b"MAPT", CH_RIFF, 1 << 28) == bytes.fromhex(
        "4d415054" "0f" "00000001" "00" "000000" "00000001")
    assert riff_header(b"MAPT", CH_RIFF, (1 << 28) - 1) == bytes.fromhex(
        "4d415054" "f0" "ffff" "ff")
    assert riff_header(b"MAP2", CH_RIFF, (5 << 28) + 0x0123456) == bytes.fromhex(
        "4d415032" "0f" "00000001" "00" "123456" "00000005")


def test_extended_riff_header_is_parsed_and_rewritten() -> None:
    from openttdgen.openttd.chunks import parse_chunks
    body = b"\x70" * 6
    extended = (b"MAPT" + bytes.fromhex("0f 00000001 00 000006 00000000") + body
                + b"\x00\x00\x00\x00")
    chunks, tail = parse_chunks(extended)
    assert [(c.id, c.type, c.body) for c in chunks] == [(b"MAPT", CH_RIFF, body)]
    assert tail == b""
    # Small enough for the plain header, so it comes back in the plain framing.
    assert serialize_chunks(chunks) == b"MAPT" + bytes.fromhex("00 000006") + body + b"\x00" * 4

    with pytest.raises(Exception, match="extended header flags"):
        parse_chunks(b"MAPT" + bytes.fromhex("0f 00000002 00 000006") + body + b"\x00" * 4)


# Map editing


def test_only_touched_chunks_change(scenario: Path, tmp_path: Path) -> None:
    sg = Savegame.load(scenario)
    sg.map.set_height(0, 3)
    out = tmp_path / "patched.scn"
    sg.save(out)

    before = {c.id: c.body for c in Savegame.load(scenario).chunks}
    after = {c.id: c.body for c in Savegame.load(out).chunks}
    assert set(before) == set(after)
    assert {cid for cid in before if before[cid] != after[cid]} == {b"MAPH"}


@pytest.mark.parametrize("method", ["none", "zlib", "lzma"])
def test_streaming_save_matches_the_buffered_payload(
    scenario: Path, tmp_path: Path, method: str
) -> None:
    """save() streams chunk by chunk, so it must match payload() exactly."""
    sg = Savegame.load(scenario)
    sg.map.set_height(3, 7)
    out = tmp_path / ("s-%s.scn" % method)
    sg.save(out, method=method)
    assert read_container(out).payload == sg.payload()
    assert Savegame.load(out).map.get_height(3) == 7


# Optional, only with a real scenario

@pytest.mark.skipif(
    not os.environ.get("OPENTTDGEN_TEST_SCN"),
    reason="set OPENTTDGEN_TEST_SCN to a real .scn/.sav to run this",
)
def test_real_savegame_roundtrip() -> None:
    sg = Savegame.load(os.environ["OPENTTDGEN_TEST_SCN"], keep_original=True)
    assert sg.is_byte_identical()


def test_cli_height_roundtrip(scenario: Path, tmp_path: Path) -> None:
    from openttdgen.cli import main

    pgm = tmp_path / "heights.pgm"
    assert main(["export-heights", str(scenario), str(pgm)]) == 0

    width, height, data = read_pgm(pgm)
    edited = bytearray(data)
    for i in range(len(edited)):
        edited[i] = 5
    write_pgm(pgm, width, height, bytes(edited))

    out = tmp_path / "out.scn"
    assert main(["import-heights", str(scenario), str(out),
                 "--heights", str(pgm)]) == 0

    m = Savegame.load(out).map
    assert m.get_height(m.index(4, 4)) == 5
    # Void tiles keep whatever the template had.
    void = m.index(SIZE_X - 1, 4)
    assert m.get_height(void) == Savegame.load(scenario).map.get_height(void)


def test_plant_towns_refuses_house_options_without_houses(capsys) -> None:
    from openttdgen.cli import main

    assert main(["plant-towns", "t.scn", "o.scn", "--towns", "t.json",
                 "--dem", "--no-roads"]) == 1
    assert "--dem, --no-roads only work with --houses" in capsys.readouterr().err
