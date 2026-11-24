from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen.openttd.binary import write_gamma
from openttdgen.openttd.chunks import (
    SLE_FILE_HAS_LENGTH_FIELD,
    SLE_FILE_STRING,
    SLE_FILE_STRUCT,
    SLE_FILE_U8,
    SLE_FILE_U16,
    SLE_FILE_U32,
    Field,
    build_table_chunk,
    decode_record,
    encode_record,
    serialize_chunks,
)
from openttdgen.openttd.container import Container
from openttdgen.openttd.savegame import Savegame
from openttdgen.scenario.plant import (
    REFERENCE_TOWN,
    PlantError,
    plant_towns,
    reference_record,
    town_record,
)
from openttdgen.scenario.towns import Town

ROOT = Path(__file__).resolve().parents[1]
EMPTY = ROOT / "templates" / "empty.scn"
needs_scenario = pytest.mark.skipif(not EMPTY.exists(),
                                    reason="empty.scn not present")


def f(type_byte: int, name: str, sub=None) -> Field:
    return Field(type_byte=type_byte, name=name, sub=sub)


SIMPLE = [f(SLE_FILE_U32, "xy"), f(SLE_FILE_STRING, "name"),
          f(SLE_FILE_U8, "flags")]


# Records

def test_scalar_and_string_roundtrip() -> None:
    values = {"xy": 123456, "name": "Böblingen", "flags": 7}
    assert decode_record(SIMPLE, encode_record(SIMPLE, values)) == values


def test_struct_list_roundtrip() -> None:
    sub = [f(SLE_FILE_U8, "cargo"), f(SLE_FILE_U16, "history")]
    fields = [f(SLE_FILE_STRUCT | SLE_FILE_HAS_LENGTH_FIELD, "supplied", sub)]
    values = {"supplied": [{"cargo": 1, "history": 9}, {"cargo": 2, "history": 8}]}
    assert decode_record(fields, encode_record(fields, values)) == values


# Planting-

def a_town(name="Testville", tile=1234, city=False) -> Town:
    return Town(name=name, kind="city" if city else "village", is_city=city,
                size="large" if city else "small", grid_x=1, grid_y=1, tile=tile,
                lon=9.0, lat=48.5, population=100)


def test_town_record_sets_the_fields_that_matter() -> None:
    fields = SIMPLE + [f(SLE_FILE_U8, "larger_town"), f(SLE_FILE_U8, "layout"),
                       f(SLE_FILE_U32, "townnameparts")]
    rec = town_record(a_town(name="Ulm", tile=99, city=True), fields)
    assert rec["xy"] == 99
    assert rec["name"] == "Ulm"
    assert rec["larger_town"] == 1
    assert rec["townnameparts"] == 0, "cleared so the custom name is used"


def _city_savegame(chunk) -> Savegame:
    return Savegame(Container("none", 300, 0, serialize_chunks([chunk])))


def test_an_undecodable_reference_is_not_cloned() -> None:
    chunk = build_table_chunk(b"CITY", SIMPLE, [])
    chunk.body = chunk.body[:-1] + write_gamma(2) + b"\x00" + b"\x00"
    assert reference_record(_city_savegame(chunk)) is None


def test_plant_towns_refuses_a_sparse_city_chunk() -> None:
    sg = _city_savegame(build_table_chunk(b"CITY", SIMPLE, [], sparse=True))
    with pytest.raises(PlantError, match="sparse"):
        plant_towns(sg, [a_town()])


# Against the real scenario

@needs_scenario
def test_every_table_chunk_reencodes_byte_exactly() -> None:
    sg = Savegame.load(EMPTY)
    checked = records = 0
    for chunk in sg.chunks:
        if not chunk.has_table_header:
            continue
        fields = chunk.table_header()
        assert fields is not None, "%s header did not parse" % chunk.label
        blocks = [b for b in chunk.blocks() if not b.is_header]
        records += len(blocks)
        decoded = ([(b.index, decode_record(fields, b.data)) for b in blocks]
                   if chunk.is_sparse
                   else [decode_record(fields, b.data) for b in blocks])
        rebuilt = build_table_chunk(chunk.id, fields, decoded, sparse=chunk.is_sparse)
        assert rebuilt.body == chunk.body, "%s did not round-trip" % chunk.label
        checked += 1
    assert checked > 60 and records > 5000


@needs_scenario
def test_plant_towns_changes_only_the_city_chunk(tmp_path: Path) -> None:
    sg = Savegame.load(EMPTY)
    before = {c.id: c.body for c in sg.chunks}

    towns = [a_town("Alpha", tile=100, city=True), a_town("Beta", tile=200)]
    result = plant_towns(sg, towns)
    assert result.towns == 2 and result.previous_towns == 0

    out = tmp_path / "planted.scn"
    sg.save(out)
    reloaded = Savegame.load(out)
    after = {c.id: c.body for c in reloaded.chunks}

    assert set(before) == set(after)
    assert {k for k in before if before[k] != after[k]} == {b"CITY"}

    chunk = reloaded.get("CITY")
    fields = chunk.table_header()
    recs = [decode_record(fields, b.data) for b in chunk.blocks() if not b.is_header]
    assert [r["name"] for r in recs] == ["Alpha", "Beta"]
    assert [r["xy"] for r in recs] == [100, 200]
    assert [r["larger_town"] for r in recs] == [1, 0]
    assert all(r["growth_rate"] == REFERENCE_TOWN["growth_rate"] for r in recs), \
        "a template without towns gets the built-in record"


@needs_scenario
def test_the_built_in_town_fits_the_template() -> None:
    fields = Savegame.load(EMPTY).get("CITY").table_header()
    assert set(REFERENCE_TOWN) <= {f.name for f in fields}
