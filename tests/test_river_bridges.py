from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pbf
from test_houses import make_scenario
from test_masks import Z, make_archive, tile_bounds

from openttdgen.map import mvt
from openttdgen.map.raster import Grid

from openttdgen.openttd.savegame import Savegame
from openttdgen.openttd.tiles import MP_CLEAR, MP_ROAD, MP_TUNNELBRIDGE
from openttdgen.scenario.bridges import (
    BRIDGE_ABOVE,
    DIAGDIR_NE,
    DIAGDIR_NW,
    DIAGDIR_SE,
    DIAGDIR_SW,
    build_bridge,
)
from openttdgen.scenario.river_bridges import (
    RiverBridgeError,
    build_river_bridge,
    find_missing_bridges,
    plan_river_bridge,
)
from openttdgen.scenario.roads import (
    OWNER_TOWN,
    ROAD_M3,
    ROAD_M8,
    ROAD_MINUS_X,
    ROAD_MINUS_Y,
    ROAD_PLUS_X,
    ROAD_PLUS_Y,
    ROAD_TYPE_BYTE,
)
from openttdgen.scenario.water import RIVER_M1, WATER_TYPE_BYTE
from openttdgen.scnservice import ScnError, ScnService

SIZE = 64
RIVER = range(30, 34)
STEPS = {ROAD_MINUS_Y: (0, -1), ROAD_PLUS_X: (1, 0), ROAD_PLUS_Y: (0, 1), ROAD_MINUS_X: (-1, 0)}
MIRROR = {ROAD_MINUS_Y: ROAD_PLUS_Y, ROAD_PLUS_Y: ROAD_MINUS_Y,
          ROAD_PLUS_X: ROAD_MINUS_X, ROAD_MINUS_X: ROAD_PLUS_X}
RAMP_STEP = {DIAGDIR_NE: (-1, 0), DIAGDIR_SE: (0, 1), DIAGDIR_SW: (1, 0), DIAGDIR_NW: (0, -1)}


def river_map(tmp_path: Path) -> Savegame:
    sg = Savegame.load(make_scenario(tmp_path, size=SIZE))
    m = sg.map
    for y in range(1, SIZE - 1):
        for x in RIVER:
            t = m.index(x, y)
            m.type[t] = WATER_TYPE_BYTE
            m.m1[t] = RIVER_M1
    return sg


def lay(sg: Savegame, cells) -> None:
    m = sg.map
    cells = set(cells)
    for x, y in cells:
        bits = 0
        for bit, (dx, dy) in STEPS.items():
            if (x + dx, y + dy) in cells:
                bits |= bit
        t = m.index(x, y)
        m.type[t] = ROAD_TYPE_BYTE
        m.m1[t] = OWNER_TOWN
        m.m3[t] = ROAD_M3
        m.m5[t] = bits
        m.m8[t] = ROAD_M8


def row(y, x0, x1):
    return [(x, y) for x in range(x0, x1 + 1)]


def reachable(sg: Savegame, start) -> set:
    # Road tiles joined to start, following road pieces and going over bridges.
    m = sg.map
    seen, stack = {start}, [start]
    while stack:
        x, y = stack.pop()
        t = m.index(x, y)
        if m.tile_type(t) == MP_TUNNELBRIDGE:
            dx, dy = RAMP_STEP[m.m5[t] & 3]
            other = (x + dx, y + dy)
            while m.tile_type(m.index(*other)) != MP_TUNNELBRIDGE:
                other = (other[0] + dx, other[1] + dy)
            links = [other, (x - dx, y - dy)]
        else:
            links = [(x + dx, y + dy) for bit, (dx, dy) in STEPS.items() if m.m5[t] & bit]
        for nxt in links:
            kind = m.tile_type(m.index(*nxt))
            if nxt not in seen and kind in (MP_ROAD, MP_TUNNELBRIDGE):
                seen.add(nxt)
                stack.append(nxt)
    return seen


