"""Local equirectangular geometry, not Web Mercator.

OpenTTD tiles are square on the ground.
"""
from __future__ import annotations

import math

Bounds = tuple[float, float, float, float]  # min_lon, min_lat, max_lon, max_lat


def meters_per_degree(lat: float) -> tuple[float, float]:
    p = math.radians(lat)
    per_lat = (111132.92 - 559.82 * math.cos(2 * p)
               + 1.175 * math.cos(4 * p) - 0.0023 * math.cos(6 * p))
    per_lon = (111412.84 * math.cos(p) - 93.5 * math.cos(3 * p)
               + 0.118 * math.cos(5 * p))
    return per_lon, per_lat


def bounds_size_m(bounds: Bounds) -> tuple[float, float]:
    min_lon, min_lat, max_lon, max_lat = bounds
    per_lon, per_lat = meters_per_degree((min_lat + max_lat) / 2.0)
    return (max_lon - min_lon) * per_lon, (max_lat - min_lat) * per_lat


def square_crop(bounds: Bounds) -> Bounds:
    min_lon, min_lat, max_lon, max_lat = bounds
    center_lon = (min_lon + max_lon) / 2.0
    center_lat = (min_lat + max_lat) / 2.0
    per_lon, per_lat = meters_per_degree(center_lat)
    width_m = (max_lon - min_lon) * per_lon
    height_m = (max_lat - min_lat) * per_lat
    side = min(width_m, height_m)
    half_lon = side / per_lon / 2.0
    half_lat = side / per_lat / 2.0
    return (center_lon - half_lon, center_lat - half_lat,
            center_lon + half_lon, center_lat + half_lat)


def contains(bounds: Bounds, lon: float, lat: float) -> bool:
    min_lon, min_lat, max_lon, max_lat = bounds
    return min_lon <= lon <= max_lon and min_lat <= lat <= max_lat