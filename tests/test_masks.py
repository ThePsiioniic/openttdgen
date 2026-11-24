from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pbf

from openttdgen.map import mvt
from openttdgen.map.masks import (
    WATER_LINE_KINDS_ALL,
    build_masks,
)
from openttdgen.map.pmtiles import Archive, tile_to_lonlat
from openttdgen.map.project import Projection

Z, TX, TY = 15, 17219, 11284
SIZE = 64  # grid tiles spanning exactly the one source tile


def tile_bounds(z=Z, x=TX, y=TY):
    lon0, lat0 = tile_to_lonlat(z, x, y, 0, 0)
    lon1, lat1 = tile_to_lonlat(z, x, y, 4096, 4096)
    return (min(lon0, lon1), min(lat0, lat1), max(lon0, lon1), max(lat0, lat1))


def ring(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def make_archive(tmp_path: Path, features_by_layer: dict) -> Path:
    layers = [pbf.encode_layer(name, feats)
              for name, feats in features_by_layer.items()]
    path = tmp_path / "synthetic.pmtiles"
    path.write_bytes(pbf.build_archive({(Z, TX, TY): pbf.encode_tile(layers)},
                                       bounds=tile_bounds()))
    return path


def projection() -> Projection:
    return Projection.for_bounds(tile_bounds(), size=SIZE, crop_to_square=False)


def build(path: Path, **kwargs):
    with Archive(path) as archive:
        return build_masks(archive, projection(), zoom=Z, **kwargs)


# Buildings

def test_building_polygon_is_stamped(tmp_path: Path) -> None:
    # A quarter of the source tile, so it is much bigger than one grid tile.
    path = make_archive(tmp_path, {"buildings": [
        (mvt.POLYGON, pbf.encode_rings([ring(0, 0, 2048, 2048)]),
         {"kind": "building"})]})
    masks = build(path)
    assert masks.buildings.count_nonzero() == pytest.approx(SIZE * SIZE / 4, rel=0.1)
    assert masks.buildings.get(5, 5) == 1
    assert masks.buildings.get(SIZE - 5, SIZE - 5) == 0


def test_tiny_building_still_marks_a_tile(tmp_path: Path) -> None:
    """At 13 m per tile most footprints are smaller than a tile and would fill
    to nothing.
    """
    path = make_archive(tmp_path, {"buildings": [
        (mvt.POLYGON, pbf.encode_rings([ring(2000, 2000, 2010, 2010)]),
         {"kind": "building"})]})
    masks = build(path)
    assert masks.buildings.count_nonzero() >= 1


# Landuse

def test_landuse_splits_into_built_up_and_green(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"landuse": [
        (mvt.POLYGON, pbf.encode_rings([ring(0, 0, 2048, 4096)]),
         {"kind": "residential"}),
        (mvt.POLYGON, pbf.encode_rings([ring(2048, 0, 4096, 4096)]),
         {"kind": "forest"}),
    ]})
    masks = build(path)
    half = SIZE * SIZE / 2
    assert masks.built_up.count_nonzero() == pytest.approx(half, rel=0.05)
    assert masks.green.count_nonzero() == pytest.approx(half, rel=0.05)
    # px maps to grid y because the projection transposes. Grid.get takes (x, y).
    assert masks.built_up.get(32, 5) == 1 and masks.green.get(32, 5) == 0
    assert masks.green.get(32, SIZE - 5) == 1


# Water

def test_the_sea_is_water(tmp_path: Path) -> None:
    """Protomaps calls the sea "ocean", not "water"."""
    path = make_archive(tmp_path, {"water": [
        (mvt.POLYGON, pbf.encode_rings([ring(1024, 1024, 3072, 3072)]),
         {"kind": "ocean"})]})
    assert build(path).water.count_nonzero() == pytest.approx(SIZE * SIZE / 4, rel=0.1)


