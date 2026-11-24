from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen import Savegame, serialize_chunks
from openttdgen.openttd.binary import write_gamma, write_string
from openttdgen.openttd.chunks import (
    CH_RIFF,
    CH_TABLE,
    Chunk,
    Field,
    build_table_chunk,
)
from openttdgen.openttd.container import Container, write_container
from openttdgen.openttd.tiles import MP_CLEAR, MP_HOUSE, MP_RAILWAY, MP_ROAD, MP_VOID, MP_WATER
from openttdgen.scenario.roads import ROAD_TILE_DEPOT
from openttdgen.scenario.water import RIVER_M1
from openttdgen.scnservice import ScnError, ScnService

SIZE_X = SIZE_Y = 64
NUM_TILES = SIZE_X * SIZE_Y
SL_VERSION = 300

# Three towns, and the tiles each owns: index -> list of (x, y).
TOWN_NAMES = ("Alpha", "Beta", "Gamma")
TOWN_TILES = {0: [(10, 10), (11, 10)], 1: [(20, 20)], 2: [(30, 30), (31, 30)]}

CITY_FIELDS = [Field(type_byte=0x06, name="xy"),
               Field(type_byte=0x0A, name="name"),
               Field(type_byte=0x02, name="larger_town")]


def _block(payload: bytes) -> bytes:
    return write_gamma(len(payload) + 1) + payload


def _maps_chunk() -> Chunk:
    header = b"\x06" + write_string("dim_x") + b"\x06" + write_string("dim_y") + b"\x00"
    element = SIZE_X.to_bytes(4, "big") + SIZE_Y.to_bytes(4, "big")
    return Chunk(id=b"MAPS", type=CH_TABLE,
                 body=_block(header) + _block(element) + b"\x00")


def _synthetic_payload() -> bytes:
    types = bytearray(NUM_TILES)
    m2 = bytearray(NUM_TILES * 2)
    for y in range(SIZE_Y):
        for x in range(SIZE_X):
            edge = x == SIZE_X - 1 or y == SIZE_Y - 1
            types[y * SIZE_X + x] = (MP_VOID if edge else MP_CLEAR) << 4

    # Town 1's first tile is a road, so the renumber walks both tile types.
    for index, tiles in TOWN_TILES.items():
        for spot, (x, y) in enumerate(tiles):
            tile = y * SIZE_X + x
            kind = MP_ROAD if (index == 1 and spot == 0) else MP_HOUSE
            types[tile] = kind << 4
            m2[tile * 2:tile * 2 + 2] = index.to_bytes(2, "big")

    chunks = [_maps_chunk(),
              Chunk(b"MAPT", CH_RIFF, bytes(types)),
              Chunk(b"MAPH", CH_RIFF, bytes((i * 7) % 16 for i in range(NUM_TILES)))]
    for cid in (b"MAPO", b"M3LO", b"M3HI", b"MAP5", b"MAPE", b"MAP7"):
        chunks.append(Chunk(cid, CH_RIFF, bytes(NUM_TILES)))
    chunks.append(Chunk(b"MAP2", CH_RIFF, bytes(m2)))
    chunks.append(Chunk(b"MAP8", CH_RIFF, bytes(NUM_TILES * 2)))

    records = [{"xy": 20 * SIZE_X + 20 + i, "name": name, "larger_town": 0}
               for i, name in enumerate(TOWN_NAMES)]
    chunks.append(build_table_chunk(b"CITY", CITY_FIELDS, records))
    return serialize_chunks(chunks)


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    write_container(tmp_path / "template.scn",
                    Container("none", SL_VERSION, 0, _synthetic_payload()))
    return tmp_path


@pytest.fixture
def service(workdir: Path) -> ScnService:
    return ScnService(roots=[workdir])


def _open(service: ScnService) -> str:
    return service.open_scn("template.scn")["handle"]


def _town_index_at(path: Path, x: int, y: int) -> tuple[int, int]:
    tiles = Savegame.load(path).map
    tile = tiles.index(x, y)
    return tiles.tile_type(tile), tiles.m2[tile]


