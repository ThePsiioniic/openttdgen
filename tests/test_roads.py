from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_houses import (
    SIZE,
    a_town,
    make_scenario,
    masks_with,
    projection,
)

from openttdgen.map.raster import Grid, draw_polyline
from openttdgen.openttd.savegame import Savegame
from openttdgen.openttd.tiles import MP_HOUSE, MP_ROAD
from openttdgen.scenario.roads import (
    OWNER_TOWN,
    ROAD_M3,
    ROAD_M8,
    ROAD_MINUS_X,
    ROAD_MINUS_Y,
    ROAD_PLUS_X,
    ROAD_PLUS_Y,
    ROAD_TYPE_BYTE,
    place_roads,
)

MIRROR = ((ROAD_MINUS_Y, ROAD_PLUS_Y), (ROAD_PLUS_X, ROAD_MINUS_X),
          (ROAD_PLUS_Y, ROAD_MINUS_Y), (ROAD_MINUS_X, ROAD_PLUS_X))


def masks_with_roads(proj, roads: Grid, buildings: Grid | None = None):
    masks = masks_with(proj, buildings or Grid(proj.size_x, proj.size_y))
    masks.roads = roads
    return masks


def road_line(proj, points) -> Grid:
    grid = Grid(proj.size_x, proj.size_y)
    draw_polyline(grid, points)
    return grid


# 4-connected drawing

def test_diagonal_lines_are_four_connected() -> None:
    """OpenTTD road pieces join along edges, so a staircase would be stubs."""
    g = Grid(24, 24)
    draw_polyline(g, [(2.0, 2.0), (20.0, 20.0)])
    cells = {(i % 24, i // 24) for i, v in enumerate(g.data) if v}
    assert all(any((x + dx, y + dy) in cells
                   for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)))
               for x, y in cells)


# Placement

def test_road_tile_matches_the_observed_encoding(tmp_path: Path) -> None:
    proj = projection()
    roads = road_line(proj, [(10.0, 20.0), (30.0, 20.0)])
    sg = Savegame.load(make_scenario(tmp_path))
    place_roads(sg, [a_town("A", 20, 20, proj)],
                masks_with_roads(proj, roads), proj, factor=2)

    m = sg.map
    tile = 20 * SIZE + 20
    assert m.tile_type(tile) == MP_ROAD
    assert m.type[tile] == ROAD_TYPE_BYTE == 0x20
    assert m.m1[tile] == OWNER_TOWN == 15
    assert m.m2[tile] == 0
    assert m.m3[tile] == ROAD_M3
    assert m.m4[tile] == 0 and m.m7[tile] == 0
    assert m.m8[tile] == ROAD_M8
    assert m.m5[tile] == ROAD_PLUS_X | ROAD_MINUS_X, "a straight road along x"


def test_bits_agree_with_the_neighbors(tmp_path: Path) -> None:
    proj = projection()
    roads = road_line(proj, [(5.0, 20.0), (40.0, 20.0)])
    draw_polyline(roads, [(20.0, 5.0), (20.0, 40.0)])
    sg = Savegame.load(make_scenario(tmp_path))
    place_roads(sg, [a_town("A", 20, 20, proj)],
                masks_with_roads(proj, roads), proj, factor=2)

    m = sg.map
    laid = {i for i in range(m.num_tiles) if m.tile_type(i) == MP_ROAD}
    for tile in laid:
        for bit, back in MIRROR:
            step = {ROAD_MINUS_Y: -SIZE, ROAD_PLUS_X: 1,
                    ROAD_PLUS_Y: SIZE, ROAD_MINUS_X: -1}[bit]
            if m.m5[tile] & bit:
                assert tile + step in laid, "bit points at open ground"
                assert m.m5[tile + step] & back, "neighbor lacks the mirror bit"
    assert m.m5[20 * SIZE + 20] == 0b1111, "the crossroads has all four"


def test_houses_are_not_overwritten(tmp_path: Path) -> None:
    proj = projection()
    roads = road_line(proj, [(5.0, 20.0), (40.0, 20.0)])
    sg = Savegame.load(make_scenario(tmp_path))
    tile = 20 * SIZE + 20
    sg.map.set_tile_type(tile, MP_HOUSE)
    result = place_roads(sg, [a_town("A", 20, 20, proj)],
                         masks_with_roads(proj, roads), proj, factor=2)
    assert result.skipped_house == 1
    assert sg.map.tile_type(tile) == MP_HOUSE


