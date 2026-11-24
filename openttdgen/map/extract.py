from __future__ import annotations

from dataclasses import asdict, dataclass

from ..localization.latin import latinize
from . import mvt
from .geo import Bounds, contains
from .pmtiles import Archive, tile_to_lonlat

# Protomaps puts every settlement in kind=locality, with the OSM place value
# in kind_detail.
SETTLEMENT_KINDS = ("city", "town", "village", "hamlet")
SUBPLACE_KINDS = ("suburb", "quarter", "neighbourhood", "borough", "macrohood")
# place=locality is an uninhabited named spot, and most of the raw layer is this.
NOISE_KINDS = ("locality", "isolated_dwelling", "farm", "allotments")

# The layer also carries name:en, name:de and other languages.
DEFAULT_NAME_FIELD = "name"


@dataclass
class Place:
    name: str
    kind: str | None
    kind_detail: str | None
    population: int
    population_rank: int | None
    min_zoom: float | None
    capital: str | None
    wikidata: str | None
    lon: float
    lat: float

    @property
    def is_settlement(self) -> bool:
        return self.kind_detail in SETTLEMENT_KINDS

    def as_dict(self) -> dict:
        return asdict(self)


def name_fields(archive: Archive) -> list[str]:
    for layer in archive.vector_layers:
        if layer["id"] == "places":
            return sorted(f for f in layer.get("fields", {})
                          if f == "name" or f.startswith("name:"))
    return [DEFAULT_NAME_FIELD]


def _name_of(attrs: dict, field: str) -> str | None:
    return attrs.get(field) or attrs.get(DEFAULT_NAME_FIELD)


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def extract_places(
    archive: Archive,
    zoom: int | None = None,
    bounds: Bounds | None = None,
    name_field: str = DEFAULT_NAME_FIELD,
    latin: bool = False,
) -> list[Place]:
    if zoom is None:
        zoom = archive.header.max_zoom

    if bounds is not None:
        tiles = archive.tiles_in_bounds(zoom, bounds)
    else:
        tiles = archive.iter_tiles(zoom)

    seen: dict[tuple, Place] = {}
    for z, x, y in tiles:
        body = archive.tile(z, x, y)
        if body is None:
            continue
        layers = mvt.decode_tile(body, layers={"places"})
        layer = layers.get("places")
        if layer is None:
            continue
        for feature in layer:
            if feature.type != mvt.POINT:
                continue
            point = feature.first_point()
            if point is None:
                continue
            attrs = feature.attributes
            name = _name_of(attrs, name_field)
            if not name:
                continue
            if latin:
                name = latinize(name)
            lon, lat = tile_to_lonlat(z, x, y, point[0], point[1], layer.extent)
            if bounds is not None and not contains(bounds, lon, lat):
                continue
            key = (name, attrs.get("kind_detail"), round(lon, 6), round(lat, 6))
            population = _as_int(attrs.get("population"))
            existing = seen.get(key)
            if existing is not None and existing.population >= population:
                continue
            seen[key] = Place(
                name=name,
                kind=attrs.get("kind"),
                kind_detail=attrs.get("kind_detail"),
                population=population,
                population_rank=attrs.get("population_rank"),
                min_zoom=attrs.get("min_zoom"),
                capital=attrs.get("capital"),
                wikidata=attrs.get("wikidata"),
                lon=lon,
                lat=lat,
            )

    return sorted(seen.values(), key=lambda p: (-p.population, p.name))