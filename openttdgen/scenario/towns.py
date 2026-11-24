from __future__ import annotations

import array
import heapq
import math
from collections import deque
from dataclasses import asdict, dataclass, field, fields

from ..map.extract import SETTLEMENT_KINDS, Place
from ..map.masks import MaskSet
from ..map.project import Projection

# OpenTTD's TownSize enum.
TSZ_SMALL, TSZ_MEDIUM, TSZ_LARGE = "small", "medium", "large"

SUBPLACE_PRESETS = {
    "none": frozenset(),
    "suburb": frozenset({"suburb"}),
    "quarter": frozenset({"suburb", "quarter"}),
    "all": frozenset({"suburb", "quarter", "neighbourhood", "borough", "macrohood"}),
}

NO_LABEL = 0xFFFF

# economy.town_min_distance in a stock scenario, read back from PATS.
TOWN_MIN_DISTANCE_TILES = 20

# TownCanBePlacedHere rejects DistanceFromEdge(tile) < 12, and the growth code
# reads around a town center without checking the map bounds.
TOWN_EDGE_MARGIN = 12

DEFAULT_SNAP_RADIUS_M = 1050.0


@dataclass
class Town:
    name: str
    kind: str
    is_city: bool
    size: str
    grid_x: int
    grid_y: int
    tile: int
    lon: float
    lat: float
    population: int
    building_tiles: int = 0
    urban_tiles: int = 0
    merged: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, record: dict) -> Town:
        return cls(**{k: v for k, v in record.items() if k in TOWN_FIELDS})


TOWN_FIELDS = frozenset(f.name for f in fields(Town))


def classify_size(population: int, kind: str) -> str:
    if kind == "city" or population >= 20000:
        return TSZ_LARGE
    if population >= 3000 or kind == "town":
        return TSZ_MEDIUM
    return TSZ_SMALL


def select_places(places: list[Place], subplaces: str = "none") -> list[Place]:
    if subplaces not in SUBPLACE_PRESETS:
        raise ValueError("subplaces must be one of %s" % sorted(SUBPLACE_PRESETS))
    wanted = set(SETTLEMENT_KINDS) | SUBPLACE_PRESETS[subplaces]
    return [p for p in places if p.kind_detail in wanted]


def places_on_the_map(places: list[Place], projection: Projection) -> list[Place]:
    return [p for p in places
            if projection.contains_grid(*projection.lonlat_to_grid(p.lon, p.lat))]


def _clamp_to_margin(x: int, y: int, size_x: int, size_y: int,
                     margin: int = TOWN_EDGE_MARGIN) -> tuple[int, int]:
    return (min(size_x - 1 - margin, max(margin, x)),
            min(size_y - 1 - margin, max(margin, y)))


def _to_town(place: Place, projection: Projection) -> Town:
    gx, gy = projection.lonlat_to_grid(place.lon, place.lat)
    x, y = _clamp_to_margin(int(gx), int(gy), projection.size_x, projection.size_y)
    kind = place.kind_detail or "village"
    return Town(
        name=place.name,
        kind=kind,
        is_city=kind == "city",
        size=classify_size(place.population, kind),
        grid_x=x, grid_y=y,
        tile=y * projection.size_x + x,
        lon=place.lon, lat=place.lat,
        population=place.population,
    )


def merge_close(towns: list[Town], min_distance: float) -> list[Town]:
    ordered = sorted(towns, key=lambda t: (-t.population, t.name))
    kept: list[Town] = []
    for town in ordered:
        host = None
        for candidate in kept:
            dx = town.grid_x - candidate.grid_x
            dy = town.grid_y - candidate.grid_y
            if dx * dx + dy * dy < min_distance * min_distance:
                host = candidate
                break
        if host is None:
            kept.append(town)
        else:
            host.merged.append(town.name)
            host.population += town.population
            host.size = classify_size(host.population, host.kind)
    return kept


def _ring_offsets(radius: int):
    out = []
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            d2 = dx * dx + dy * dy
            if d2 <= radius * radius:
                out.append((d2, dx, dy))
    out.sort()
    return [(dx, dy) for _d2, dx, dy in out]


def snap_to_land(towns: list[Town], masks: MaskSet, projection: Projection,
                 max_radius: int = 40) -> int:
    urban = masks.urban()
    water = masks.water
    offsets = _ring_offsets(max_radius)
    width, height = projection.size_x, projection.size_y
    margin = TOWN_EDGE_MARGIN
    moved = 0

    for town in towns:
        here = town.grid_y * width + town.grid_x
        if urban.data[here] and not water.data[here]:
            continue
        for dx, dy in offsets:
            x = town.grid_x + dx
            y = town.grid_y + dy
            if not (margin <= x < width - margin and margin <= y < height - margin):
                continue
            i = y * width + x
            if urban.data[i] and not water.data[i]:
                town.grid_x, town.grid_y = x, y
                town.tile = i
                town.lon, town.lat = projection.grid_to_lonlat(x + 0.5, y + 0.5)
                moved += 1
                break
    return moved