# Session

def test_reopening_the_same_path_reuses_the_handle(service: ScnService) -> None:
    first = service.open_scn("template.scn")["handle"]
    assert service.open_scn("template.scn")["handle"] == first
    assert len(service.list_open()["open"]) == 1


def test_paths_outside_the_roots_are_refused(service: ScnService,
                                             tmp_path: Path) -> None:
    outside = tmp_path.parent / "elsewhere.scn"
    with pytest.raises(ScnError, match="outside the allowed roots"):
        service.open_scn(str(outside))


def test_non_scenario_suffixes_are_refused(service: ScnService) -> None:
    with pytest.raises(ScnError, match="does not end in"):
        service.open_scn("notes.txt")


def test_close_refuses_to_drop_unsaved_changes(service: ScnService) -> None:
    handle = _open(service)
    service.set_height_region(handle, 5, 5, 2, 2, 9)
    with pytest.raises(ScnError, match="unsaved changes"):
        service.close_scn(handle)
    assert service.close_scn(handle, discard=True)["discarded_changes"] == 1


def test_eviction_refuses_when_everything_is_dirty(workdir: Path) -> None:
    write_container(workdir / "second.scn",
                    Container("none", SL_VERSION, 0, _synthetic_payload()))
    service = ScnService(roots=[workdir], max_open=1)
    handle = _open(service)
    service.set_height_region(handle, 5, 5, 1, 1, 3)
    with pytest.raises(ScnError, match="unsaved changes"):
        service.open_scn("second.scn")


# Reading

def test_read_tiles_is_capped(service: ScnService) -> None:
    handle = _open(service)
    with pytest.raises(ScnError, match="limit is"):
        service.read_tiles(handle, 0, 0, 100, 100)


def test_read_tiles_returns_requested_fields(service: ScnService) -> None:
    handle = _open(service)
    out = service.read_tiles(handle, 10, 10, 2, 1, fields=["type", "m2"])
    assert out["fields"] == ["type", "m2"]
    assert out["rows"] == [[[MP_HOUSE << 4, 0], [MP_HOUSE << 4, 0]]]


def test_inspect_counts_tile_types(service: ScnService) -> None:
    handle = _open(service)
    types = service.inspect_scn(handle)["tile_types"]
    assert types["house"] == 4 and types["road"] == 1
    assert types["void"] == SIZE_X + SIZE_Y - 1


def test_height_stats_over_a_region(service: ScnService) -> None:
    handle = _open(service)
    stats = service.height_stats(handle, 0, 0, 4, 1)
    assert stats["tiles"] == 4
    assert stats["min"] == 0 and stats["max"] == 14


# Overview

def test_overview_covers_the_whole_map_in_one_call(service: ScnService) -> None:
    handle = _open(service)
    out = service.overview(handle, cols=8)
    assert (out["cols"], out["rows"]) == (8, 8)
    assert out["factor"] == 8 and out["tiles_per_block"] == 64
    assert len(out["map"]) == 8 and all(len(r) == 8 for r in out["map"])


def test_overview_dominant_is_the_commonest_tile(service: ScnService) -> None:
    handle = _open(service)
    out = service.overview(handle, cols=8)
    assert out["stat"] == "dominant"
    # Four houses and a road cannot outvote 64 tiles of grass in any block.
    assert set("".join(out["map"])) == {"."}


def test_overview_notable_surfaces_single_tiles(service: ScnService) -> None:
    handle = _open(service)
    out = service.overview(handle, cols=8, stat="notable")
    assert out["map"][1][1] == "#"          # the two houses at (10, 10)
    assert out["map"][2][2] == "="          # the road at (20, 20)
    assert out["legend"]["#"] == "house"


