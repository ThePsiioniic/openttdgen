from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen.map.geo import meters_per_degree, square_crop
from openttdgen.map.pmtiles import tile_to_lonlat
from openttdgen.map.project import Projection

AREA_BOUNDS = (8.802795, 48.552069, 9.607544, 49.036067)
CROP = square_crop(AREA_BOUNDS)


@pytest.fixture
def proj() -> Projection:
    return Projection(bounds=CROP, size_x=4096, size_y=4096)


def test_corners_map_to_the_grid_corners(proj: Projection) -> None:
    min_lon, min_lat, max_lon, max_lat = proj.bounds
    assert proj.lonlat_to_grid(min_lon, max_lat) == pytest.approx((0.0, 0.0))
    assert proj.lonlat_to_grid(max_lon, min_lat) == pytest.approx((4096.0, 4096.0))
    # North-east corner, no southing and full easting.
    assert proj.lonlat_to_grid(max_lon, max_lat) == pytest.approx((0.0, 4096.0))
    assert proj.lonlat_to_grid(min_lon, min_lat) == pytest.approx((4096.0, 0.0))


def test_the_isometric_view_is_not_mirrored(proj: Projection) -> None:
    def screen(dx, dy):
        return (2 * (dy - dx), -(dx + dy))     # (right+, up+)

    lon, lat = 9.2, 48.8
    step = 0.002
    here = proj.lonlat_to_grid(lon, lat)
    moves = {}
    for name, dlon, dlat in (("N", 0, step), ("E", step, 0),
                             ("S", 0, -step), ("W", -step, 0)):
        there = proj.lonlat_to_grid(lon + dlon, lat + dlat)
        moves[name] = screen(there[0] - here[0], there[1] - here[1])

    # atan2(right, up) is already the clockwise angle from straight up
    angle = {d: math.atan2(v[0], v[1]) % (2 * math.pi) for d, v in moves.items()}
    order = sorted(angle, key=lambda d: (angle[d] - angle["N"]) % (2 * math.pi))
    assert order == ["N", "E", "S", "W"], "the map is mirrored on screen"


def test_grid_roundtrip(proj: Projection) -> None:
    for gx, gy in [(0.0, 0.0), (1907.0, 2180.0), (4095.5, 4095.5)]:
        lon, lat = proj.grid_to_lonlat(gx, gy)
        assert proj.lonlat_to_grid(lon, lat) == pytest.approx((gx, gy), abs=1e-6)


# Diagonal maps

SIZE = 2048


@pytest.fixture
def diag() -> Projection:
    return Projection(bounds=CROP, size_x=SIZE, size_y=SIZE, diagonal=True)


def test_the_map_is_the_diamond_inscribed_in_the_bounds(diag: Projection) -> None:
    """The grid corners sit on the middles of the bounding box's sides."""
    min_lon, min_lat, max_lon, max_lat = diag.bounds
    mid_lon = (min_lon + max_lon) / 2.0
    mid_lat = (min_lat + max_lat) / 2.0

    assert diag.lonlat_to_grid(mid_lon, max_lat) == pytest.approx((0.0, 0.0))
    assert diag.lonlat_to_grid(max_lon, mid_lat) == pytest.approx((0.0, SIZE))
    assert diag.lonlat_to_grid(mid_lon, min_lat) == pytest.approx((SIZE, SIZE))
    assert diag.lonlat_to_grid(min_lon, mid_lat) == pytest.approx((SIZE, 0.0))
    assert diag.lonlat_to_grid(mid_lon, mid_lat) == pytest.approx(
        (SIZE / 2, SIZE / 2))


def test_a_diagonal_map_is_still_not_mirrored(diag: Projection) -> None:
    """Rotated, not flipped, so the compass still runs clockwise on screen."""
    def screen(dx, dy):
        return (2 * (dy - dx), -(dx + dy))     # (right+, up+)

    lon, lat = 9.2, 48.8
    step = 0.002
    here = diag.lonlat_to_grid(lon, lat)
    angle = {}
    for name, dlon, dlat in (("N", 0, step), ("E", step, 0),
                             ("S", 0, -step), ("W", -step, 0)):
        there = diag.lonlat_to_grid(lon + dlon, lat + dlat)
        right, up = screen(there[0] - here[0], there[1] - here[1])
        angle[name] = math.atan2(right, up) % (2 * math.pi)

    order = sorted(angle, key=lambda d: (angle[d] - angle["N"]) % (2 * math.pi))
    assert order == ["N", "E", "S", "W"], "the map is mirrored on screen"
    # North sits on the wrap point, so it reads as either 0 or a whisker under 2pi.
    assert min(angle["N"], 2 * math.pi - angle["N"]) == pytest.approx(0.0, abs=1e-9)
    assert angle["E"] == pytest.approx(math.pi / 2, abs=1e-9)


def test_a_diagonal_tile_is_square_and_root_two_finer(diag: Projection) -> None:
    mx, my = diag.meters_per_tile
    assert mx == pytest.approx(my, rel=1e-6)
    upright = Projection(bounds=CROP, size_x=SIZE, size_y=SIZE)
    assert mx == pytest.approx(upright.meters_per_tile[0] / math.sqrt(2), rel=1e-6)

    # The grid axes are perpendicular and equal on the ground, not just in degrees.
    per_lon, per_lat = meters_per_degree((CROP[1] + CROP[3]) / 2.0)

    def ground(gx, gy):
        lon, lat = diag.grid_to_lonlat(gx, gy)
        return lon * per_lon, lat * per_lat

    origin = ground(1000, 1000)
    along_x = [a - b for a, b in zip(ground(1001, 1000), origin, strict=True)]
    along_y = [a - b for a, b in zip(ground(1000, 1001), origin, strict=True)]
    assert math.hypot(*along_x) == pytest.approx(mx, rel=1e-3)
    assert math.hypot(*along_y) == pytest.approx(my, rel=1e-3)
    dot = along_x[0] * along_y[0] + along_x[1] * along_y[1]
    assert dot == pytest.approx(0.0, abs=1e-6 * mx * my)


# The accuracy claim

@pytest.mark.parametrize("z,x,y", [(15, 17219, 11284), (14, 8609, 5642)])
def test_mvt_transform_matches_the_exact_projection(proj: Projection, z, x, y) -> None:
    extent = 4096
    axx, axy, bx, ayx, ayy, by = proj.mvt_transform(z, x, y, extent)
    worst = 0.0
    for px in range(0, extent + 1, 128):
        for py in range(0, extent + 1, 128):
            lon, lat = tile_to_lonlat(z, x, y, px, py, extent)
            exact = proj.lonlat_to_grid(lon, lat)
            approx = (axx * px + axy * py + bx, ayx * px + ayy * py + by)
            worst = max(worst, abs(exact[0] - approx[0]), abs(exact[1] - approx[1]))
    # Well under a hundredth of a 13 m tile.
    assert worst < 0.01, "linear fit drifts by %.4f tiles" % worst
