from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen.map.masks import MaskSet
from openttdgen.map.project import Projection
from openttdgen.map.raster import Grid
from openttdgen.openttd.binary import write_gamma, write_string
from openttdgen.openttd.chunks import CH_RIFF, CH_TABLE, Chunk, serialize_chunks
from openttdgen.openttd.container import Container, write_container
from openttdgen.openttd.savegame import Savegame
from openttdgen.openttd.tiles import MP_CLEAR, MP_HOUSE, MP_ROAD, MP_VOID
from openttdgen.scenario.houses import (
    HOUSE_COMPLETE,
    HOUSE_IDS_BY_ZONE,
    HOUSE_TYPE_BYTE,
    SINGLE_TILE_HOUSE_IDS,
    clear_town_tiles,
    place_houses,
)
from openttdgen.scenario.towns import Town

SIZE = 64
BOUNDS = (9.0, 48.5, 9.05, 48.55)


def make_scenario(tmp_path: Path, name="t.scn", size=SIZE) -> Path:
    """A minimal flat scenario, clear land with a void ring."""
    tiles = size * size
    types = bytearray(tiles)
    for y in range(size):
        for x in range(size):
            if x == size - 1 or y == size - 1:
                types[y * size + x] = MP_VOID << 4
    def block(p: bytes) -> bytes:
        return write_gamma(len(p) + 1) + p

    header = b"\x06" + write_string("dim_x") + b"\x06" + write_string("dim_y") + b"\x00"
    element = size.to_bytes(4, "big") + size.to_bytes(4, "big")
    chunks = [Chunk(b"MAPS", CH_TABLE, block(header) + block(element) + b"\x00"),
              Chunk(b"MAPT", CH_RIFF, bytes(types))]
    for cid in (b"MAPH", b"MAPO", b"M3LO", b"M3HI", b"MAP5", b"MAPE", b"MAP7"):
        chunks.append(Chunk(cid, CH_RIFF, bytes(tiles)))
    for cid in (b"MAP2", b"MAP8"):
        chunks.append(Chunk(cid, CH_RIFF, bytes(tiles * 2)))
    path = tmp_path / name
    write_container(path, Container("none", 33060, 0, serialize_chunks(chunks)))
    return path


def projection(size: int = SIZE) -> Projection:
    return Projection.for_bounds(BOUNDS, size=size, crop_to_square=False)


def masks_with(proj: Projection, buildings: Grid, water: Grid | None = None) -> MaskSet:
    def blank() -> Grid:
        return Grid(proj.size_x, proj.size_y)

    return MaskSet(projection=proj, buildings=buildings, built_up=blank(),
                   green=blank(), water=water or blank())


def a_town(name, gx, gy, proj, pop=1000) -> Town:
    return Town(name=name, kind="town", is_city=False, size="medium",
                grid_x=gx, grid_y=gy, tile=gy * proj.size_x + gx,
                lon=9.0, lat=48.5, population=pop)


# Placement


def test_house_tile_matches_the_observed_encoding(tmp_path: Path) -> None:
    proj = projection()
    buildings = Grid(SIZE, SIZE)
    buildings.set(20, 20)
    sg = Savegame.load(make_scenario(tmp_path))
    place_houses(sg, [a_town("A", 20, 20, proj)], masks_with(proj, buildings),
                 proj, factor=2, erosion=0, empty_probability=0.0,
                 park_probability=0.0)

    m = sg.map
    tile = 20 * SIZE + 20
    assert m.type[tile] == HOUSE_TYPE_BYTE == 0x30
    assert m.m2[tile] == 0, "town index"
    assert m.m3[tile] == HOUSE_COMPLETE == 0x80
    assert m.m4[tile] == 0, "this build keeps the id in m8, not m4"
    assert m.m5[tile] == 0, "complete houses carry no construction state"
    assert m.m6[tile] == 0 and m.m7[tile] == 0
    assert m.m8[tile] in SINGLE_TILE_HOUSE_IDS


def test_a_supplied_mask_is_used_instead_of_eroding_again(tmp_path: Path) -> None:
    proj = projection()
    buildings = Grid(SIZE, SIZE)
    buildings.fill_rect(10, 10, 30, 30)
    already = Grid(SIZE, SIZE)
    already.fill_rect(20, 20, 24, 24)
    sg = Savegame.load(make_scenario(tmp_path))
    result = place_houses(sg, [a_town("A", 20, 20, proj)],
                          masks_with(proj, buildings), proj, factor=2,
                          erosion=3, buildings=already,
                          empty_probability=0.0, park_probability=0.0)

    assert result.placed == 16, "placed from the supplied mask, not the raw one"
    assert result.eroded_away == 400 - 16
    assert sg.map.tile_type(11 * SIZE + 11) != MP_HOUSE