def test_clean_roads_removes_short_runs(tmp_path: Path) -> None:
    proj = projection()
    roads = Grid(SIZE, SIZE)
    for x in range(5, 25):                 # a 20-tile street, worth keeping
        roads.set(x, 20)
    for x in range(30, 34):                # a 4-tile stub, worth removing
        roads.set(x, 30)

    def lay(name, **kw):
        sg = Savegame.load(make_scenario(tmp_path, name))
        result = place_roads(sg, [a_town("A", 20, 20, proj)],
                             masks_with_roads(proj, roads), proj, factor=64, **kw)
        return sg, result

    sg, both = lay("both.scn")
    assert both.placed == 24, "by default only lone tiles go"
    assert both.cleaned == 0

    sg, cleaned = lay("clean.scn", min_cluster=8)
    assert cleaned.placed == 20 and cleaned.cleaned == 4
    assert cleaned.cluster_min == 8
    assert sg.map.tile_type(20 * SIZE + 10) == MP_ROAD, "the street survives"
    assert sg.map.tile_type(30 * SIZE + 31) != MP_ROAD, "the stub is gone"


def test_clean_roads_measures_the_run_it_actually_lays(tmp_path: Path) -> None:
    """Water cuts the network, so clusters are measured after the skips."""
    proj = projection()
    roads = Grid(SIZE, SIZE)
    for x in range(5, 40):                 # one long street in the mask ...
        roads.set(x, 20)
    water = Grid(SIZE, SIZE)
    for x in range(10, 36):                # ... all but its two ends drowned
        water.set(x, 20)

    masks = masks_with_roads(proj, roads)
    masks.water = water
    sg = Savegame.load(make_scenario(tmp_path))
    result = place_roads(sg, [a_town("A", 20, 20, proj)], masks, proj,
                         factor=64, min_cluster=8)
    assert result.skipped_water == 26
    assert result.placed == 0, "both surviving ends are too short to keep"
    assert result.cleaned == 9


# Shapes the terrain will not accept


def test_repair_keeps_the_links_that_were_not_the_problem() -> None:
    from openttdgen.scenario.roads import (ROAD_X_BITS, ROAD_Y_BITS, road_shape_misdraws,
                                  safe_road_bits)
    steep = [16 + (15 & ~low) for low in (1, 2, 4, 8)]
    for slope in list(range(15)) + steep:
        for bits in range(1, 16):
            fixed = safe_road_bits(slope, bits)
            assert fixed, "a road tile must keep at least one piece"
            assert not road_shape_misdraws(slope, fixed), (slope, bits, fixed)
            if not road_shape_misdraws(slope, bits):
                assert fixed == bits, "a tile drawn as its bits is left alone"
            elif fixed & bits != fixed:
                assert fixed in (ROAD_X_BITS, ROAD_Y_BITS) and fixed & bits, \
                    "a bit is only added to complete the straight being drawn"


# Shapes the game draws as something else


def test_a_junction_with_a_downhill_piece_on_one_corner_is_misdrawn() -> None:
    """An inclined foundation draws it as a straight, so one axis disappears."""
    from openttdgen.scenario.roads import (ROAD_MINUS_X, ROAD_MINUS_Y, ROAD_PLUS_X, ROAD_PLUS_Y,
                                  SLOPE_S, SLOPE_W, road_shape_misdraws)
    assert road_shape_misdraws(SLOPE_S | SLOPE_W, ROAD_MINUS_Y | ROAD_MINUS_X), \
        "a curve across an incline: this one crashes the game"
    t_across = ROAD_MINUS_Y | ROAD_PLUS_X | ROAD_MINUS_X
    assert road_shape_misdraws(SLOPE_S, t_across)
    assert not road_shape_misdraws(SLOPE_W, ROAD_MINUS_Y | ROAD_PLUS_X), \
        "both pieces uphill: leveled foundation, drawn as a curve"
    assert not road_shape_misdraws(SLOPE_W, ROAD_MINUS_X | ROAD_PLUS_X), \
        "a straight on a one-corner slope is the ordinary half foundation"
    assert not road_shape_misdraws(SLOPE_W | SLOPE_S, ROAD_MINUS_Y | ROAD_PLUS_Y), \
        "a straight across an incline is leveled"
    assert road_shape_misdraws(29, ROAD_MINUS_X | ROAD_PLUS_Y | ROAD_MINUS_Y), \
        "steep slopes behave as their highest corner"


def _hill(size: int, raised: set[int]) -> list[int]:
    levels = [5] * (size * size)
    for c in raised:
        levels[c] = 6
    return levels


def test_move_corners_fixes_a_junction_with_one_vertex() -> None:
    from openttdgen.scenario.roads import (ROAD_MINUS_X, ROAD_MINUS_Y, ROAD_PLUS_X,
                                  move_corners, road_shape_misdraws)
    from openttdgen.openttd.tiles import tile_slope
    size = 8
    tile = 3 * size + 3
    south = tile + size + 1
    levels = _hill(size, {south})
    bits = ROAD_MINUS_Y | ROAD_PLUS_X | ROAD_MINUS_X
    assert road_shape_misdraws(tile_slope(levels, tile, size), bits)

    before = list(levels)
    moved = move_corners(levels, tile, bits, size, {tile: bits})
    assert moved is not None and len(moved) == 1
    assert not road_shape_misdraws(tile_slope(levels, tile, size), bits)
    assert sum(1 for a, b in zip(levels, before, strict=True) if a != b) == 1
    from openttdgen.scenario.terrain import count_slope_breaks
    assert count_slope_breaks(levels, size, size) == 0