def keep_off_the_edge(towns: list[Town], projection: Projection,
                      margin: int = TOWN_EDGE_MARGIN) -> int:
    moved = 0
    for town in towns:
        x, y = _clamp_to_margin(town.grid_x, town.grid_y,
                                projection.size_x, projection.size_y, margin)
        if (x, y) == (town.grid_x, town.grid_y) and \
                town.tile == y * projection.size_x + x:
            continue
        town.grid_x, town.grid_y = x, y
        town.tile = y * projection.size_x + x
        town.lon, town.lat = projection.grid_to_lonlat(x + 0.5, y + 0.5)
        moved += 1
    return moved


# A plain Voronoi gives every seed the same reach, so a hamlet inside a city
# claims half the way to the center. Weights scale each seed's reach.
KIND_MIN_POPULATION = {
    "city": 50000, "town": 5000, "village": 500, "hamlet": 100,
    "suburb": 2000, "quarter": 1000, "neighbourhood": 500,
    "borough": 2000, "macrohood": 1000,
}
DEFAULT_MIN_POPULATION = 200

# Reach scales as population ** WEIGHT_EXPONENT. Constant density means 0.5,
# but larger towns are denser, so it is lower. Anything from 0.30 to 0.45 works.
WEIGHT_EXPONENT = 0.40


def town_weight(town: Town, exponent: float = WEIGHT_EXPONENT) -> float:
    floor = KIND_MIN_POPULATION.get(town.kind, DEFAULT_MIN_POPULATION)
    return float(max(town.population, floor)) ** exponent


def _weighted_labels(seeds: list[tuple[int, int]], weights: list[float],
                     width: int, height: int) -> array.array:
    size = width * height
    labels = array.array("H", bytes([0xFF, 0xFF]) * size)
    dist = array.array("d", [math.inf]) * size
    heap: list[tuple[float, int, int]] = []

    for index, (x, y) in enumerate(seeds):
        if 0 <= x < width and 0 <= y < height:
            p = y * width + x
            if 0.0 < dist[p]:
                dist[p] = 0.0
                labels[p] = index
                heapq.heappush(heap, (0.0, p, index))

    root2 = math.sqrt(2.0)
    while heap:
        d, p, label = heapq.heappop(heap)
        if d > dist[p]:
            continue
        step = 1.0 / weights[label]
        x = p % width
        y = p // width
        for dx, dy, cost in ((-1, 0, 1.0), (1, 0, 1.0), (0, -1, 1.0), (0, 1, 1.0),
                             (-1, -1, root2), (1, -1, root2),
                             (-1, 1, root2), (1, 1, root2)):
            nx = x + dx
            ny = y + dy
            if not (0 <= nx < width and 0 <= ny < height):
                continue
            q = ny * width + nx
            nd = d + step * cost
            if nd < dist[q]:
                dist[q] = nd
                labels[q] = label
                heapq.heappush(heap, (nd, q, label))
    return labels


def _voronoi_labels(seeds: list[tuple[int, int]], width: int,
                    height: int) -> array.array:
    labels = array.array("H", bytes([0xFF, 0xFF]) * (width * height))
    queue: deque[int] = deque()
    for index, (x, y) in enumerate(seeds):
        if 0 <= x < width and 0 <= y < height:
            p = y * width + x
            if labels[p] == NO_LABEL:
                labels[p] = index
                queue.append(p)
    last_row = (height - 1) * width
    while queue:
        p = queue.popleft()
        label = labels[p]
        x = p % width
        if x > 0 and labels[p - 1] == NO_LABEL:
            labels[p - 1] = label
            queue.append(p - 1)
        if x < width - 1 and labels[p + 1] == NO_LABEL:
            labels[p + 1] = label
            queue.append(p + 1)
        if p >= width and labels[p - width] == NO_LABEL:
            labels[p - width] = label
            queue.append(p - width)
        if p < last_row and labels[p + width] == NO_LABEL:
            labels[p + width] = label
            queue.append(p + width)
    return labels


