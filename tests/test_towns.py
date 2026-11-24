from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen.map.extract import Place
from openttdgen.map.masks import MaskSet
from openttdgen.map.project import Projection
from openttdgen.map.raster import Grid
from openttdgen.scenario import towns as T

SIZE = 128
BOUNDS = (9.0, 48.5, 9.1, 48.6)


def projection(size: int = SIZE) -> Projection:
    return Projection.for_bounds(BOUNDS, size=size, crop_to_square=False)


def place(name, kind_detail, population, lon, lat) -> Place:
    return Place(name=name, kind="locality", kind_detail=kind_detail,
                 population=population, population_rank=None, min_zoom=None,
                 capital=None, wikidata=None, lon=lon, lat=lat)


def masks_from(proj: Projection, buildings=None, built_up=None, water=None) -> MaskSet:
    def blank() -> Grid:
        return Grid(proj.size_x, proj.size_y)

    return MaskSet(projection=proj,
                   buildings=buildings or blank(), built_up=built_up or blank(),
                   green=blank(), water=water or blank())


def at(proj: Projection, gx: int, gy: int):
    """lon/lat of the center of tile (gx, gy). A corner could land on either side."""
    return proj.grid_to_lonlat(gx + 0.5, gy + 0.5)


# Merging

def test_merge_folds_the_smaller_into_the_larger() -> None:
    proj = projection()
    a = T._to_town(place("Big", "town", 5000, *at(proj, 50, 50)), proj)
    b = T._to_town(place("Small", "hamlet", 300, *at(proj, 52, 50)), proj)
    kept = T.merge_close([a, b], min_distance=10)
    assert len(kept) == 1
    assert kept[0].name == "Big"
    assert kept[0].merged == ["Small"]
    assert kept[0].population == 5300, "populations add: it is one settlement"


# Snapping

def test_snap_moves_a_center_off_water() -> None:
    proj = projection()
    water = Grid(SIZE, SIZE)
    water.fill_rect(45, 45, 55, 55)
    buildings = Grid(SIZE, SIZE)
    buildings.fill_rect(56, 45, 60, 55)
    masks = masks_from(proj, buildings=buildings, water=water)

    town = T._to_town(place("Wet", "village", 500, *at(proj, 50, 50)), proj)
    assert T.snap_to_land([town], masks, proj, max_radius=20) == 1
    assert not water.data[town.tile]
    assert buildings.data[town.tile]


def test_a_center_at_the_edge_is_held_where_the_game_would_place_it() -> None:
    """The game refuses centers within 12 tiles of the edge, and GrowTown reads
    past the bounds.
    """
    proj = projection()
    margin = T.TOWN_EDGE_MARGIN
    corner = T._to_town(place("Rim", "village", 500, *at(proj, 0, 0)), proj)
    assert (corner.grid_x, corner.grid_y) == (margin, margin)
    far = T._to_town(place("Far", "village", 500, *at(proj, SIZE - 1, SIZE - 1)), proj)
    assert (far.grid_x, far.grid_y) == (SIZE - 1 - margin, SIZE - 1 - margin)
    assert far.tile == far.grid_y * SIZE + far.grid_x

    buildings = Grid(SIZE, SIZE)
    buildings.fill_rect(0, 0, 5, 5)                  # the only land is in the margin
    masks = masks_from(proj, buildings=buildings)
    assert T.snap_to_land([corner], masks, proj, max_radius=20) == 0
    assert (corner.grid_x, corner.grid_y) == (margin, margin)


def test_keep_off_the_edge_repairs_an_old_town_list() -> None:
    proj = projection()
    stale = T.Town.from_dict({
        "name": "Rim", "kind": "village", "is_city": False, "size": "small",
        "grid_x": 1, "grid_y": SIZE - 2, "tile": (SIZE - 2) * SIZE + 1,
        "lon": 9.0, "lat": 48.5, "population": 500})
    fine = T._to_town(place("Mid", "town", 5000, *at(proj, 60, 60)), proj)
    assert T.keep_off_the_edge([stale, fine], proj) == 1
    margin = T.TOWN_EDGE_MARGIN
    assert (stale.grid_x, stale.grid_y) == (margin, SIZE - 1 - margin)
    assert stale.tile == stale.grid_y * SIZE + stale.grid_x
    assert proj.lonlat_to_grid(stale.lon, stale.lat) == pytest.approx(
        (margin + 0.5, SIZE - 1 - margin + 0.5), abs=1e-6)
    assert (fine.grid_x, fine.grid_y) == (60, 60)


# Partition


def test_assign_areas_conserves_the_mask() -> None:
    proj = projection()
    buildings = Grid(SIZE, SIZE)
    buildings.fill_rect(10, 10, 30, 30)
    buildings.fill_rect(90, 90, 110, 110)
    masks = masks_from(proj, buildings=buildings)
    towns = [T._to_town(place("A", "town", 9000, *at(proj, 20, 20)), proj),
             T._to_town(place("B", "town", 9000, *at(proj, 100, 100)), proj)]
    T.assign_areas(towns, masks, proj, factor=2)
    assert sum(t.building_tiles for t in towns) == buildings.count_nonzero()
    assert towns[0].building_tiles == 400 and towns[1].building_tiles == 400