def test_move_corners_spares_water_and_other_roads() -> None:
    from openttdgen.scenario.roads import (ROAD_MINUS_X, ROAD_MINUS_Y, ROAD_PLUS_X,
                                  ROAD_PLUS_Y, blocked_corners, move_corners,
                                  road_shape_misdraws)
    from openttdgen.openttd.tiles import tile_slope
    size = 8
    tile = 3 * size + 3
    south = tile + size + 1
    bits = ROAD_MINUS_Y | ROAD_PLUS_X | ROAD_MINUS_X

    levels = _hill(size, {south})
    every_corner = blocked_corners([], size, size)
    for c in (tile, tile + 1, tile + size, south):
        every_corner[c] = 1
    assert move_corners(levels, tile, bits, size, {tile: bits},
                        blocked=every_corner) is None

    levels = _hill(size, {south})
    blocked = blocked_corners([south], size, size)
    moved = move_corners(levels, tile, bits, size, {tile: bits}, blocked=blocked)
    assert moved is not None and south not in moved
    assert not road_shape_misdraws(tile_slope(levels, tile, size), bits)

    levels = _hill(size, {south})
    neighbor = tile - size - 1              # shares only our north corner
    neighbor_bits = ROAD_MINUS_Y | ROAD_PLUS_X | ROAD_PLUS_Y
    shapes = {tile: bits, neighbor: neighbor_bits}
    assert not road_shape_misdraws(tile_slope(levels, neighbor, size), neighbor_bits)
    moved = move_corners(levels, tile, bits, size, shapes, blocked=blocked)
    assert moved is not None
    assert tile not in moved, "raising our north corner would tip the neighbor"
    assert not road_shape_misdraws(tile_slope(levels, tile, size), bits)
    assert not road_shape_misdraws(tile_slope(levels, neighbor, size), neighbor_bits)


def test_level_awkward_roads_prefers_moving_a_corner(tmp_path: Path) -> None:
    from openttdgen.scenario.roads import awkward_road_tiles, curved_road_tiles, level_awkward_roads
    proj = projection()
    roads = road_line(proj, [(5.0, 20.0), (40.0, 20.0)])
    draw_polyline(roads, [(20.0, 5.0), (20.0, 40.0)])
    sg = Savegame.load(make_scenario(tmp_path))
    place_roads(sg, [a_town("A", 20, 20, proj)],
                masks_with_roads(proj, roads), proj, factor=2)

    levels = [5] * (SIZE * SIZE)
    for y in range(15, 26):
        levels[y * SIZE + 21] = 6      # the crossroads' east side one step up
    candidates = curved_road_tiles(sg, SIZE, SIZE)
    assert awkward_road_tiles(levels, candidates, SIZE)
    info = level_awkward_roads(sg, levels, SIZE, SIZE)
    assert info["left"] == 0
    assert info["moved"] >= 1
    assert not awkward_road_tiles(levels, candidates, SIZE)


def test_make_roads_safe_leaves_no_one_sided_link(tmp_path: Path) -> None:
    from openttdgen.scenario.roads import make_roads_safe, road_shape_misdraws
    from openttdgen.openttd.tiles import tile_slope
    proj = projection()
    roads = road_line(proj, [(5.0, 20.0), (40.0, 20.0)])
    draw_polyline(roads, [(20.0, 5.0), (20.0, 40.0)])
    sg = Savegame.load(make_scenario(tmp_path))
    place_roads(sg, [a_town("A", 20, 20, proj)],
                masks_with_roads(proj, roads), proj, factor=2)

    levels = [5] * (SIZE * SIZE)
    for y in range(15, 26):
        levels[y * SIZE + 21] = 6
    info = make_roads_safe(sg, levels, SIZE, SIZE)
    assert info["reshaped"] >= 1

    m = sg.map
    laid = {i for i in range(m.num_tiles) if m.tile_type(i) == MP_ROAD}
    for tile in laid:
        assert m.m5[tile], "no road tile is left without pieces"
        assert not road_shape_misdraws(tile_slope(levels, tile, SIZE), m.m5[tile])
        for bit, back in MIRROR:
            step = {ROAD_MINUS_Y: -SIZE, ROAD_PLUS_X: 1,
                    ROAD_PLUS_Y: SIZE, ROAD_MINUS_X: -1}[bit]
            if m.m5[tile] & bit and tile + step in laid:
                assert m.m5[tile + step] & back, "neighbor lacks the mirror bit"