def assert_roads_consistent(sg: Savegame) -> None:
    m = sg.map
    for y in range(1, SIZE - 1):
        for x in range(1, SIZE - 1):
            t = m.index(x, y)
            if m.tile_type(t) != MP_ROAD:
                continue
            assert m.m5[t] & 15, "road at (%d,%d) has no pieces" % (x, y)
            for bit, (dx, dy) in STEPS.items():
                if not m.m5[t] & bit:
                    continue
                other = m.index(x + dx, y + dy)
                kind = m.tile_type(other)
                assert kind in (MP_ROAD, MP_TUNNELBRIDGE), \
                    "road at (%d,%d) points at open ground" % (x, y)
                if kind == MP_ROAD:
                    assert m.m5[other] & MIRROR[bit], \
                        "(%d,%d) and its neighbor disagree" % (x, y)


# Planning


def test_ends_in_line_take_the_bridge_straight_across(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 29) + row(20, 34, 50))
    problems, plan = plan_river_bridge(sg.map, 29, 20, 34, 20)
    assert not problems
    n = SIZE
    assert sorted(plan.ramps) == [20 * n + 29, 20 * n + 34], "ramps on the two dead ends"
    assert plan.roads == {} and plan.stubs == []


def test_offset_ends_are_joined_by_new_road(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 29) + row(24, 34, 50))
    result = build_river_bridge(sg, 29, 20, 34, 24)

    plan = result.plan
    assert plan.roads, "the offset needs road on one bank"
    assert len(plan.roads) <= 4
    assert (10, 20) in reachable(sg, (50, 24)) or (50, 24) in reachable(sg, (10, 20))
    assert_roads_consistent(sg)


def test_the_dead_end_left_behind_is_cleared(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 29) + row(24, 34, 50))
    result = build_river_bridge(sg, 29, 20, 34, 24)
    m = sg.map
    for tile in result.plan.stubs:
        assert m.tile_type(tile) == MP_CLEAR
    unused = [end for end in result.plan.ends if end not in result.plan.ramps]
    for end in unused:
        assert m.tile_type(end) == MP_CLEAR or m.m5[end] & 15 not in STEPS, \
            "an end the bridge does not use is not left as a dead end"


def test_bridge_tiles_carry_the_marker(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 29) + row(20, 34, 50))
    result = build_river_bridge(sg, 29, 20, 34, 20)
    m = sg.map
    assert result.bridge.span == 6
    for x in RIVER:
        assert m.type[m.index(x, 20)] & BRIDGE_ABOVE
    assert m.tile_type(m.index(29, 20)) == MP_TUNNELBRIDGE
    assert (50, 20) in reachable(sg, (10, 20))


def test_ends_with_no_water_between_are_refused(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 20) + row(22, 10, 20))
    problems, plan = plan_river_bridge(sg.map, 20, 20, 20, 22)
    assert plan is None and problems
    with pytest.raises(RiverBridgeError):
        build_river_bridge(sg, 20, 20, 20, 22)


def test_ends_already_joined_are_refused(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 29))
    problems, plan = plan_river_bridge(sg.map, 20, 20, 29, 20)
    assert plan is None and "already joined" in problems[0]


# Finding


def test_find_pairs_ends_across_the_river(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 29) + row(23, 34, 50) + row(45, 36, 50))
    found = find_missing_bridges(sg.map, 0, 0, SIZE, SIZE)
    assert len(found) == 1, "the lone dead end at y 45 has no partner"
    n = SIZE
    assert set(found[0].ends) == {20 * n + 29, 23 * n + 34}


def test_a_road_into_a_ramp_is_not_a_cut_end(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 29) + row(20, 34, 50))
    build_river_bridge(sg, 29, 20, 34, 20)
    assert find_missing_bridges(sg.map, 0, 0, SIZE, SIZE) == []


