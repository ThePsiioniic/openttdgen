"""WGS84 to the OpenTTD tile grid and back.

Grid x runs south and y runs east, so mask previews look transposed.
With diagonal, the grid is turned 45 degrees inside the bounds, so north
points straight up.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .geo import Bounds, bounds_size_m, square_crop
from .pmtiles import tile_to_lonlat


@dataclass(frozen=True)
class Projection:
    bounds: Bounds  # normally a ground-square crop
    size_x: int
    size_y: int
    diagonal: bool = False

    @classmethod
    def for_bounds(cls, bounds: Bounds, size: int = 4096,
                   crop_to_square: bool = True,
                   diagonal: bool = False) -> Projection:
        if crop_to_square:
            bounds = square_crop(bounds)
        return cls(bounds=bounds, size_x=size, size_y=size, diagonal=diagonal)

    # Geometry

    @property
    def num_tiles(self) -> int:
        return self.size_x * self.size_y

    @property
    def meters_per_tile(self) -> tuple[float, float]:
        east_west, north_south = bounds_size_m(self.bounds)
        if self.diagonal:
            half_diagonal = math.hypot(east_west, north_south) / 2.0
            return half_diagonal / self.size_x, half_diagonal / self.size_y
        return north_south / self.size_x, east_west / self.size_y

    def lonlat_to_grid(self, lon: float, lat: float) -> tuple[float, float]:
        min_lon, min_lat, max_lon, max_lat = self.bounds
        east = (lon - min_lon) / (max_lon - min_lon)
        south = (max_lat - lat) / (max_lat - min_lat)
        if self.diagonal:
            return (self.size_x * (0.5 + south - east),
                    self.size_y * (south + east - 0.5))
        return south * self.size_x, east * self.size_y

    def grid_to_lonlat(self, gx: float, gy: float) -> tuple[float, float]:
        if self.diagonal:
            difference = 0.5 - gx / self.size_x      # east - south
            total = gy / self.size_y + 0.5           # east + south
            east = (total + difference) / 2.0
            south = (total - difference) / 2.0
        else:
            east = gy / self.size_y
            south = gx / self.size_x
        min_lon, min_lat, max_lon, max_lat = self.bounds
        return (min_lon + east * (max_lon - min_lon),
                max_lat - south * (max_lat - min_lat))

    def contains_grid(self, gx: float, gy: float) -> bool:
        return 0.0 <= gx < self.size_x and 0.0 <= gy < self.size_y

    # Vector tiles

    def mvt_transform(self, z: int, x: int, y: int, extent: int = 4096):
        """Affine map from tile units.

        gx = axx*px + axy*py + bx, gy = ayx*px + ayy*py + by
        """
        lon00, lat00 = tile_to_lonlat(z, x, y, 0, 0, extent)
        lon10, lat10 = tile_to_lonlat(z, x, y, extent, 0, extent)
        lon01, lat01 = tile_to_lonlat(z, x, y, 0, extent, extent)
        gx00, gy00 = self.lonlat_to_grid(lon00, lat00)
        gx10, gy10 = self.lonlat_to_grid(lon10, lat10)
        gx01, gy01 = self.lonlat_to_grid(lon01, lat01)
        return ((gx10 - gx00) / extent, (gx01 - gx00) / extent, gx00,
                (gy10 - gy00) / extent, (gy01 - gy00) / extent, gy00)

    def describe(self) -> str:
        mx, my = self.meters_per_tile
        return ("%dx%d tiles over %.3f x %.3f km -- %.3f m/tile%s"
                % (self.size_x, self.size_y, self.size_y * my / 1000,
                   self.size_x * mx / 1000, mx,
                   " (diagonal, north up)" if self.diagonal else ""))