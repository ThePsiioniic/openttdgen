from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen import Savegame, serialize_chunks
from openttdgen.openttd.binary import write_gamma, write_string
from openttdgen.scenario.bridges import (
    AXIS_X,
    AXIS_Y,
    BRIDGE_ABOVE,
    DIAGDIR_NE,
    DIAGDIR_NW,
    DIAGDIR_SE,
    DIAGDIR_SW,
    HEAD_M8,
    IS_BRIDGE,
    TRANSPORT_ROAD,
    TUNNEL_CHUNK,
    BridgeError,
    build_bridge,
    build_tunnel,
    plan_bridge,
    plan_tunnel,
    remove_bridge,
)
from openttdgen.openttd.chunks import (
    CH_RIFF,
    CH_TABLE,
    Chunk,
    Field,
    build_table_chunk,
    decode_record,
)
from openttdgen.openttd.container import Container, write_container
from openttdgen.scenario.roads import (
    OWNER_TOWN,
    ROAD_M3,
    ROAD_M8,
    ROAD_MINUS_X,
    ROAD_MINUS_Y,
    ROAD_PLUS_Y,
    ROAD_TILE_DEPOT,
    ROAD_TYPE_BYTE,
)
from openttdgen.openttd.tiles import MP_CLEAR, MP_HOUSE, MP_ROAD, MP_TREES, MP_TUNNELBRIDGE, MP_VOID

SIZE = 32
NUM_TILES = SIZE * SIZE
SL_VERSION = 300
PAD = 4

# A channel three tiles wide sunk one level, so x=9 and x=13 are the banks.
# Heights are corners, so sinking corners 10 to 13 slopes both banks into it.
CHANNEL = (10, 11, 12)
SUNK_CORNERS = (10, 11, 12, 13)

# The patch pack's tunnel pool, as the real chunk declares it.
TUNN_FIELDS = [Field(0x06, "tile_n"), Field(0x06, "tile_s"),
               Field(0x02, "height"), Field(0x01, "is_chunnel"),
               Field(0x02, "style_n"), Field(0x02, "style_s")]


def _block(payload: bytes) -> bytes:
    return write_gamma(len(payload) + 1) + payload


def _maps_chunk() -> Chunk:
    header = b"\x06" + write_string("dim_x") + b"\x06" + write_string("dim_y") + b"\x00"
    element = SIZE.to_bytes(4, "big") + SIZE.to_bytes(4, "big")
    return Chunk(id=b"MAPS", type=CH_TABLE,
                 body=_block(header) + _block(element) + b"\x00")


def _payload() -> bytes:
    types = bytearray(NUM_TILES)
    heights = bytearray(NUM_TILES)
    for y in range(SIZE):
        for x in range(SIZE):
            t = y * SIZE + x
            edge = x == SIZE - 1 or y == SIZE - 1
            types[t] = (MP_VOID if edge else MP_CLEAR) << 4
            heights[t] = 0 if edge else (PAD - 1 if x in SUNK_CORNERS else PAD)

    chunks = [_maps_chunk(),
              Chunk(b"MAPT", CH_RIFF, bytes(types)),
              Chunk(b"MAPH", CH_RIFF, bytes(heights))]
    for cid in (b"MAPO", b"M3LO", b"M3HI", b"MAP5", b"MAPE", b"MAP7"):
        chunks.append(Chunk(cid, CH_RIFF, bytes(NUM_TILES)))
    for cid in (b"MAP2", b"MAP8"):
        chunks.append(Chunk(cid, CH_RIFF, bytes(NUM_TILES * 2)))
    chunks.append(build_table_chunk(b"TUNN", TUNN_FIELDS, []))
    return serialize_chunks(chunks)


@pytest.fixture
def sg(tmp_path: Path) -> Savegame:
    path = tmp_path / "t.scn"
    write_container(path, Container("none", SL_VERSION, 0, _payload()))
    return Savegame.load(path)


def _sink(sg: Savegame, x: int, y: int, level: int) -> None:
    sg.map.height[sg.map.index(x, y)] = level


# Building