def test_weighting_stops_a_hamlet_swallowing_a_city() -> None:
    """A hamlet inside a city keeps a small share, not half the way to its center."""
    proj = projection()
    buildings = Grid(SIZE, SIZE)
    buildings.fill_rect(20, 20, 110, 110)      # one continuous built-up blob
    masks = masks_from(proj, buildings=buildings)

    def run(weighted):
        towns = [T._to_town(place("City", "city", 600000, *at(proj, 40, 64)), proj),
                 T._to_town(place("Hamlet", "hamlet", 200, *at(proj, 90, 64)), proj)]
        T.assign_areas(towns, masks, proj, factor=2, weighted=weighted)
        return {t.name: t.building_tiles for t in towns}

    plain, weighted = run(False), run(True)
    assert plain["Hamlet"] > plain["City"] * 0.5, "unweighted: the hamlet takes a huge share"
    assert weighted["Hamlet"] < plain["Hamlet"] / 3, "weighting must shrink it"
    assert weighted["City"] > weighted["Hamlet"] * 5


# Pruning


def test_drop_empty_towns_hands_the_area_to_the_survivor() -> None:
    """Erosion is what empties a town, so the prune has to see the eroded mask."""
    from openttdgen.map.raster import erode

    proj = projection()
    buildings = Grid(SIZE, SIZE)
    buildings.fill_rect(10, 10, 40, 40)        # a solid core, survives erosion
    buildings.fill_rect(100, 100, 101, 103)    # a fringe, does not
    towns = [T._to_town(place("Core", "town", 9000, *at(proj, 25, 25)), proj),
             T._to_town(place("Fringe", "hamlet", 200, *at(proj, 100, 101)), proj)]

    raw_kept, raw_empty = T.drop_empty_towns(towns, buildings, proj, factor=2)
    assert not raw_empty and len(raw_kept) == 2

    eroded = erode(buildings, 1, 5)
    kept, empty = T.drop_empty_towns(towns, eroded, proj, factor=2)
    assert [t.name for t in kept] == ["Core"]
    assert [t.name for t in empty] == ["Fringe"]

    # Repartitioned without the hamlet, the survivor owns everything left.
    masks = masks_from(proj, buildings=eroded)
    T.assign_areas(kept, masks, proj, factor=2)
    assert kept[0].building_tiles == eroded.count_nonzero()


# Pipeline

def test_build_towns_end_to_end() -> None:
    proj = projection()
    buildings = Grid(SIZE, SIZE)
    buildings.fill_rect(10, 10, 30, 30)
    buildings.fill_rect(90, 90, 110, 110)
    masks = masks_from(proj, buildings=buildings)
    places = [
        place("Alpha", "town", 9000, *at(proj, 20, 20)),
        place("Beta", "village", 900, *at(proj, 100, 100)),
        place("Ghost", "locality", 0, *at(proj, 60, 60)),      # filtered out
        place("Twin", "hamlet", 50, *at(proj, 21, 20)),        # merged into Alpha
    ]
    towns, stats = T.build_towns(places, proj, masks, merge_distance_m=200.0)

    assert stats["places_in"] == 4 and stats["selected"] == 3
    assert stats["merged_away"] == 1 and stats["towns"] == 2
    assert [t.name for t in towns] == ["Alpha", "Beta"]
    assert towns[0].merged == ["Twin"]
    assert sum(t.building_tiles for t in towns) == stats["building_tiles"]


# Diagonal maps

def diagonal_projection(size: int = SIZE) -> Projection:
    return Projection.for_bounds(BOUNDS, size=size, crop_to_square=False,
                                 diagonal=True)


def test_places_outside_the_diamond_are_dropped_not_clamped() -> None:
    """Clamping would line the map's edges with towns that belong elsewhere."""
    proj = diagonal_projection()
    min_lon, min_lat, max_lon, max_lat = proj.bounds
    inside = place("Middle", "town", 9000,
                   (min_lon + max_lon) / 2, (min_lat + max_lat) / 2)
    corners = [place("NW", "town", 500, min_lon, max_lat),
               place("NE", "town", 500, max_lon, max_lat),
               place("SW", "town", 500, min_lon, min_lat),
               place("SE", "town", 500, max_lon, min_lat)]

    kept = T.places_on_the_map([inside] + corners, proj)
    assert [p.name for p in kept] == ["Middle"]

    towns, stats = T.build_towns([inside] + corners, proj, masks_from(proj))
    assert [t.name for t in towns] == ["Middle"]
    assert stats["selected"] == 5 and stats["off_map"] == 4
    assert "outside the map" in T.summarize(towns, stats)


def test_the_town_list_carries_the_diagonal_flag() -> None:
    """plant-towns rebuilds the projection from these stats and nothing else."""
    proj = diagonal_projection()
    center = proj.grid_to_lonlat(SIZE / 2, SIZE / 2)
    _towns, stats = T.build_towns([place("A", "town", 900, *center)],
                                  proj, masks_from(proj))
    assert stats["diagonal"] is True
    rebuilt = Projection(bounds=tuple(stats["bounds"]), size_x=stats["size_x"],
                         size_y=stats["size_y"], diagonal=stats["diagonal"])
    assert rebuilt.lonlat_to_grid(*center) == pytest.approx((SIZE / 2, SIZE / 2))

    _towns, stats = T.build_towns([place("A", "town", 900, *at(projection(), 20, 20))],
                                  projection(), masks_from(projection()))
    assert stats["diagonal"] is False
