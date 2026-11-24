"""House tile layout.

type  0x30, so MP_HOUSE in bits 4..7 and tropic zone 0
m1    random bits
m2    town index
m3    bit 7 set once the house is complete, else 0
m4    always 0. Vanilla keeps the house id here, this build does not.
m5    construction stage while building, 0 when complete
m6    always 0
m7    always 0
m8    house id
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field

from ..map.masks import MaskSet
from ..map.project import Projection
from ..map.raster import Grid, erode
from ..openttd.savegame import Savegame
from ..openttd.tiles import CLEAR_GRASS, MP_CLEAR, MP_HOUSE, MP_ROAD, OWNER_NONE, TileMap
from ..util.noise import cosmetic
from .roads import ROAD_TILE_DEPOT, ROAD_TILE_KIND
from .towns import NO_LABEL, Town, partition_labels

SINGLE_TILE_HOUSE_IDS = (2, 3, 6, 9, 10, 11, 12, 14, 15, 16,
                         24, 25, 26, 27, 29, 31, 39)
MULTI_TILE_HOUSE_IDS = (20, 21, 22, 23)
HOUSE_IDS_BY_ZONE = (10, 16, 27, 14, 11, 15, 29, 39, 31,
                     12, 9, 3, 26, 24, 6, 25, 2)

HOUSE_WEIGHTS = {
    10: 0.0344, 16: 0.0433, 27: 0.0419, 14: 0.0448, 11: 0.0045,
    15: 0.0523, 29: 0.0478, 39: 0.0583, 31: 0.0433, 12: 0.0239,
    9: 0.0329, 3: 0.0164, 26: 0.1824, 24: 0.1450, 6: 0.1854,
    25: 0.0389, 2: 0.0045,
}

HOUSE_WEIGHT_SCALE = {9: 0.02, 10: 0.02, 11: 0.02, 12: 0.02, 31: 0.1}

# Larger values reduce population.
POPULATION_SHIFT = 2.6
PARK_HOUSE_IDS = (11, 12)
DEFAULT_EMPTY_PROBABILITY = 0.05
DEFAULT_PARK_PROBABILITY = 0.03

CITY_CENTER_SCALE = 4000.0
DEFAULT_LOW_DENSITY_BIAS = 1.4
DEFAULT_JITTER = 0.18
PEAK_PERCENTILE = 0.99
DEFAULT_EROSION = 3
DEFAULT_EROSION_NEIGHBORS = 5

HOUSE_TYPE_BYTE = MP_HOUSE << 4
HOUSE_COMPLETE = 0x80  # m3 bit 7


class HouseError(Exception):
    pass


@dataclass
class HouseResult:
    placed: int
    eroded_away: int
    skipped_void: int
    skipped_water: int
    skipped_unowned: int
    skipped_road: int
    replaced: dict[str, int]
    per_town: list[int]
    skipped_slope: int = 0
    left_empty: int = 0
    parks: int = 0
    by_id: dict[int, int] = field(default_factory=dict)

    def summary(self) -> str:
        lines = ["houses placed    : %d" % self.placed,
                 "eroded away      : %d" % self.eroded_away,
                 "skipped (void)   : %d" % self.skipped_void,
                 "skipped (water)  : %d" % self.skipped_water,
                 "skipped (no town): %d" % self.skipped_unowned,
                 "skipped (road)   : %d" % self.skipped_road,
                 "skipped (slope)  : %d" % self.skipped_slope,
                 "left empty       : %d" % self.left_empty,
                 "parks            : %d" % self.parks,
                 "replaced tiles   : %s" % self.replaced]
        if self.per_town:
            top = sorted(self.per_town, reverse=True)[:5]
            lines.append("largest towns    : %s houses" % top)
        if self.by_id:
            total = sum(self.by_id.values()) or 1
            share = ", ".join(
                "id%d %.1f%%" % (k, 100 * v / total)
                for k, v in sorted(self.by_id.items(), key=lambda kv: -kv[1])[:6])
            lines.append("commonest types  : %s" % share)
        return "\n".join(lines)


TOWN_TILE_TYPES = (MP_HOUSE, MP_ROAD)

# A plain clear tile: owner none, grass at full density, everything else 0.
CLEAR_TYPE_BYTE = MP_CLEAR << 4
CLEAR_M1 = OWNER_NONE
CLEAR_M5 = (CLEAR_GRASS << 2) | 3


def renumber_town_tiles(tiles: TileMap, mapping: dict[int, int]) -> dict[str, int]:
    m2 = tiles.m2
    type_arr = tiles.type
    wipe = tuple(a for a in (tiles.arrays.get(n) for n in
                             ("m2", "m3", "m4", "m6", "m7", "m8"))
                 if a is not None)

    # Only house and road tiles carry an index, and find() hops between them in C.
    kinds =tiles.type_nibbles()
    remapped = cleared = 0
    for kind in TOWN_TILE_TYPES:
        needle = bytes([kind])
        tile = kinds.find(needle)
        while tile >= 0:
            if (kind == MP_ROAD
                    and tiles.m5[tile] & ROAD_TILE_KIND == ROAD_TILE_DEPOT):
                tile = kinds.find(needle, tile + 1)
                continue
            target = mapping.get(m2[tile])
            if target is None:
                # Keep the tropic zone and bridge bits, a bridge may span the tile.
                type_arr[tile] = CLEAR_TYPE_BYTE | (type_arr[tile] & 0x0F)
                tiles.m1[tile] = CLEAR_M1
                tiles.m5[tile] = CLEAR_M5
                for arr in wipe:
                    arr[tile] = 0
                cleared += 1
            elif target != m2[tile]:
                m2[tile] = target
                remapped += 1
            tile = kinds.find(needle, tile + 1)
    return {"tiles_remapped": remapped, "tiles_cleared": cleared}


def clear_town_tiles(savegame: Savegame) -> int:
    return renumber_town_tiles(savegame.map, {})["tiles_cleared"]


def _mix(value: int) -> int:
    value = (value ^ 61) ^ (value >> 16)
    value = (value + (value << 3)) & 0xFFFFFFFF
    value ^= value >> 4
    value = (value * 0x27D4EB2D) & 0xFFFFFFFF
    return value ^ (value >> 15)


def build_zone_table(order=HOUSE_IDS_BY_ZONE, weights=None, scale=None,
                     shift: float = None):
    weights = HOUSE_WEIGHTS if weights is None else weights
    scale = HOUSE_WEIGHT_SCALE if scale is None else scale
    shift = POPULATION_SHIFT if shift is None else shift
    if shift <= 0.0:
        raise HouseError("population shift must be positive")

    last = max(len(order) - 1, 1)
    effective = []
    for rank, house in enumerate(order):
        # -1 at the center end, +1 at the edge.
        along = 2.0 * rank / last - 1.0
        graded = shift ** along
        effective.append(max(weights.get(house, 0.0)
                             * scale.get(house, 1.0) * graded, 0.0))
    total = sum(effective)
    if total <= 0.0:
        raise HouseError("every house type has zero weight")
    bounds: list[float] = []
    running = 0.0
    for value in effective:
        running += value / total
        bounds.append(running)
    bounds[-1] = 1.0
    return bounds, tuple(order)


def pick_house(bounds: list[float], ids: tuple[int, ...], position: float) -> int:
    index = bisect.bisect_left(bounds, position)
    if index >= len(ids):
        index = len(ids) - 1
    return ids[index]


def density_field(buildings: Grid, factor: int) -> tuple[list[int], int, int]:
    width, height = buildings.width, buildings.height
    cw = (width + factor - 1) // factor
    chh = (height + factor - 1) // factor
    counts = [0] * (cw * chh)
    data = bytes(buildings.data)
    pos = data.find(1)
    while pos != -1:
        counts[(pos // width // factor) * cw + (pos % width // factor)] += 1
        pos = data.find(1, pos + 1)

    # A 3x3 box blur, so a single dense block is not taken for a city center.
    blurred = [0] * (cw * chh)
    for cy in range(chh):
        for cx in range(cw):
            total = 0
            for dy in (-1, 0, 1):
                y = cy + dy
                if not 0 <= y < chh:
                    continue
                row = y * cw
                for dx in (-1, 0, 1):
                    x = cx + dx
                    if 0 <= x < cw:
                        total += counts[row + x]
            blurred[cy * cw + cx] = total
    return blurred, cw, chh


def _town_peaks(density: list[int], labels, count: int) -> list[float]:
    buckets: list[list[int]] = [[] for _ in range(count)]
    for cell, value in enumerate(density):
        if value:
            label = labels[cell]
            if label != NO_LABEL and label < count:
                buckets[label].append(value)
    peaks = []
    for values in buckets:
        if not values:
            peaks.append(1.0)
            continue
        values.sort()
        # A high percentile, not the max, so one odd cell cannot set the center.
        peaks.append(float(values[int(PEAK_PERCENTILE * (len(values) - 1))]) or 1.0)
    return peaks


def zone_position(density: float, peak: float, town_scale: float,
                  bias: float = 1.0, jitter: float = 0.0) -> float:
    if peak <= 0.0:
        return 1.0
    position = 1.0 - density / peak
    if position < 0.0:
        position = 0.0
    elif position > 1.0:
        position = 1.0
    if jitter:
        position += jitter
        if position < 0.0:
            position = -position
        elif position > 1.0:
            position = 2.0 - position
        if position < 0.0:
            position = 0.0
        elif position > 1.0:
            position = 1.0
    floor = 1.0 - town_scale
    position = max(position, floor)
    if bias != 1.0:
        position **= 1.0 / bias
    return position


def eroded_buildings(masks: MaskSet, erosion: int = DEFAULT_EROSION,
                     erosion_neighbors: int = DEFAULT_EROSION_NEIGHBORS) -> Grid:
    if erosion <= 0:
        return masks.buildings
    return erode(masks.buildings, erosion, erosion_neighbors)


def place_houses(
    savegame: Savegame,
    towns: list[Town],
    masks: MaskSet,
    projection: Projection,
    factor: int = 8,
    house_ids: tuple[int, ...] | None = None,
    density: float = 1.0,
    labels=None,
    zoned: bool = True,
    bias: float = DEFAULT_LOW_DENSITY_BIAS,
    jitter_amount: float = DEFAULT_JITTER,
    erosion: int = DEFAULT_EROSION,
    empty_probability: float = DEFAULT_EMPTY_PROBABILITY,
    park_probability: float = DEFAULT_PARK_PROBABILITY,
    erosion_neighbors: int = DEFAULT_EROSION_NEIGHBORS,
    buildings: Grid | None = None,
    population_shift: float = POPULATION_SHIFT,
) -> HouseResult:
    if not towns:
        raise HouseError("no towns to own the houses")
    if house_ids is None:
        house_ids = HOUSE_IDS_BY_ZONE if zoned else SINGLE_TILE_HOUSE_IDS
    if not house_ids:
        raise HouseError("no house ids to place")
    zone_bounds, zone_ids = (build_zone_table(house_ids, shift=population_shift) if zoned
                             else ([], ()))

    tiles: TileMap = savegame.map
    if (tiles.size_x, tiles.size_y) != (projection.size_x, projection.size_y):
        raise HouseError(
            "scenario is %dx%d but the masks are %dx%d"
            % (tiles.size_x, tiles.size_y, projection.size_x, projection.size_y))

    if labels is None:
        labels = partition_labels(towns, projection, factor=factor)
    coarse_width = (projection.size_x + factor - 1) // factor

    if buildings is None:
        buildings = eroded_buildings(masks, erosion, erosion_neighbors)
    water: Grid = masks.water
    width = projection.size_x
    last_x = width - 1
    last_y = projection.size_y - 1
    threshold = int(density * 65536)
    if not 0.0 <= empty_probability < 1.0:
        raise HouseError("empty_probability must be in [0, 1)")
    if not 0.0 <= park_probability < 1.0:
        raise HouseError("park_probability must be in [0, 1)")
    empty_cut = int(empty_probability * 65536)
    park_cut = int(park_probability * 65536)

    type_arr = tiles.type
    m1, m2, m3, m4 = tiles.m1, tiles.m2, tiles.m3, tiles.m4
    m5, m6, m7, m8 = tiles.m5, tiles.m6, tiles.m7, tiles.m8
    n_ids = len(house_ids)

    eroded_away = masks.buildings.count_nonzero() - buildings.count_nonzero()
    heights = tiles.height
    placed = void = wet = unowned = on_road = on_slope = 0
    left_empty = parks = 0
    replaced: dict[str, int] = {}
    per_town = [0] * len(towns)
    by_id: dict[int, int] = {}

    scales = [min(1.0, math.sqrt(max(t.building_tiles, 0) / CITY_CENTER_SCALE))
              for t in towns]
    dens_field, dens_width, _dens_height = density_field(buildings, factor)
    peaks = _town_peaks(dens_field, labels, len(towns))

    data = bytes(buildings.data)
    pos = data.find(1)
    while pos != -1:
        tile = pos
        pos = data.find(1, pos + 1)

        x = tile % width
        y = tile // width
        if x >= last_x or y >= last_y or x == 0 or y == 0:
            void += 1
            continue
        if water.data[tile]:
            wet += 1           # no houses in water
            continue
        if (type_arr[tile] >> 4) & 0x0F == MP_ROAD:
            on_road += 1       # no houses on roads
            continue
        corner = heights[tile]
        if (heights[tile + 1] != corner or heights[tile + width] != corner
                or heights[tile + width + 1] != corner):
            on_slope += 1      # houses need flat ground
            continue

        label = labels[(y // factor) * coarse_width + (x // factor)]
        if label == NO_LABEL or label >= len(towns):
            unowned += 1
            continue

        noise = _mix(tile)
        if density < 1.0 and (noise >> 8) % 65536 >= threshold:
            continue

        # A second random stream, independent of the density, type and jitter bits.
        roll = _mix((tile * 2654435761) & 0xFFFFFFFF)
        if empty_cut and (roll & 0xFFFF) < empty_cut:
            left_empty += 1
            continue

        was = (type_arr[tile] >> 4) & 0x0F
        replaced[str(was)] = replaced.get(str(was), 0) + 1

        # Write every field, since trees keep their own data in m2..m5.
        type_arr[tile] = HOUSE_TYPE_BYTE
        m1[tile] = cosmetic(tile, width) & 0xFF
        m2[tile] = label
        m3[tile] = HOUSE_COMPLETE
        m4[tile] = 0
        m5[tile] = 0
        m6[tile] = 0
        m7[tile] = 0
        if park_cut and ((roll >> 16) & 0xFFFF) < park_cut:
            # Parks are placed on purpose, the zone weights leave them near zero.
            house = PARK_HOUSE_IDS[(roll >> 8) % len(PARK_HOUSE_IDS)]
            parks += 1
        elif zoned:
            cell = (y // factor) * dens_width + (x // factor)
            # Jitter, so zone edges are ragged instead of clean contours.
            jitter = (((noise >> 24) & 0xFF) / 255.0 - 0.5) * jitter_amount
            zpos = zone_position(dens_field[cell], peaks[label], scales[label],
                                 bias=bias, jitter=jitter)
            house = pick_house(zone_bounds, zone_ids, zpos)
        else:
            house = house_ids[(noise >> 16) % n_ids]
        m8[tile] = house
        by_id[house] = by_id.get(house, 0) + 1

        per_town[label] += 1
        placed += 1

    return HouseResult(placed=placed, eroded_away=eroded_away,
                       skipped_void=void, skipped_water=wet,
                       skipped_unowned=unowned, skipped_road=on_road,
                       skipped_slope=on_slope, left_empty=left_empty,
                       parks=parks,
                       replaced=replaced,
                       per_town=per_town, by_id=dict(sorted(by_id.items())))


def house_ids_in(savegame: Savegame) -> dict[int, int]:
    tiles = savegame.map
    counts: dict[int, int] = {}
    for tile in range(tiles.num_tiles):
        if (tiles.type[tile] >> 4) & 0x0F == MP_HOUSE:
            key = tiles.m8[tile]
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))