def test_lakes_and_sea_are_still_but_rivers_are_not(tmp_path: Path) -> None:
    """The terrain pass levels still water flat but lets rivers step down."""
    from openttdgen.map.masks import STILL_WATER_KINDS, WATER_AREA_KINDS
    assert STILL_WATER_KINDS < WATER_AREA_KINDS
    path = make_archive(tmp_path, {"water": [
        (mvt.POLYGON, pbf.encode_rings([ring(0, 0, 2048, 4096)]),
         {"kind": "lake"}),
        (mvt.POLYGON, pbf.encode_rings([ring(2048, 0, 4096, 4096)]),
         {"kind": "river"}),
    ]})
    masks = build(path)
    half = SIZE * SIZE / 2
    assert masks.water.count_nonzero() == pytest.approx(2 * half, rel=0.05)
    assert masks.still.count_nonzero() == pytest.approx(half, rel=0.05)


def test_river_line_is_drawn_but_stream_is_not(tmp_path: Path) -> None:
    features = {"water": [
        (mvt.LINESTRING, [pbf.command(pbf.MOVE_TO, 1), pbf.zigzag(0), pbf.zigzag(2048),
                          pbf.command(pbf.LINE_TO, 1), pbf.zigzag(4096), pbf.zigzag(0)],
         {"kind": "river"}),
    ]}
    path = make_archive(tmp_path, features)
    assert build(path).water.count_nonzero() >= SIZE - 2

    features["water"][0] = (features["water"][0][0], features["water"][0][1],
                            {"kind": "stream"})
    stream_path = tmp_path / "stream.pmtiles"
    stream_path.write_bytes(pbf.build_archive(
        {(Z, TX, TY): pbf.encode_tile([pbf.encode_layer("water", features["water"])])},
        bounds=tile_bounds()))
    assert build(stream_path).water.count_nonzero() == 0
    assert build(stream_path, water_lines=WATER_LINE_KINDS_ALL).water.count_nonzero() > 0


def _line_across(y: int, attrs: dict):
    return (mvt.LINESTRING,
            [pbf.command(pbf.MOVE_TO, 1), pbf.zigzag(0), pbf.zigzag(y),
             pbf.command(pbf.LINE_TO, 1), pbf.zigzag(4096), pbf.zigzag(0)],
            attrs)


def test_named_waterways_drops_only_the_unnamed_lines(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"water": [
        _line_across(1024, {"kind": "river", "name": "Suzhou Creek"}),
        _line_across(3072, {"kind": "river"}),
    ]})
    every = build(path).water.count_nonzero()
    named = build(path, named_waterways=True).water.count_nonzero()
    assert named >= SIZE - 2
    assert named < every * 0.6


def test_named_waterways_leaves_water_areas_alone(tmp_path: Path) -> None:
    path = make_archive(tmp_path, {"water": [
        (mvt.POLYGON, pbf.encode_rings([ring(0, 0, 2048, 4096)]), {"kind": "lake"}),
    ]})
    assert (build(path, named_waterways=True).water.count_nonzero()
            == build(path).water.count_nonzero())


def test_town_waterways_clips_lines_but_not_areas_on_settled_land(tmp_path: Path) -> None:
    town = (mvt.POLYGON, pbf.encode_rings([ring(0, 0, 2048, 4096)]),
            {"kind": "residential"})
    lake = (mvt.POLYGON, pbf.encode_rings([ring(0, 3584, 2048, 4096)]),
            {"kind": "lake"})
    path = make_archive(tmp_path, {
        "landuse": [town],
        "water": [_line_across(2048, {"kind": "river"}), lake]})

    kept = build(path)
    clipped = build(path, town_waterways=False)
    areas = build(path, water_lines=frozenset()).water

    lines_kept = kept.water.difference(areas)
    lines_clipped = clipped.water.difference(areas)
    assert lines_clipped.intersection(clipped.built_up).count_nonzero() == 0
    assert lines_kept.intersection(kept.built_up).count_nonzero() > 0
    # Outside town the line is untouched, and the lake in town is still there.
    assert lines_clipped.count_nonzero() >= SIZE // 2 - 2
    assert clipped.water.intersection(areas).count_nonzero() == areas.count_nonzero()


# Mask set