def test_builds_across_a_channel(sg: Savegame) -> None:
    out = build_bridge(sg, 9, 5, 13, 5)
    assert out.span == 5 and out.axis == AXIS_X and out.deck == PAD
    assert out.marked == 3

    m = sg.map
    a, b = m.index(9, 5), m.index(13, 5)
    assert m.tile_type(a) == MP_TUNNELBRIDGE and m.tile_type(b) == MP_TUNNELBRIDGE
    assert m.m5[a] == IS_BRIDGE | (TRANSPORT_ROAD << 2) | DIAGDIR_SW
    assert m.m5[b] == IS_BRIDGE | (TRANSPORT_ROAD << 2) | DIAGDIR_NE
    assert m.m8[a] == HEAD_M8
    assert m.m6[a] == m.m6[b] == 5 << 2


def test_marks_only_the_tiles_between(sg: Savegame) -> None:
    build_bridge(sg, 9, 5, 13, 5)
    m = sg.map
    for x in CHANNEL:
        assert m.type[m.index(x, 5)] & BRIDGE_ABOVE == AXIS_X << 2
    for x in (9, 13):
        assert m.type[m.index(x, 5)] & BRIDGE_ABOVE == 0   # heads carry none
    assert m.type[m.index(11, 6)] & BRIDGE_ABOVE == 0      # next row untouched


def test_clears_trees_under_the_span(sg: Savegame) -> None:
    m = sg.map
    for x in CHANNEL:
        m.type[m.index(x, 5)] = MP_TREES << 4
        m.m5[m.index(x, 5)] = 0xC3
    build_bridge(sg, 9, 5, 13, 5)
    for x in CHANNEL:
        t = m.index(x, 5)
        assert m.tile_type(t) == MP_CLEAR and m.m5[t] == 3
        assert m.type[t] & BRIDGE_ABOVE == AXIS_X << 2


def test_y_axis_uses_the_other_marker(sg: Savegame) -> None:
    for y in (10, 11, 12, 13):
        for x in range(1, SIZE - 1):
            _sink(sg, x, y, PAD - 1)
    out = build_bridge(sg, 20, 9, 20, 13)
    assert out.axis == AXIS_Y
    m = sg.map
    assert m.m5[m.index(20, 9)] == IS_BRIDGE | (TRANSPORT_ROAD << 2) | DIAGDIR_SE
    assert m.m5[m.index(20, 13)] == IS_BRIDGE | (TRANSPORT_ROAD << 2) | DIAGDIR_NW
    assert m.type[m.index(20, 11)] & BRIDGE_ABOVE == AXIS_Y << 2


def test_joins_an_abutting_road(sg: Savegame) -> None:
    m = sg.map
    stub = m.index(8, 5)
    m.type[stub] = ROAD_TYPE_BYTE
    m.m1[stub] = OWNER_TOWN
    m.m3[stub] = ROAD_M3
    m.m5[stub] = ROAD_MINUS_X
    m.m8[stub] = ROAD_M8
    out = build_bridge(sg, 9, 5, 13, 5)
    assert out.roads_linked == 1
    assert m.m5[stub] == ROAD_MINUS_X | 2          # now also points at the ramp


def test_remove_puts_back_the_road_it_replaced(sg: Savegame) -> None:
    m = sg.map
    stub = m.index(8, 5)
    m.type[stub] = ROAD_TYPE_BYTE
    m.m1[stub] = OWNER_TOWN
    m.m5[stub] = ROAD_MINUS_X
    build_bridge(sg, 9, 5, 13, 5)

    out = remove_bridge(sg, 13, 5)
    assert out.span == 5 and out.roads_left == 1
    west, east = m.index(9, 5), m.index(13, 5)
    assert m.tile_type(west) == MP_ROAD and m.m5[west] == ROAD_MINUS_X
    assert m.m1[west] == OWNER_TOWN
    assert m.tile_type(east) == MP_CLEAR, "no road led to the east ramp"
    for x in CHANNEL:
        assert m.type[m.index(x, 5)] & BRIDGE_ABOVE == 0
    assert plan_bridge(m, 9, 5, 13, 5)[1] is not None, "the site is free again"