def test_overview_height_reports_its_own_range(service: ScnService) -> None:
    handle = _open(service)
    out = service.overview(handle, field="height", cols=8)
    assert out["stat"] == "max"
    assert 0 <= out["height_range"]["min"] <= out["height_range"]["max"] <= 15
    assert set("".join(out["map"])) <= set("0123456789")
    # Heights run 0..15, so the per-block minima sit below the per-block maxima.
    lowest = service.overview(handle, field="height", cols=8, stat="min")
    assert lowest["height_range"]["max"] < out["height_range"]["min"]


def test_overview_coverage_scales_to_the_busiest_block(service: ScnService) -> None:
    handle = _open(service)
    out = service.overview(handle, field="house", cols=8)
    assert out["peak_block"]["tiles"] == 2   # both of town 0's houses
    assert out["peak_block"]["of"] == 64
    assert out["map"][1][1] == "9"


def test_overview_reads_a_sub_region(service: ScnService) -> None:
    handle = _open(service)
    out = service.overview(handle, x=8, y=8, width=8, height=8, cols=8)
    assert out["factor"] == 1 and out["region"]["x"] == 8
    assert out["map"][2][2] == "#" and out["map"][2][3] == "#"


def test_overview_rejects_a_bad_field_or_stat(service: ScnService) -> None:
    handle = _open(service)
    with pytest.raises(ScnError, match="field must be"):
        service.overview(handle, field="elevation")
    with pytest.raises(ScnError, match="stat for field"):
        service.overview(handle, field="height", stat="dominant")
    with pytest.raises(ScnError, match="cols must be"):
        service.overview(handle, cols=500)


# Tile edits

def test_set_height_region_skips_void(service: ScnService) -> None:
    handle = _open(service)
    out = service.set_height_region(handle, SIZE_X - 2, 0, 2, 1, 5)
    assert out["changed"] == 1 and out["skipped_void"] == 1


def test_set_height_region_reports_risky_tiles(service: ScnService) -> None:
    handle = _open(service)
    out = service.set_height_region(handle, 10, 10, 2, 1, 7)
    assert out["reshaped_not_clear"] == {"house": 2}


def test_set_tile_refuses_void(service: ScnService) -> None:
    handle = _open(service)
    with pytest.raises(ScnError, match="is void"):
        service.set_tile(handle, SIZE_X - 1, 0, {"height": 3})


def test_set_tile_checks_every_value_before_writing(service: ScnService) -> None:
    handle = _open(service)
    with pytest.raises(ScnError, match="m2 must be 0..65535"):
        service.set_tile(handle, 5, 5, {"m5": 1, "m2": 70000})
    assert service.read_tiles(handle, 5, 5, 1, 1, fields=["m5"])["rows"] == [[[0]]]
    assert not service.changes(handle)["dirty"]


def test_regions_must_be_at_least_one_tile(service: ScnService) -> None:
    handle = _open(service)
    with pytest.raises(ScnError, match="at least 1"):
        service.set_height_region(handle, 5, 5, 0, 2, 3)
    with pytest.raises(ScnError, match="at least 1"):
        service.height_stats(handle, 5, 5, -2, 2)
    assert not service.changes(handle)["dirty"]


def test_make_sea_region_drowns_land_and_levels_the_edge(
        service: ScnService, workdir: Path) -> None:
    handle = _open(service)
    out = service.make_sea_region(handle, 8, 8, SIZE_X - 8, 4, 3)
    assert out["flooded"] == {"clear": 4 * (SIZE_X - 9) - 2, "house": 2}
    assert out["skipped_void"] == 4
    assert out["shore_reshaped"] == 5 + (SIZE_X - 9)   # column x=7, row y=7

    service.save_scn(handle, "out.scn")
    tiles = Savegame.load(workdir / "out.scn").map
    house = tiles.index(10, 10)
    assert tiles.tile_type(house) == MP_WATER and tiles.m2[house] == 0
    assert tiles.m1[house] == RIVER_M1 and tiles.height[house] == 3
    edge = tiles.index(SIZE_X - 1, 9)
    assert tiles.tile_type(edge) == MP_VOID and tiles.height[edge] == 3