def test_void_ring_and_water_are_skipped(tmp_path: Path) -> None:
    proj = projection()
    buildings = Grid(SIZE, SIZE)
    buildings.fill_rect(0, 0, SIZE, SIZE)          # everything, edges included
    water = Grid(SIZE, SIZE)
    water.fill_rect(30, 30, 40, 40)
    sg = Savegame.load(make_scenario(tmp_path))
    result = place_houses(sg, [a_town("A", 20, 20, proj)],
                          masks_with(proj, buildings, water), proj, factor=2,
                          erosion=0, empty_probability=0.0, park_probability=0.0)

    assert result.skipped_water == 100
    assert result.skipped_void > 0
    m = sg.map
    assert m.tile_type(35 * SIZE + 35) != MP_HOUSE
    for x in range(SIZE):
        assert m.tile_type((SIZE - 1) * SIZE + x) == MP_VOID
    assert result.placed == (SIZE - 2) ** 2 - 100


def test_houses_go_to_their_nearest_town(tmp_path: Path) -> None:
    proj = projection()
    buildings = Grid(SIZE, SIZE)
    buildings.fill_rect(1, 1, SIZE - 1, SIZE - 1)
    sg = Savegame.load(make_scenario(tmp_path))
    towns = [a_town("West", 8, 32, proj), a_town("East", 55, 32, proj)]
    result = place_houses(sg, towns, masks_with(proj, buildings), proj, factor=2)

    m = sg.map
    assert m.m2[32 * SIZE + 5] == 0
    assert m.m2[32 * SIZE + 58] == 1
    assert sum(result.per_town) == result.placed
    assert all(n > 0 for n in result.per_town)


# Zoning


def test_house_type_follows_distance_from_the_center(tmp_path: Path) -> None:
    proj = projection()
    buildings = Grid(SIZE, SIZE)
    buildings.fill_rect(2, 2, 62, 62)
    sg = Savegame.load(make_scenario(tmp_path))
    town = a_town("City", 32, 32, proj)
    town.building_tiles = 100000          # large enough to have a real center
    place_houses(sg, [town], masks_with(proj, buildings), proj, factor=2)

    m = sg.map
    rank = {hid: k for k, hid in enumerate(HOUSE_IDS_BY_ZONE)}
    middle = rank[m.m8[32 * SIZE + 32]]
    edge = rank[m.m8[3 * SIZE + 3]]
    assert middle < edge, "the center must draw from the inner end of the ordering"


def test_population_shift_moves_the_mix_toward_cottages(tmp_path: Path) -> None:
    rank = {hid: k for k, hid in enumerate(HOUSE_IDS_BY_ZONE)}

    def mean_rank(result) -> float:
        return sum(rank[h] * n for h, n in result.by_id.items()) / sum(result.by_id.values())

    low = _big_town_run(tmp_path, "e.scn", park_probability=0.0, population_shift=1.0)
    high = _big_town_run(tmp_path, "f.scn", park_probability=0.0, population_shift=4.0)
    assert high.placed == low.placed, "the shift changes types, not how many"
    assert mean_rank(high) > mean_rank(low)


# Clearing

def test_clear_town_tiles_resets_houses_and_roads(tmp_path: Path) -> None:
    sg = Savegame.load(make_scenario(tmp_path))
    m = sg.map
    m.set_tile_type(100, MP_HOUSE)
    m.m2[100] = 7
    m.m8[100] = 39
    m.set_tile_type(200, MP_ROAD)
    m.m1[200] = 3

    assert clear_town_tiles(sg) == 2
    for tile in (100, 200):
        assert m.tile_type(tile) == MP_CLEAR
        assert m.m1[tile] == 16, "owner none"
        assert m.m5[tile] == 3, "grass at full density"
        assert m.m2[tile] == 0 and m.m8[tile] == 0


# Empty tiles and parks


def _big_town_run(tmp_path: Path, name: str, **kwargs):
    proj = projection()
    buildings = Grid(SIZE, SIZE)
    buildings.fill_rect(2, 2, 62, 62)
    sg = Savegame.load(make_scenario(tmp_path, name))
    town = a_town("City", 32, 32, proj)
    town.building_tiles = 100000
    return place_houses(sg, [town], masks_with(proj, buildings), proj,
                        factor=2, erosion=0, **kwargs)


def test_empty_probability_leaves_gaps(tmp_path: Path) -> None:
    none = _big_town_run(tmp_path, "a.scn", empty_probability=0.0,
                         park_probability=0.0)
    some = _big_town_run(tmp_path, "b.scn", empty_probability=0.2,
                         park_probability=0.0)
    assert none.left_empty == 0
    assert some.left_empty > 0
    total = some.placed + some.left_empty
    assert 0.17 < some.left_empty / total < 0.23, "should land near one in five"
    assert some.placed < none.placed


def test_park_probability_places_park_ids(tmp_path: Path) -> None:
    from openttdgen.scenario.houses import DEFAULT_PARK_PROBABILITY, PARK_HOUSE_IDS

    want = DEFAULT_PARK_PROBABILITY
    result = _big_town_run(tmp_path, "d.scn", empty_probability=0.0)
    assert result.parks > 0
    share = result.parks / result.placed
    assert want * 0.6 < share < want * 1.4, (
        "asked for %.3f, planted %.3f" % (want, share))
    # The zoned mix thins these ids to near nothing, so parks dominate the count.
    placed_park_ids = sum(result.by_id.get(i, 0) for i in PARK_HOUSE_IDS)
    assert placed_park_ids >= result.parks