def test_remove_refuses_a_tile_that_is_not_a_ramp(sg: Savegame) -> None:
    with pytest.raises(BridgeError, match="not a bridge ramp"):
        remove_bridge(sg, 9, 5)


# Refusals

def test_refuses_mismatched_levels(sg: Savegame) -> None:
    # A flat east bank at PAD. The west ramp's deck starts from its low corner,
    # PAD - 1, although its high corner is at PAD too.
    for y in (5, 6):
        _sink(sg, 13, y, PAD)
    problems, plan = plan_bridge(sg.map, 9, 5, 13, 5)
    assert plan is None
    assert any("different levels" in p for p in problems)


def test_pairs_a_flat_ramp_with_an_incline_by_its_low_corner(sg: Savegame) -> None:
    for y in (5, 6):
        _sink(sg, 14, y, PAD - 1)          # the east bank flat at PAD - 1
    problems, plan = plan_bridge(sg.map, 9, 5, 13, 5)
    assert not problems
    assert plan.deck == PAD


def test_builds_on_a_foundation_when_the_corner_is_away(sg: Savegame) -> None:
    _sink(sg, 9, 6, PAD - 1)                # only the north corner stays up
    problems, plan = plan_bridge(sg.map, 9, 5, 13, 5)
    assert not problems and plan.deck == PAD
    problems, plan = plan_bridge(sg.map, 9, 5, 13, 5, foundations=False)
    assert plan is None


def test_refuses_a_corner_raised_toward_the_span(sg: Savegame) -> None:
    for y in (5, 6):
        _sink(sg, 9, y, PAD - 1)
    _sink(sg, 10, 5, PAD)                   # only the west corner up
    problems, plan = plan_bridge(sg.map, 9, 5, 13, 5)
    assert plan is None
    assert any("toward the span" in p for p in problems)


def test_refuses_ground_above_the_deck(sg: Savegame) -> None:
    for y in (5, 6):
        _sink(sg, 11, y, PAD + 1)
        _sink(sg, 12, y, PAD + 1)
    problems, plan = plan_bridge(sg.map, 9, 5, 13, 5)
    assert plan is None
    assert any("rises above the deck" in p for p in problems)


def test_refuses_a_house_underneath(sg: Savegame) -> None:
    sg.map.type[sg.map.index(11, 5)] = MP_HOUSE << 4
    problems, plan = plan_bridge(sg.map, 9, 5, 13, 5)
    assert plan is None
    assert any("cannot sit under a bridge" in p for p in problems)


def test_refuses_to_cross_another_bridge(sg: Savegame) -> None:
    build_bridge(sg, 9, 5, 13, 5)
    problems, plan = plan_bridge(sg.map, 11, 3, 11, 7)
    assert plan is None
    assert any("already has a bridge" in p for p in problems)


def test_refuses_a_ramp_under_another_bridge(sg: Savegame) -> None:
    m = sg.map
    m.type[m.index(9, 5)] |= AXIS_Y << 2
    problems, plan = plan_bridge(m, 9, 5, 13, 5)
    assert plan is None
    assert any("ramp cannot sit under" in p for p in problems)


def test_leaves_a_depot_behind_the_ramp_alone(sg: Savegame) -> None:
    m = sg.map
    depot = m.index(8, 5)
    m.type[depot] = ROAD_TYPE_BYTE
    m.m5[depot] = ROAD_TILE_DEPOT | DIAGDIR_NE
    out = build_bridge(sg, 9, 5, 13, 5)
    assert out.roads_linked == 0
    assert m.m5[depot] == ROAD_TILE_DEPOT | DIAGDIR_NE


def test_refuses_to_turn_a_sloped_road_into_a_junction(sg: Savegame) -> None:
    m = sg.map
    bank = m.index(8, 5)
    m.type[bank] = ROAD_TYPE_BYTE
    m.m5[bank] = ROAD_MINUS_Y | ROAD_PLUS_Y
    m.height[bank] = PAD + 1                 # north corner up: a one-corner slope
    problems, plan = plan_bridge(m, 9, 5, 13, 5)
    assert plan is None
    assert any("curve or junction on slope 8" in p for p in problems)
    with pytest.raises(BridgeError, match="junction"):
        build_bridge(sg, 9, 5, 13, 5)
    assert m.m5[bank] == ROAD_MINUS_Y | ROAD_PLUS_Y
    assert build_bridge(sg, 9, 5, 13, 5, link_roads=False).roads_linked == 0