def test_make_sea_region_refuses_rail(service: ScnService) -> None:
    handle = _open(service)
    service.set_tile(handle, 5, 5, {"type": MP_RAILWAY << 4})
    with pytest.raises(ScnError, match="railway"):
        service.make_sea_region(handle, 4, 4, 3, 3, 3)
    assert service.read_tiles(handle, 4, 4, 1, 1)["rows"][0][0][0] == MP_CLEAR << 4


def test_save_checks_the_level_before_applying_deletes(service: ScnService) -> None:
    handle = _open(service)
    service.delete_town(handle, 0)
    with pytest.raises(ScnError, match="0-9 or 'max'"):
        service.save_scn(handle, "out.scn", compression="lzma", level=12)
    assert service.read_towns(handle)["rows"][0]["deleted"] is True
    assert service.save_scn(handle, "out.scn", compression="lzma",
                            level="max")["towns"]["towns_deleted"] == 1


def test_save_refuses_to_overwrite(service: ScnService) -> None:
    handle = _open(service)
    with pytest.raises(ScnError, match="already exists"):
        service.save_scn(handle, "template.scn")


# Towns

def test_rename_survives_a_save(service: ScnService) -> None:
    handle = _open(service)
    service.rename_town(handle, 1, "Renamed")
    service.save_scn(handle, "out.scn")
    reopened = service.open_scn("out.scn")["handle"]
    assert service.read_towns(reopened)["rows"][1]["name"] == "Renamed"


def test_move_town_keeps_off_the_edge(service: ScnService) -> None:
    handle = _open(service)
    with pytest.raises(ScnError, match="tiles from the map edge"):
        service.move_town(handle, 0, 3, 3)
    assert service.move_town(handle, 0, 20, 25)["now"] == 25 * SIZE_X + 20


def test_deleting_the_last_town_is_refused(service: ScnService) -> None:
    handle = _open(service)
    service.delete_town(handle, 0)
    service.delete_town(handle, 1)
    with pytest.raises(ScnError, match="last one left"):
        service.delete_town(handle, 2)