def test_worker_processes_paint_exactly_what_one_process_does(tmp_path: Path) -> None:
    building = (mvt.POLYGON, pbf.encode_rings([ring(500, 500, 3500, 3500)]),
                {"kind": "building"})
    river = (mvt.LINESTRING,
             [pbf.command(pbf.MOVE_TO, 1), pbf.zigzag(0), pbf.zigzag(2048),
              pbf.command(pbf.LINE_TO, 1), pbf.zigzag(4096), pbf.zigzag(0)],
             {"kind": "river"})
    body = pbf.encode_tile([pbf.encode_layer("buildings", [building]),
                            pbf.encode_layer("water", [river])])
    tiles = {(Z, TX + dx, TY + dy): body for dx in (0, 1) for dy in (0, 1)}
    b0, b1 = tile_bounds(Z, TX, TY), tile_bounds(Z, TX + 1, TY + 1)
    bounds = (min(b0[0], b1[0]), min(b0[1], b1[1]), max(b0[2], b1[2]), max(b0[3], b1[3]))
    path = tmp_path / "four.pmtiles"
    path.write_bytes(pbf.build_archive(tiles, bounds=bounds))
    proj = Projection.for_bounds(bounds, size=SIZE, crop_to_square=False)

    with Archive(path) as archive:
        serial = build_masks(archive, proj, zoom=Z, workers=1)
        parallel = build_masks(archive, proj, zoom=Z, workers=2)

    assert serial.buildings.count_nonzero() > 0 and serial.water.count_nonzero() > 0
    for name, grid in serial.grids().items():
        assert grid.data == parallel.grids()[name].data, name


# Road presets

def _road_line(y: int) -> list[int]:
    """A horizontal line right across the source tile."""
    return [pbf.command(pbf.MOVE_TO, 1), pbf.zigzag(0), pbf.zigzag(y),
            pbf.command(pbf.LINE_TO, 1), pbf.zigzag(4096), pbf.zigzag(0)]


def _road_archive(tmp_path: Path, kinds_and_details):
    """One line per (kind, kind_detail), all the same length."""
    features = [(mvt.LINESTRING, _road_line(400 + i * 600),
                 {"kind": kind, "kind_detail": detail})
                for i, (kind, detail) in enumerate(kinds_and_details)]
    return make_archive(tmp_path, {"roads": features})


# (kind, kind_detail) pairs measured in real data, not taken from the schema.
REAL_ROAD_PAIRS = [
    ("minor_road", "residential"), ("minor_road", "unclassified"),
    ("major_road", "tertiary"), ("major_road", "tertiary_link"),
    ("major_road", "secondary"), ("major_road", "primary"),
    ("highway", "motorway"), ("highway", "motorway_link"),
    ("other", None),
]


def _kept_by(preset) -> set:
    kinds, drop = preset
    return {(k, d) for k, d in REAL_ROAD_PAIRS if k in kinds and d not in drop}


def test_presets_are_nested_from_widest_to_narrowest() -> None:
    """Nesting is about which roads survive, not the raw preset fields."""
    from openttdgen.map.masks import ROAD_PRESETS
    order = ["all", "major", "main", "highway"]
    assert list(ROAD_PRESETS) == order
    for wider, narrower in zip(order, order[1:], strict=False):
        kept_wide = _kept_by(ROAD_PRESETS[wider])
        kept_thin = _kept_by(ROAD_PRESETS[narrower])
        assert kept_thin < kept_wide, "%s must be a strict subset of %s" % (
            narrower, wider)


def test_major_drops_residential_streets(tmp_path: Path) -> None:
    from openttdgen.map.masks import ROAD_PRESETS
    path = _road_archive(tmp_path, [("minor_road", "residential"),
                                    ("major_road", "secondary")])
    kinds, drop = ROAD_PRESETS["major"]
    kept = build(path, road_kinds=kinds, road_drop_details=drop)
    both = build(path)
    assert kept.roads.count_nonzero() < both.roads.count_nonzero()
    assert kept.roads.count_nonzero() > 0, "the major road must survive"