def test_refuses_a_ramp_sloping_the_wrong_way(sg: Savegame) -> None:
    # Sink the west bank's own corners below the channel, so its ramp rises
    # toward the span.
    for y in (5, 6):
        _sink(sg, 9, y, PAD - 2)
    problems, plan = plan_bridge(sg.map, 9, 5, 13, 5)
    assert plan is None
    assert any("rising toward the span" in p for p in problems)


# Tunnels

def _hill(sg: Savegame, lo: int, hi: int, top: int) -> None:
    """Raise corners lo..hi, so the mouths land on x=lo-1 and x=hi."""
    m = sg.map
    for y in range(SIZE - 1):
        for x in range(lo, hi + 1):
            rise = min(x - lo + 1, hi - x + 1, top)
            m.height[m.index(x, y)] = PAD + rise


def test_builds_a_tunnel_and_records_it(sg: Savegame) -> None:
    _hill(sg, 10, 21, 4)
    out = build_tunnel(sg, 9, 5, 21, 5)
    assert out.span == 13 and out.axis == AXIS_X and out.level == PAD
    assert out.index == 0

    m = sg.map
    n, s = m.index(9, 5), m.index(21, 5)
    assert m.tile_type(n) == MP_TUNNELBRIDGE and m.tile_type(s) == MP_TUNNELBRIDGE
    assert m.m5[n] == (TRANSPORT_ROAD << 2) | DIAGDIR_SW   # bit 7 clear
    assert m.m5[s] == (TRANSPORT_ROAD << 2) | DIAGDIR_NE
    assert m.m6[n] == m.m6[s] == 0                         # tunnels have no type
    assert m.m2[n] == m.m2[s] == 0                         # the TUNN index

    chunk = sg.get(TUNNEL_CHUNK)
    fields = chunk.table_header()
    recs = [decode_record(fields, b.data) for b in chunk.blocks() if not b.is_header]
    assert len(recs) == 1
    assert recs[0]["tile_n"] == n and recs[0]["tile_s"] == s
    assert recs[0]["height"] == PAD


def test_tunnel_span_is_not_marked(sg: Savegame) -> None:
    _hill(sg, 10, 21, 4)
    build_tunnel(sg, 9, 5, 21, 5)
    m = sg.map
    for x in range(10, 21):
        assert m.type[m.index(x, 5)] & BRIDGE_ABOVE == 0


def test_each_tunnel_takes_the_next_index(sg: Savegame) -> None:
    _hill(sg, 10, 21, 4)
    assert build_tunnel(sg, 9, 5, 21, 5).index == 0
    assert build_tunnel(sg, 9, 8, 21, 8).index == 1
    m = sg.map
    assert m.m2[m.index(9, 8)] == 1
    chunk = sg.get(TUNNEL_CHUNK)
    recs = [b for b in chunk.blocks() if not b.is_header]
    assert len(recs) == 2


def test_tunnel_refuses_a_mouth_under_a_bridge(sg: Savegame) -> None:
    _hill(sg, 10, 21, 4)
    m = sg.map
    m.type[m.index(9, 5)] |= AXIS_Y << 2
    problems, plan = plan_tunnel(m, 9, 5, 21, 5)
    assert plan is None
    assert any("mouth cannot sit under" in p for p in problems)


def test_tunnel_refuses_flat_ground(sg: Savegame) -> None:
    problems, plan = plan_tunnel(sg.map, 9, 5, 13, 5)
    assert plan is None
    assert any("rising into the hill" in p for p in problems)


def test_tunnel_refuses_ground_at_the_bore(sg: Savegame) -> None:
    _hill(sg, 10, 21, 4)
    m = sg.map
    for y in (5, 6):                      # notch the ridge down to bore level
        m.height[m.index(15, y)] = PAD
        m.height[m.index(16, y)] = PAD
    problems, plan = plan_tunnel(sg.map, 9, 5, 21, 5)
    assert plan is None
    assert any("not above the bore" in p for p in problems)