def test_delete_is_deferred_until_save(service: ScnService, workdir: Path,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    handle = _open(service)
    out = service.delete_town(handle, 0)
    assert out["applied_on_save"] is True
    assert out["surviving"] == 2

    # Nothing is rewritten before the save.
    assert service.read_towns(handle)["towns"] == 3
    tiles = service.handles[handle].savegame.map
    assert tiles.m2[tiles.index(30, 30)] == 2

    calls = []
    original = ScnService._renumber_town_tiles
    monkeypatch.setattr(ScnService, "_renumber_town_tiles",
                        lambda self, h, m: calls.append(m) or original(self, h, m))
    service.save_scn(handle, "out.scn")
    assert len(calls) == 1

    reopened = service.open_scn("out.scn")["handle"]
    assert [r["name"] for r in service.read_towns(reopened)["rows"]] == ["Beta", "Gamma"]


def test_many_deletes_renumber_in_one_pass(service: ScnService, workdir: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    handle = _open(service)
    service.delete_town(handle, 0)
    service.delete_town(handle, 1)

    calls = []
    original = ScnService._renumber_town_tiles
    monkeypatch.setattr(ScnService, "_renumber_town_tiles",
                        lambda self, h, m: calls.append(m) or original(self, h, m))
    result = service.save_scn(handle, "out.scn")

    assert len(calls) == 1 and calls[0] == {2: 0}
    assert result["towns"]["towns_deleted"] == 2
    # Gamma's two houses go from index 2 to 0, and the deleted towns' three
    # tiles become grass.
    assert result["towns"]["tiles_remapped"] == 2
    assert result["towns"]["tiles_cleared"] == 3

    out = workdir / "out.scn"
    assert _town_index_at(out, 30, 30) == (MP_HOUSE, 0)
    assert _town_index_at(out, 31, 30) == (MP_HOUSE, 0)
    for x, y in (TOWN_TILES[0] + TOWN_TILES[1]):
        kind, index = _town_index_at(out, x, y)
        assert kind == MP_CLEAR and index == 0


def test_delete_leaves_a_road_depot_alone(service: ScnService,
                                          workdir: Path) -> None:
    handle = _open(service)
    tiles = service.handles[handle].savegame.map
    depot = tiles.index(40, 40)
    tiles.type[depot] = MP_ROAD << 4
    tiles.m5[depot] = ROAD_TILE_DEPOT
    tiles.m2[depot] = 0
    service.delete_town(handle, 0)
    service.save_scn(handle, "out.scn")
    assert _town_index_at(workdir / "out.scn", 40, 40) == (MP_ROAD, 0)


def test_a_failed_save_does_not_renumber_twice(service: ScnService, workdir: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    handle = _open(service)
    service.delete_town(handle, 0)
    original = Savegame.save
    failures = [OSError("disk full")]

    def flaky(self, *args, **kwargs):
        if failures:
            raise failures.pop()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Savegame, "save", flaky)
    with pytest.raises(OSError):
        service.save_scn(handle, "out.scn")
    service.save_scn(handle, "out.scn")

    out = workdir / "out.scn"
    assert _town_index_at(out, 20, 20) == (MP_ROAD, 0)
    assert _town_index_at(out, 30, 30) == (MP_HOUSE, 1)
    reopened = service.open_scn("out.scn")["handle"]
    assert service.read_towns(reopened)["towns"] == 2


def test_undelete_puts_a_town_back(service: ScnService) -> None:
    handle = _open(service)
    service.delete_town(handle, 0)
    assert service.undelete_town(handle, 0)["pending_town_deletes"] == 0
    service.save_scn(handle, "out.scn")
    reopened = service.open_scn("out.scn")["handle"]
    assert service.read_towns(reopened)["towns"] == 3


def test_read_towns_shows_the_index_a_town_will_get(service: ScnService) -> None:
    handle = _open(service)
    service.delete_town(handle, 0)
    rows = service.read_towns(handle)["rows"]
    assert rows[0]["deleted"] is True
    assert rows[1]["index_after_save"] == 0
    assert rows[2]["index_after_save"] == 1


def _write_towns(workdir: Path, payload: dict) -> None:
    (workdir / "towns.json").write_text(json.dumps(payload), encoding="utf-8")


def test_replace_towns_clears_the_old_towns_tiles(service: ScnService,
                                                  workdir: Path) -> None:
    town = {"name": "Solo", "kind": "town", "is_city": False, "size": "small",
            "grid_x": 20, "grid_y": 20, "tile": 20 * SIZE_X + 20,
            "lon": 0.0, "lat": 0.0, "population": 1}
    _write_towns(workdir, {"stats": {"size_x": SIZE_X, "size_y": SIZE_Y},
                           "towns": [town]})
    handle = _open(service)
    out = service.replace_towns(handle, "towns.json")
    assert out["towns"] == 1 and out["tiles_cleared"] == 5
    service.save_scn(handle, "out.scn")
    for tiles in TOWN_TILES.values():
        for x, y in tiles:
            assert _town_index_at(workdir / "out.scn", x, y) == (MP_CLEAR, 0)


def test_replace_towns_refuses_a_file_that_is_not_a_town_list(
        service: ScnService, workdir: Path) -> None:
    _write_towns(workdir, {"towns": []})
    with pytest.raises(ScnError, match="not a town list"):
        service.replace_towns(_open(service), "towns.json")


def test_a_clean_save_leaves_the_town_chunk_alone(service: ScnService,
                                                  workdir: Path) -> None:
    handle = _open(service)
    service.set_height_region(handle, 5, 5, 1, 1, 4)
    assert service.save_scn(handle, "out.scn")["towns"] == {}
    before = Savegame.load(workdir / "template.scn").get("CITY").body
    assert Savegame.load(workdir / "out.scn").get("CITY").body == before