from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pbf

from openttdgen.map import geo, mvt
from openttdgen.map.extract import extract_places
from openttdgen.map.pmtiles import (
    Archive,
    lonlat_to_tile,
    tile_id_to_zxy,
    tile_to_lonlat,
    zxy_to_tile_id,
)

# Tile ids


@pytest.mark.parametrize("z", [0, 3, 8])
def test_tile_id_roundtrip_covers_every_tile(z: int) -> None:
    n = 1 << z
    seen = set()
    step = max(1, n // 16)
    for x in range(0, n, step):
        for y in range(0, n, step):
            tid = zxy_to_tile_id(z, x, y)
            seen.add(tid)
            assert tile_id_to_zxy(tid) == (z, x, y)
    assert len(seen) == len(range(0, n, step)) ** 2


# Web Mercator

@pytest.mark.parametrize("lon,lat", [(0.0, 0.0), (9.18, 48.78), (-122.4, 37.8),
                                     (179.9, -60.0)])
def test_lonlat_tile_roundtrip(lon: float, lat: float) -> None:
    z = 14
    x, y = lonlat_to_tile(lon, lat, z)
    # The tile's own north-west corner must map back into the same tile.
    back_lon, back_lat = tile_to_lonlat(z, x, y, 0, 0)
    assert lonlat_to_tile(back_lon, back_lat, z) == (x, y)
    assert back_lon <= lon and back_lat >= lat


# Archive

def _tile_with_place(name: str, x: int, y: int) -> bytes:
    layer = pbf.encode_layer("places", [
        (mvt.POINT, pbf.encode_point(x, y),
         {"name": name, "kind": "locality", "kind_detail": "town",
          "population": 1234}),
    ])
    return pbf.encode_tile([layer])


SYNTHETIC_TILES = [(14, 8600, 5640), (14, 8601, 5640), (14, 8601, 5641)]


@pytest.fixture(params=[False, True], ids=["root-only", "with-leaf"])
def synthetic(tmp_path: Path, request) -> Path:
    names = ["Alpha", "Beta", "Gamma"]
    points = [(100, 200), (300, 400), (500, 600)]
    tiles = {zxy: _tile_with_place(name, *point)
             for zxy, name, point in zip(SYNTHETIC_TILES, names, points, strict=True)}
    # Header bounds must match where the tiles actually are, not an invented box.
    corners = [tile_to_lonlat(14, x, y, px, py)
               for (_z, x, y), (px, py) in zip(SYNTHETIC_TILES, [(0, 0), (4096, 4096)] * 2, strict=False)]
    lons = [c[0] for c in corners]
    lats = [c[1] for c in corners]
    path = tmp_path / "synthetic.pmtiles"
    path.write_bytes(pbf.build_archive(
        tiles, metadata={"name": "test", "vector_layers": [{"id": "places"}]},
        bounds=(min(lons), min(lats), max(lons), max(lats)), use_leaf=request.param))
    return path


def test_archive_fetches_tiles(synthetic: Path) -> None:
    with Archive(synthetic) as archive:
        body = archive.tile(14, 8601, 5640)
        assert body is not None
        layer = mvt.decode_tile(body)["places"]
        assert layer.features[0].attributes["name"] == "Beta"


def test_extract_places_from_a_synthetic_archive(synthetic: Path) -> None:
    with Archive(synthetic) as archive:
        places = extract_places(archive)
    assert sorted(p.name for p in places) == ["Alpha", "Beta", "Gamma"]
    assert all(p.is_settlement and p.population == 1234 for p in places)
    # Each place must decode back into the tile that carried it.
    for place in places:
        assert (14,) + lonlat_to_tile(place.lon, place.lat, 14) in SYNTHETIC_TILES


# Geo

def test_square_crop_is_ground_square_and_centered() -> None:
    bounds = (8.802795, 48.552069, 9.607544, 49.036067)
    crop = geo.square_crop(bounds)
    width, height = geo.bounds_size_m(crop)
    assert width == pytest.approx(height, rel=1e-6)
    assert (crop[0] + crop[2]) / 2 == pytest.approx((bounds[0] + bounds[2]) / 2)
    assert (crop[1] + crop[3]) / 2 == pytest.approx((bounds[1] + bounds[3]) / 2)
    # The limiting axis is untouched, the other one shrinks.
    assert crop[1] == bounds[1] and crop[3] == bounds[3]
    assert crop[0] > bounds[0] and crop[2] < bounds[2]


# Choosing the name field

def _archive_with_localized_names(tmp_path: Path) -> Path:
    """One place with a name:en and one without, as in real data."""
    layer = pbf.encode_layer("places", [
        (mvt.POINT, pbf.encode_point(100, 200),
         {"name": "Muenchen", "name:en": "Munich", "kind": "locality",
          "kind_detail": "city", "population": 1500000}),
        (mvt.POINT, pbf.encode_point(300, 400),
         {"name": "Augsburg", "kind": "locality",
          "kind_detail": "town", "population": 300000}),
    ])
    z, x, y = 14, 8600, 5640
    corners = [tile_to_lonlat(z, x, y, 0, 0), tile_to_lonlat(z, x, y, 4096, 4096)]
    lons = [c[0] for c in corners]
    lats = [c[1] for c in corners]
    path = tmp_path / "names.pmtiles"
    path.write_bytes(pbf.build_archive(
        {(z, x, y): pbf.encode_tile([layer])},
        metadata={"name": "test", "vector_layers": [
            {"id": "places", "fields": {"name": "String", "name:en": "String"}}]},
        bounds=(min(lons), min(lats), max(lons), max(lats))))
    return path


def test_name_field_selects_the_localized_name(tmp_path: Path) -> None:
    from openttdgen.map.extract import name_fields

    path = _archive_with_localized_names(tmp_path)
    with Archive(path) as archive:
        assert name_fields(archive) == ["name", "name:en"]
        local = {p.name for p in extract_places(archive)}
        english = {p.name for p in extract_places(archive, name_field="name:en")}

    assert local == {"Muenchen", "Augsburg"}
    assert english == {"Munich", "Augsburg"}, \
        "a place with no name:en must keep its local name, not disappear"


def test_an_unknown_name_field_is_refused(tmp_path: Path) -> None:
    """Otherwise a typo falls back everywhere and looks like missing translations."""
    from openttdgen import config
    from openttdgen.cli import check_name_field

    path = _archive_with_localized_names(tmp_path)
    with Archive(path) as archive:
        check_name_field(archive, "name")            # the default is always fine
        check_name_field(archive, "name:en")
        with pytest.raises(config.ConfigError, match="name:eng"):
            check_name_field(archive, "name:eng")