# Against the real scenario

REAL = Path(__file__).resolve().parents[1] / "bridge_testbed_done.scn"


@pytest.mark.skipif(not REAL.exists(), reason="no bridge_testbed_done.scn present")
def test_reproduces_every_bridge_the_game_wrote() -> None:
    sg = Savegame.load(REAL)
    m = sg.map
    sx = m.size_x
    names = ("type", "m1", "m2", "m3", "m4", "m5", "m6", "m7", "m8")
    kinds = m.type_nibbles()
    heads = set()
    t = kinds.find(bytes([MP_TUNNELBRIDGE]))
    while t >= 0:
        heads.add(t)
        t = kinds.find(bytes([MP_TUNNELBRIDGE]), t + 1)

    spans = []
    for h in sorted(t for t in heads if m.m5[t] & IS_BRIDGE):
        step = {DIAGDIR_NE: -1, DIAGDIR_SW: 1, DIAGDIR_SE: sx, DIAGDIR_NW: -sx}[m.m5[h] & 3]
        if step < 0:
            continue
        j = h + step
        while j not in heads:
            j += step
        spans.append((h, j, step, m.m6[h] >> 2))
    assert len(spans) == 47

    want = {}
    for h, j, step, _bt in spans:
        for tile in [h, j] + list(range(h + step, j, step)):
            want[tile] = tuple(m.arrays[n][tile] for n in names)

    for h, j, step, _bt in spans:
        m.make_clear(h)
        m.make_clear(j)
        for tile in range(h + step, j, step):
            m.type[tile] &= ~BRIDGE_ABOVE

    for h, j, _step, bt in spans:
        build_bridge(sg, h % sx, h // sx, j % sx, j // sx, bridge_type=bt)

    bad = [t for t, v in want.items() if tuple(m.arrays[n][t] for n in names) != v]
    assert not bad, "%d of %d tiles differ from what the game wrote" % (len(bad), len(want))


@pytest.mark.skipif(not REAL.exists(), reason="no bridge_testbed_done.scn present")
def test_reproduces_every_tunnel_the_game_wrote() -> None:
    sg = Savegame.load(REAL)
    m = sg.map
    sx = m.size_x
    names = ("type", "m1", "m2", "m3", "m4", "m5", "m6", "m7", "m8")
    kinds = m.type_nibbles()
    heads = set()
    t = kinds.find(bytes([MP_TUNNELBRIDGE]))
    while t >= 0:
        heads.add(t)
        t = kinds.find(bytes([MP_TUNNELBRIDGE]), t + 1)

    pairs = []
    for h in sorted(t for t in heads if not m.m5[t] & IS_BRIDGE):
        if m.m5[h] & 3 != DIAGDIR_SW:
            continue
        j = h + 1
        while j not in heads:
            j += 1
        pairs.append((h, j))
    assert len(pairs) == 4

    want = {t: tuple(m.arrays[n][t] for n in names) for h, j in pairs for t in (h, j)}
    want_chunk = sg.get(TUNNEL_CHUNK).body

    chunk = sg.get(TUNNEL_CHUNK)
    fields = chunk.table_header()
    emptied = build_table_chunk(TUNNEL_CHUNK, fields, [], sparse=chunk.is_sparse)
    for i, current in enumerate(sg.chunks):
        if current.id == TUNNEL_CHUNK:
            sg.chunks[i] = emptied
            break
    for h, j in pairs:
        m.make_clear(h)
        m.make_clear(j)

    # The pool index is allocation order, so rebuild in the order it recorded.
    for h, j in sorted(pairs, key=lambda p: want[p[0]][names.index("m2")]):
        build_tunnel(sg, h % sx, h // sx, j % sx, j // sx)

    bad = [t for t, v in want.items() if tuple(m.arrays[n][t] for n in names) != v]
    assert not bad, "%d of %d mouth tiles differ" % (len(bad), len(want))
    assert sg.get(TUNNEL_CHUNK).body == want_chunk