def _count_by_label(grid, labels: array.array, width: int, factor: int,
                    coarse_width: int, counts: list[int]) -> None:
    data = bytes(grid.data)
    pos = data.find(1)
    while pos != -1:
        x = pos % width
        y = pos // width
        label = labels[(y // factor) * coarse_width + (x // factor)]
        if label != NO_LABEL:
            counts[label] += 1
        pos = data.find(1, pos + 1)


def partition_labels(towns: list[Town], projection: Projection, factor: int = 8,
                     weighted: bool = True,
                     exponent: float = WEIGHT_EXPONENT) -> array.array:
    coarse_width = (projection.size_x + factor - 1) // factor
    coarse_height = (projection.size_y + factor - 1) // factor
    seeds = [(t.grid_x // factor, t.grid_y // factor) for t in towns]
    if weighted:
        return _weighted_labels(seeds, [town_weight(t, exponent) for t in towns],
                                coarse_width, coarse_height)
    return _voronoi_labels(seeds, coarse_width, coarse_height)


def drop_empty_towns(towns: list[Town], buildings, projection: Projection,
                     factor: int = 8, weighted: bool = True,
                     exponent: float = WEIGHT_EXPONENT,
                     ) -> tuple[list[Town], list[Town]]:
    if not towns:
        return [], []
    width = projection.size_x
    coarse_width = (width + factor - 1) // factor
    labels = partition_labels(towns, projection, factor=factor,
                              weighted=weighted, exponent=exponent)
    counts = [0] * len(towns)
    _count_by_label(buildings, labels, width, factor, coarse_width, counts)
    kept = [t for t, n in zip(towns, counts, strict=True) if n]
    empty = [t for t, n in zip(towns, counts, strict=True) if not n]
    return kept, empty


def assign_areas(towns: list[Town], masks: MaskSet, projection: Projection,
                 factor: int = 8, weighted: bool = True,
                 exponent: float = WEIGHT_EXPONENT) -> array.array:
    if not towns:
        return array.array("H")
    if len(towns) >= NO_LABEL:
        raise ValueError("too many towns for a 16-bit label grid")

    width = projection.size_x
    coarse_width = (width + factor - 1) // factor
    labels = partition_labels(towns, projection, factor=factor, weighted=weighted,
                              exponent=exponent)

    buildings = [0] * len(towns)
    urban_counts = [0] * len(towns)
    _count_by_label(masks.buildings, labels, width, factor, coarse_width, buildings)
    _count_by_label(masks.urban(), labels, width, factor, coarse_width, urban_counts)

    for town, b, u in zip(towns, buildings, urban_counts, strict=True):
        town.building_tiles = b
        town.urban_tiles = u
    return labels


def build_towns(
    places: list[Place],
    projection: Projection,
    masks: MaskSet,
    subplaces: str = "none",
    merge_distance_m: float | None = None,
    snap_radius_m: float = DEFAULT_SNAP_RADIUS_M,
    factor: int = 8,
    weighted: bool = True,
    exponent: float = WEIGHT_EXPONENT,
    min_population: int = 0,
) -> tuple[list[Town], dict]:
    meters_per_tile = projection.meters_per_tile[0]
    # Default to the game's minimum town spacing, so it follows the map scale.
    if merge_distance_m is None:
        merge_distance_m = TOWN_MIN_DISTANCE_TILES * meters_per_tile
    selected = select_places(places, subplaces)
    on_map = places_on_the_map(selected, projection)
    off_map = len(selected) - len(on_map)
    towns = [_to_town(p, projection) for p in on_map]

    before = len(towns)
    towns = merge_close(towns, merge_distance_m / meters_per_tile)
    merged_away = before - len(towns)

    dropped = 0
    largest_dropped = 0
    if min_population > 0:
        keep = []
        for town in towns:
            if town.population >= min_population:
                keep.append(town)
            else:
                dropped += 1
                largest_dropped = max(largest_dropped, town.population)
        towns = keep

    moved = snap_to_land(towns, masks, projection,
                         max_radius=int(snap_radius_m / meters_per_tile))
    edge_clamped = keep_off_the_edge(towns, projection)
    assign_areas(towns, masks, projection, factor=factor, weighted=weighted,
                 exponent=exponent)
    towns.sort(key=lambda t: (-t.population, t.name))

    stats = {
        "places_in": len(places),
        "selected": len(selected),
        "off_map": off_map,
        "merged_away": merged_away,
        "min_population": min_population,
        "below_threshold": dropped,
        "largest_dropped": largest_dropped,
        "towns": len(towns),
        "snapped": moved,
        "edge_clamped": edge_clamped,
        "population": sum(t.population for t in towns),
        "building_tiles": sum(t.building_tiles for t in towns),
        "meters_per_tile": meters_per_tile,
        "merge_distance_m": merge_distance_m,
        "bounds": list(projection.bounds),
        "size_x": projection.size_x,
        "size_y": projection.size_y,
        "diagonal": projection.diagonal,
        # So plant-towns can rebuild the same partition the areas came from.
        "factor": factor,
        "weighted": weighted,
    }
    return towns, stats


def summarize(towns: list[Town], stats: dict) -> str:
    lines = [
        "places in        : %d" % stats["places_in"],
        "selected         : %d" % stats["selected"],
        "merged away      : %d" % stats["merged_away"],
    ]
    if stats["off_map"]:
        lines.append("outside the map  : %d (in the bounding box, off the "
                     "diamond)" % stats["off_map"])
    if stats["min_population"]:
        lines.append("below pop %-6d : %d dropped (largest was %d)"
                     % (stats["min_population"], stats["below_threshold"],
                        stats["largest_dropped"]))
    lines += [
        "towns            : %d" % stats["towns"],
        "centers snapped  : %d" % stats["snapped"],
        "held off the edge: %d (%d-tile margin)" % (stats.get("edge_clamped", 0),
                                                    TOWN_EDGE_MARGIN),
        "population       : %d" % stats["population"],
        "building tiles   : %d" % stats["building_tiles"],
    ]
    by_size: dict[str, int] = {}
    for town in towns:
        by_size[town.size] = by_size.get(town.size, 0) + 1
    lines.append("by size          : %s" % by_size)
    lines.append("cities           : %d" % sum(1 for t in towns if t.is_city))
    return "\n".join(lines)