from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_houses import SIZE, make_scenario, masks_with, projection

from openttdgen.map.raster import Grid
from openttdgen.openttd.savegame import Savegame
from openttdgen.openttd.tiles import (
    MP_WATER,
    SLOPE_E,
    SLOPE_N,
    SLOPE_S,
    SLOPE_W,
    tile_slope,
)
from openttdgen.scenario.water import (
    RIVER_M1,
    WATER_TYPE_BYTE,
    WaterBodies,
    place_water,
)

def masks_with_water(proj, water: Grid):
    masks = masks_with(proj, Grid(proj.size_x, proj.size_y))
    masks.water = water
    return masks


# Slope computation


def test_tile_slope_corner_order() -> None:
    """Own height is north, +1 west, +size_x east, +size_x+1 south."""
    size = 10
    for raised, bit in ((0, SLOPE_N), (1, SLOPE_W), (size, SLOPE_E),
                        (size + 1, SLOPE_S)):
        heights = [3] * 100
        heights[11 + raised] = 4
        assert tile_slope(heights, 11, size) == bit


# Placement

def test_water_tile_matches_the_observed_encoding(tmp_path: Path) -> None:
    proj = projection()
    water = Grid(SIZE, SIZE)
    water.set(20, 20)
    sg = Savegame.load(make_scenario(tmp_path))
    result = place_water(sg, masks_with_water(proj, water), proj)

    assert result.placed == 1
    m = sg.map
    tile = 20 * SIZE + 20
    assert m.tile_type(tile) == MP_WATER
    assert m.type[tile] == WATER_TYPE_BYTE == 0x60
    assert m.m1[tile] == RIVER_M1
    assert m.m2[tile] == 0
    assert m.m3[tile] == 0, "this build keeps the random bits in m4, not m3"
    assert m.m5[tile] == 0 and m.m6[tile] == 0
    assert m.m7[tile] == 0 and m.m8[tile] == 0


def test_inclined_slopes_are_allowed(tmp_path: Path) -> None:
    proj = projection()
    water = Grid(SIZE, SIZE)
    water.set(20, 20)
    sg = Savegame.load(make_scenario(tmp_path))
    tile = 20 * SIZE + 20
    sg.map.height[tile] = 1           # north corner
    sg.map.height[tile + 1] = 1       # west corner -> an incline
    result = place_water(sg, masks_with_water(proj, water), proj)
    assert result.placed == 1 and result.skipped_slope == 0


def test_other_slopes_are_refused(tmp_path: Path) -> None:
    proj = projection()
    water = Grid(SIZE, SIZE)
    water.set(20, 20)
    sg = Savegame.load(make_scenario(tmp_path))
    sg.map.height[20 * SIZE + 20] = 1   # one corner only
    result = place_water(sg, masks_with_water(proj, water), proj)
    assert result.placed == 0 and result.skipped_slope == 1
    assert sg.map.tile_type(20 * SIZE + 20) != MP_WATER


def test_void_ring_is_skipped(tmp_path: Path) -> None:
    proj = projection()
    water = Grid(SIZE, SIZE)
    water.fill_rect(0, 0, SIZE, SIZE)
    sg = Savegame.load(make_scenario(tmp_path))
    result = place_water(sg, masks_with_water(proj, water), proj)
    assert result.skipped_void > 0
    for x in range(SIZE):
        assert sg.map.tile_type((SIZE - 1) * SIZE + x) != MP_WATER


# Leveling the ground under water

N = 64


def sloping_ground(size: int = N, drop_every: int = 6, top: int = 20) -> list[int]:
    """Corner heights falling diagonally, one level every few tiles."""
    return [top - (x + y) // drop_every for y in range(size) for x in range(size)]


def corners_under(grid: Grid) -> set[int]:
    size = grid.width
    tiles = [i for i, v in enumerate(grid.data) if v]
    return {t + d for t in tiles for d in (0, 1, size, size + 1)}


def test_river_keeps_running_downhill() -> None:
    """No incline runs diagonally, so a diagonal river steps down in straight cuts."""
    levels = sloping_ground()
    river = Grid(N, N)
    for i in range(2, N - 2):
        for d in (-1, 0, 1):
            river.set(i + d, i)
    before = list(levels)

    bodies = WaterBodies(river, None, N, N)
    info = bodies.settle(levels)

    assert info["left"] == 0 and bodies.awkward(levels) == []
    assert all(a <= b for a, b in zip(levels, before, strict=True)), "only lowers"
    assert bodies.cuts > 0
    head, mouth = levels[3 * N + 3], levels[(N - 3) * N + (N - 3)]
    assert head - mouth >= 5, "the river must still descend, not be one flat trench"


def test_lake_is_flat_at_its_lowest_shore() -> None:
    levels = sloping_ground()
    lake = Grid(N, N)
    lake.fill_rect(10, 10, 40, 30)
    corners = corners_under(lake)
    lowest = min(levels[c] for c in corners)

    bodies = WaterBodies(lake, lake, N, N)
    assert bodies.cuts == 0 and len(bodies.members) == 1, "still water is one reach"
    bodies.settle(levels)

    assert {levels[c] for c in corners} == {lowest}
    assert bodies.awkward(levels) == []


def test_river_into_lake_meets_it_within_a_step() -> None:
    levels = sloping_ground()
    water = Grid(N, N)
    still = Grid(N, N)
    still.fill_rect(30, 20, 50, 40)
    water.fill_rect(30, 20, 50, 40)
    water.fill_rect(2, 28, 30, 31)          # a channel flowing in from the west
    lake_corners = corners_under(still)

    bodies = WaterBodies(water, still, N, N)
    bodies.settle(levels)

    assert bodies.awkward(levels) == []
    lake_level, = {levels[c] for c in lake_corners}
    mouth = levels[29 * N + 30]
    assert abs(mouth - lake_level) <= 1
    assert levels[29 * N + 3] > lake_level, "the channel descends into the lake"


def test_any_water_on_any_ground_settles_and_stays_settled() -> None:
    import random
    from openttdgen.scenario.terrain import enforce_slope_limit

    rng = random.Random(7)
    size = 48
    levels = [rng.randint(3, 9) for _ in range(size * size)]
    enforce_slope_limit(levels, size)
    water = Grid(size, size)
    still = Grid(size, size)
    for _ in range(12):
        x, y = rng.randint(1, size - 9), rng.randint(1, size - 9)
        water.fill_rect(x, y, x + rng.randint(1, 8), y + rng.randint(1, 8))
    still.fill_rect(20, 20, 30, 28)
    water.fill_rect(20, 20, 30, 28)
    before = list(levels)

    bodies = WaterBodies(water, still, size, size)
    bodies.settle(levels)

    assert bodies.awkward(levels) == []
    assert all(a <= b for a, b in zip(levels, before, strict=True))
    assert bodies.settle(levels)["leveled"] == 0, "a second pass is a no-op"