def test_ends_joined_over_a_bridge_are_not_paired_again(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    spurs = [(28, 21), (28, 22), (29, 22), (35, 21), (35, 22), (34, 22)]
    lay(sg, row(20, 10, 29) + row(20, 34, 50) + spurs)
    result = build_river_bridge(sg, 29, 20, 34, 20)
    n = SIZE
    assert sorted(result.plan.ramps) == [20 * n + 29, 20 * n + 34]
    assert find_missing_bridges(sg.map, 0, 0, SIZE, SIZE) == []
    problems, plan = plan_river_bridge(sg.map, 29, 22, 34, 22)
    assert plan is None and "already joined" in problems[0]


def test_ends_joined_the_long_way_over_a_nearby_bridge_are_not_paired(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    west = row(20, 22, 29) + row(24, 22, 29) + [(22, 21), (22, 22), (22, 23)]
    east = row(20, 34, 41) + row(24, 34, 41) + [(41, 21), (41, 22), (41, 23)]
    lay(sg, west + east)
    result = build_river_bridge(sg, 29, 20, 34, 20)
    n = SIZE
    assert sorted(result.plan.ramps) == [20 * n + 29, 20 * n + 34]
    assert find_missing_bridges(sg.map, 0, 0, SIZE, SIZE) == []
    problems, plan = plan_river_bridge(sg.map, 29, 24, 34, 24)
    assert plan is None and "already joined" in problems[0]


def test_a_dead_end_under_a_bridge_is_not_a_cut_end(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    side_street = [(29, y) for y in range(20, 25)] + row(25, 10, 29)
    lay(sg, row(20, 10, 28) + row(20, 34, 50) + side_street + row(15, 34, 50))
    m = sg.map
    m.m5[m.index(29, 20)] = ROAD_PLUS_Y
    m.m5[m.index(28, 20)] &= ~ROAD_PLUS_X
    build_bridge(sg, 28, 20, 34, 20, link_roads=False)
    assert m.type[m.index(29, 20)] & BRIDGE_ABOVE
    assert find_missing_bridges(m, 0, 0, SIZE, SIZE) == []


# Through the service


def test_service_finds_builds_and_logs_bridges(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 29) + row(24, 34, 50))
    sg.save(tmp_path / "river.scn")
    service = ScnService(roots=[tmp_path])
    handle = service.open_scn("river.scn")["handle"]

    found = service.find_missing_bridges(handle)
    assert found["found"] == 1 and found["bridges"][0]["new_road_tiles"] > 0
    checked = service.check_river_bridge(handle, 29, 20, 34, 24)
    assert checked["buildable"] and checked["new_roads"]

    built = service.build_missing_bridges(handle)
    assert built["built"] == 1 and not built["failed"]
    assert service.find_missing_bridges(handle)["found"] == 0
    assert [c["op"] for c in service.changes(handle)["changes"]] == ["build_river_bridge"]
    with pytest.raises(RiverBridgeError):
        service.build_river_bridge(handle, 29, 20, 34, 24)


# Matching the real map


def ends_of(plans) -> list[set]:
    return [{(t % SIZE, t // SIZE) for t in plan.ends} for plan in plans]


def test_find_keeps_only_bridges_near_a_real_one(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 29) + row(20, 34, 50) + row(45, 10, 29) + row(45, 34, 50))
    assert len(find_missing_bridges(sg.map, 0, 0, SIZE, SIZE)) == 2
    real = Grid(SIZE, SIZE)
    for x in RIVER:
        real.set(x, 46)
    assert find_missing_bridges(sg.map, 0, 0, SIZE, SIZE, real=real) == [], "one row off"
    found = find_missing_bridges(sg.map, 0, 0, SIZE, SIZE, real=real, tolerance=1)
    assert ends_of(found) == [{(29, 45), (34, 45)}]
    for x in (30, 31):
        real.set(x, 20)
    assert find_missing_bridges(sg.map, 0, 0, SIZE, SIZE, real=real) == [], \
        "a real bridge on two of the four gap tiles is not enough"
    found = find_missing_bridges(sg.map, 0, 0, SIZE, SIZE, real=real, cover=0.5)
    assert ends_of(found) == [{(29, 20), (34, 20)}]
    for x in (32, 33):
        real.set(x, 20)
    found = find_missing_bridges(sg.map, 0, 0, SIZE, SIZE, real=real)
    assert ends_of(found) == [{(29, 20), (34, 20)}]
    assert find_missing_bridges(sg.map, 0, 0, SIZE, SIZE, real=Grid(SIZE, SIZE)) == []


def test_spacing_keeps_bridges_apart(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 29) + row(20, 34, 50) + row(23, 10, 29) + row(23, 34, 50)
        + row(45, 10, 29) + row(45, 34, 50))
    assert len(find_missing_bridges(sg.map, 0, 0, SIZE, SIZE)) == 3
    spaced = find_missing_bridges(sg.map, 0, 0, SIZE, SIZE, spacing=6)
    assert len(spaced) == 2, "rows 20 and 23 are 3 tiles apart, so only one of them"
    assert {(29, 45), (34, 45)} in ends_of(spaced)

    build_river_bridge(sg, 29, 20, 34, 20)
    after = find_missing_bridges(sg.map, 0, 0, SIZE, SIZE, spacing=6)
    assert ends_of(after) == [{(29, 45), (34, 45)}], "a built bridge keeps its distance too"
    assert len(find_missing_bridges(sg.map, 0, 0, SIZE, SIZE)) == 2


def tile_line(grid_y: int, x0: int, x1: int) -> list[int]:
    # Along grid x at one grid y. Grid x is south and y is east, 64 units a tile.
    px, py = grid_y * 64 + 32, x0 * 64
    return [pbf.command(pbf.MOVE_TO, 1), pbf.zigzag(px), pbf.zigzag(py),
            pbf.command(pbf.LINE_TO, 1), pbf.zigzag(0), pbf.zigzag((x1 - x0) * 64)]


def test_service_matches_bridges_to_the_real_map(tmp_path: Path) -> None:
    sg = river_map(tmp_path)
    lay(sg, row(20, 10, 29) + row(20, 34, 50) + row(45, 10, 29) + row(45, 34, 50))
    sg.save(tmp_path / "river.scn")
    road = {"kind": "major_road", "kind_detail": "primary"}
    make_archive(tmp_path, {"roads": [
        (mvt.LINESTRING, tile_line(20, 29, 34), {**road, "is_bridge": True}),
        (mvt.LINESTRING, tile_line(45, 10, 50), road),
        (mvt.LINESTRING, tile_line(45, 29, 34), {"kind": "rail", "is_bridge": True}),
        (mvt.LINESTRING, tile_line(45, 29, 34),
         {"kind": "minor_road", "kind_detail": "residential", "is_bridge": True}),
    ]})
    (tmp_path / "area.yaml").write_text(
        "out: river.scn\nroads: major\nbbox: %s\n" % ",".join("%r" % v for v in tile_bounds()))
    service = ScnService(roots=[tmp_path])
    handle = service.open_scn("river.scn")["handle"]

    assert service.find_missing_bridges(handle)["matched_to_real_bridges"] is False
    loaded = service.load_real_bridges(handle, scenario="area.yaml",
                                       pmtiles="synthetic.pmtiles", zoom=Z)
    assert loaded["roads"] == "major", "read from the scenario file"
    assert 0 < loaded["real_bridge_tiles"] <= 8, \
        "only the major road bridge, not the road, the rail or the side street"

    assert service.find_missing_bridges(handle, real_only=False)["found"] == 2
    found = service.find_missing_bridges(handle)
    assert found["matched_to_real_bridges"] and found["found"] == 1
    assert sorted(found["bridges"][0]["ends"]) == [[29, 20], [34, 20]]
    built = service.build_missing_bridges(handle)
    assert built["built"] == 1 and built["bridges"][0]["bridge"] == [[29, 20], [34, 20]]
    with pytest.raises(ScnError):
        service.load_real_bridges(handle, pmtiles="synthetic.pmtiles")
