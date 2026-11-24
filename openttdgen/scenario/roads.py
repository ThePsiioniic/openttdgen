from __future__ import annotations

from dataclasses import dataclass

from ..map.masks import MaskSet
from ..map.project import Projection
from ..map.raster import Grid, count_blocks, small_clusters, thin_blocks
from ..openttd.savegame import Savegame
from ..openttd.tiles import (
    MP_HOUSE,
    MP_ROAD,
    MP_VOID,
    SLOPE_E,
    SLOPE_N,
    SLOPE_S,
    SLOPE_W,
    TileMap,
    tile_slope,
)
from .terrain import enforce_slope_limit, flatten_tiles, neighborhood
from .towns import NO_LABEL, Town, partition_labels

ROAD_TYPE_BYTE = MP_ROAD << 4
OWNER_TOWN = 15
ROAD_M3 = 0xF0
ROAD_M8 = 4032

# m5 road pieces by tile direction: OpenTTD ROAD_NW, SW, SE, NE.
ROAD_MINUS_Y = 1
ROAD_PLUS_X = 2
ROAD_PLUS_Y = 4
ROAD_MINUS_X = 8

# The two straight shapes. Anything else is a curve or a junction.
ROAD_Y_BITS = ROAD_MINUS_Y | ROAD_PLUS_Y     # 5
ROAD_X_BITS = ROAD_MINUS_X | ROAD_PLUS_X     # 10

# m5 bits 6..7 hold plain road, level crossing or depot.
ROAD_TILE_KIND = 0xC0
ROAD_TILE_NORMAL = 0x00
ROAD_TILE_DEPOT = 0x80

# m6 bits 3..5 hold the roadside.
ROADSIDE_GRASS = 1 << 3
ROADSIDE_PAVED = 2 << 3
ROADSIDE_LIGHTS = 3 << 3

# House neighbors needed for pavement, then for street lights.
PAVED_AT = 2
LIGHTS_AT = 5

# Which road shapes a slope accepts. A curve or junction on an incline gets an
# inclined foundation from GetRoadFoundation, and GetHighestSlopeCorner then
# hits NOT_REACHED and crashes.

# One corner raised. Only these slopes get an inclined foundation.
SLOPE_ONE_CORNER = frozenset({SLOPE_W, SLOPE_S, SLOPE_E, SLOPE_N})

# The four inclines and the axis a road may run along on each.
SLOPE_INCLINES = {
    SLOPE_S | SLOPE_W: ROAD_X_BITS,    # 3
    SLOPE_S | SLOPE_E: ROAD_Y_BITS,    # 6
    SLOPE_N | SLOPE_W: ROAD_Y_BITS,    # 9
    SLOPE_N | SLOPE_E: ROAD_X_BITS,    # 12
}

# _invalid_tileh_slopes_road[0]: bits that stop a tile from counting as leveled.
NOT_LEVELED = (
    0,                              # flat
    ROAD_MINUS_X | ROAD_PLUS_Y,     # W
    ROAD_MINUS_X | ROAD_MINUS_Y,    # S
    ROAD_MINUS_X,                   # SW
    ROAD_MINUS_Y | ROAD_PLUS_X,     # E
    0,                              # EW
    ROAD_MINUS_Y,                   # SE
    0,                              # WSE
    ROAD_PLUS_Y | ROAD_PLUS_X,      # N
    ROAD_PLUS_Y,                    # NW
    0,                              # NS
    0,                              # NWS
    ROAD_PLUS_X,                    # NE
    0,                              # ENW
    0,                              # SEN
)

# _invalid_tileh_slopes_road[1]: bits that stop a foundation-free straight.
# ROAD_ALL_BITS means no straight fits that slope.
ROAD_ALL_BITS = 15
NOT_STRAIGHT = (
    0, 0, 0, ROAD_Y_BITS, 0, ROAD_ALL_BITS, ROAD_X_BITS, ROAD_ALL_BITS,
    0, ROAD_X_BITS, ROAD_ALL_BITS, ROAD_ALL_BITS, ROAD_Y_BITS,
    ROAD_ALL_BITS, ROAD_ALL_BITS,
)


FOUNDATION_NONE, FOUNDATION_LEVELED, FOUNDATION_INCLINED = 0, 1, 2
STRAIGHT_BITS = (ROAD_X_BITS, ROAD_Y_BITS)
SINGLE_BITS = (ROAD_MINUS_Y, ROAD_PLUS_X, ROAD_PLUS_Y, ROAD_MINUS_X)

OPPOSITE_CORNER = {SLOPE_W: SLOPE_E, SLOPE_E: SLOPE_W,
                   SLOPE_S: SLOPE_N, SLOPE_N: SLOPE_S}


def normalize_slope(slope: int) -> int:
    if slope > ROAD_ALL_BITS:
        low = ROAD_ALL_BITS & ~slope
        return OPPOSITE_CORNER.get(low, slope & ROAD_ALL_BITS)
    return slope


def road_foundation(slope: int, bits: int) -> int:
    if slope == 0 or bits == 0:
        return FOUNDATION_NONE
    slope = normalize_slope(slope)
    if NOT_LEVELED[slope] & bits == 0:
        return FOUNDATION_LEVELED
    if slope not in SLOPE_ONE_CORNER and NOT_STRAIGHT[slope] & bits == 0:
        return FOUNDATION_NONE
    return FOUNDATION_INCLINED


def road_shape_misdraws(slope: int, bits: int) -> bool:
    return (bits not in STRAIGHT_BITS
            and road_foundation(slope, bits) == FOUNDATION_INCLINED)


def straight_for(slope: int) -> int:
    return SLOPE_INCLINES.get(normalize_slope(slope), ROAD_X_BITS)


def safe_road_bits(slope: int, bits: int) -> int:
    if not road_shape_misdraws(slope, bits):
        return bits
    kept = bits & ~NOT_LEVELED[normalize_slope(slope)]
    if kept:
        return kept
    if normalize_slope(slope) in SLOPE_INCLINES:
        return straight_for(slope)
    if bits & ROAD_X_BITS and not bits & ROAD_Y_BITS:
        return ROAD_X_BITS
    return ROAD_Y_BITS


class RoadError(Exception):
    pass


@dataclass
class RoadResult:
    placed: int
    skipped_house: int
    skipped_water: int
    skipped_void: int
    skipped_unowned: int
    dead_ends: int
    isolated: int
    thinned_away: int
    blocks_left: int
    cleaned: int
    cluster_min: int

    def summary(self) -> str:
        return "\n".join([
            "roads placed     : %d" % self.placed,
            "skipped (house)  : %d" % self.skipped_house,
            "skipped (water)  : %d" % self.skipped_water,
            "skipped (void)   : %d" % self.skipped_void,
            "skipped (no town): %d" % self.skipped_unowned,
            "cleaned away     : %d tiles in runs under %d"
            % (self.cleaned, self.cluster_min),
            "dead ends        : %d" % self.dead_ends,
            "isolated tiles   : %d" % self.isolated,
            "thinned away     : %d (2x2 blocks left: %d)"
            % (self.thinned_away, self.blocks_left),
        ])


def curved_road_tiles(savegame, size_x: int, size_y: int) -> list[tuple[int, int]]:
    tiles = savegame.map
    type_arr = tiles.type
    bits = tiles.m5
    out = []
    for y in range(size_y - 1):
        row = y * size_x
        for x in range(size_x - 1):
            tile = row + x
            if (type_arr[tile] >> 4) & 0x0F != MP_ROAD:
                continue
            shape = bits[tile]
            if shape not in (ROAD_X_BITS, ROAD_Y_BITS):
                out.append((tile, shape))
    return out


def awkward_road_tiles(levels: list[int], candidates, size_x: int) -> list[int]:
    out = []
    for tile, bits in candidates:
        if road_shape_misdraws(tile_slope(levels, tile, size_x), bits):
            out.append(tile)
    return out


def blocked_corners(water_tiles, size_x: int, size_y: int) -> bytearray:
    blocked = bytearray(size_x * size_y)
    last_x, last_y = size_x - 1, size_y - 1
    for x in range(size_x):
        blocked[x] = 1
        blocked[last_y * size_x + x] = 1
    for y in range(size_y):
        blocked[y * size_x] = 1
        blocked[y * size_x + last_x] = 1
    for tile in water_tiles:
        blocked[tile] = 1
        blocked[tile + 1] = 1
        blocked[tile + size_x] = 1
        blocked[tile + size_x + 1] = 1
    return blocked


def _corner_moves(corners):
    n, w, e, s = corners
    singles = [{c: -1} for c in corners] + [{c: 1} for c in corners]
    pairs = []
    for sign in (-1, 1):
        for a, b in ((n, w), (n, e), (w, s), (e, s), (n, s), (w, e)):
            pairs.append({a: sign, b: sign})
    for a, b in ((n, w), (n, e), (w, s), (e, s), (n, s), (w, e)):
        pairs.append({a: 1, b: -1})
        pairs.append({a: -1, b: 1})
    return singles + pairs


def _slope_with(levels, tile, size_x, new):
    n = new.get(tile, levels[tile])
    w = new.get(tile + 1, levels[tile + 1])
    e = new.get(tile + size_x, levels[tile + size_x])
    s = new.get(tile + size_x + 1, levels[tile + size_x + 1])
    lowest = min(n, w, e, s)
    slope = 0
    for height, bit in ((n, SLOPE_N), (e, SLOPE_E), (s, SLOPE_S), (w, SLOPE_W)):
        rise = height - lowest
        if rise:
            slope += ((rise - 1) << 4) + bit
    return slope


def move_corners(levels: list[int], tile: int, bits: int, size_x: int,
                 shapes: dict, blocked=None, max_step: int = 1):
    total = len(levels)
    corners = (tile, tile + 1, tile + size_x, tile + size_x + 1)
    if corners[-1] >= total:
        return None
    around = (1, -1, size_x, -size_x, size_x + 1, size_x - 1, -size_x + 1, -size_x - 1)

    for move in _corner_moves(corners):
        if blocked is not None and any(blocked[c] for c in move):
            continue
        new = {c: levels[c] + d for c, d in move.items()}
        if any(h < 0 or h > 255 for h in new.values()):
            continue
        ok = True
        for c, h in new.items():
            x = c % size_x
            for step in around:
                other = c + step
                if other < 0 or other >= total or abs(other % size_x - x) > 1:
                    continue
                if abs(h - new.get(other, levels[other])) > max_step:
                    ok = False
                    break
            if not ok:
                break
        if not ok:
            continue
        if road_shape_misdraws(_slope_with(levels, tile, size_x, new), bits):
            continue
        for c in new:
            x = c % size_x
            for other in (c, c - 1, c - size_x, c - size_x - 1):
                if other == tile or other < 0 or other not in shapes:
                    continue
                if other + size_x + 1 >= total:
                    continue
                if (other % size_x) - x not in (0, -1):
                    continue
                other_bits = shapes[other]
                before = road_shape_misdraws(tile_slope(levels, other, size_x), other_bits)
                after = road_shape_misdraws(_slope_with(levels, other, size_x, new), other_bits)
                if after and not before:
                    ok = False
                    break
            if not ok:
                break
        if not ok:
            continue
        for c, h in new.items():
            levels[c] = h
        return set(new)
    return None


def level_awkward_roads(savegame, levels: list[int], size_x: int, size_y: int,
                        rounds: int = 40, progress=None, blocked=None) -> dict:
    candidates = curved_road_tiles(savegame, size_x, size_y)
    shapes = dict(candidates)
    leveled = moved_tiles = flattened_tiles = 0
    stats = {"visited": 0, "rounds": 0}
    for index in range(rounds):
        awkward = awkward_road_tiles(levels, candidates, size_x)
        if not awkward:
            break
        stubborn = []
        for tile in awkward:
            if move_corners(levels, tile, shapes[tile], size_x, shapes, blocked) is None:
                stubborn.append(tile)
        moved_tiles += len(awkward) - len(stubborn)
        if stubborn:
            flatten_tiles(levels, stubborn, size_x, rounds=1, stats=stats)
            flattened_tiles += len(stubborn)
        leveled += len(awkward)
        seeds = neighborhood(awkward, size_x, len(levels))
        enforce_slope_limit(levels, size_x, seeds=seeds, stats=stats)
        if progress is not None:
            progress({"what": "roads", "round": index + 1,
                      "fixed": len(awkward), "seeds": len(seeds),
                      "visited": stats["visited"]})

    return {"leveled": leveled,
            "moved": moved_tiles,
            "flattened": flattened_tiles,
            "left": len(awkward_road_tiles(levels, candidates, size_x)),
            "visited": stats["visited"]}


MIRROR_BIT = {ROAD_MINUS_Y: ROAD_PLUS_Y, ROAD_PLUS_Y: ROAD_MINUS_Y,
              ROAD_PLUS_X: ROAD_MINUS_X, ROAD_MINUS_X: ROAD_PLUS_X}


def make_roads_safe(savegame, levels: list[int], size_x: int, size_y: int) -> dict:
    tiles = savegame.map
    bits = tiles.m5
    type_arr = tiles.type
    step_of = {ROAD_MINUS_Y: -size_x, ROAD_PLUS_X: 1, ROAD_PLUS_Y: size_x, ROAD_MINUS_X: -1}
    changed = stubs = unlinked = 0
    pending = [tile for tile, _shape in curved_road_tiles(savegame, size_x, size_y)]
    while pending:
        tile = pending.pop()
        shape = bits[tile]
        slope = tile_slope(levels, tile, size_x)
        if not road_shape_misdraws(slope, shape):
            continue
        repaired = safe_road_bits(slope, shape)
        bits[tile] = repaired
        changed += 1
        if repaired in SINGLE_BITS:
            stubs += 1
        for bit in SINGLE_BITS:
            if not (shape & bit) or repaired & bit:
                continue
            other = tile + step_of[bit]
            if other < 0 or other >= tiles.num_tiles:
                continue
            if (type_arr[other] >> 4) & 0x0F != MP_ROAD:
                continue
            if bits[other] & MIRROR_BIT[bit]:
                bits[other] &= ~MIRROR_BIT[bit]
                unlinked += 1
                if bits[other] == 0:
                    bits[other] = straight_for(tile_slope(levels, other, size_x))
                pending.append(other)
    return {"reshaped": changed, "left_as_stubs": stubs, "unlinked": unlinked}


def place_roads(
    savegame: Savegame,
    towns: list[Town],
    masks: MaskSet,
    projection: Projection,
    factor: int = 8,
    labels=None,
    min_cluster: int = 2,
    thin: bool = True,
) -> RoadResult:
    if masks.roads is None:
        raise RoadError("mask set has no roads layer; rebuild the masks")
    if not towns:
        raise RoadError("no towns to own the roads")

    tiles: TileMap = savegame.map
    if (tiles.size_x, tiles.size_y) != (projection.size_x, projection.size_y):
        raise RoadError("scenario is %dx%d but the masks are %dx%d"
                        % (tiles.size_x, tiles.size_y,
                           projection.size_x, projection.size_y))

    if labels is None:
        labels = partition_labels(towns, projection, factor=factor)
    coarse_width = (projection.size_x + factor - 1) // factor

    width = projection.size_x
    last_x, last_y = width - 1, projection.size_y - 1
    type_arr = tiles.type
    water = masks.water
    built = masks.buildings

    # Pass one: pick the road tiles, so pass two sees the full set.
    is_road = bytearray(tiles.num_tiles)
    owner = {}
    skipped_house = skipped_water = skipped_void = skipped_unowned = 0

    network = masks.roads
    thinned_away = 0
    if thin:
        # Parallel streets and staircase corners merge into 2x2 blocks.
        network, thinned_away = thin_blocks(network)

    data = bytes(network.data)
    pos = data.find(1)
    while pos != -1:
        tile = pos
        pos = data.find(1, pos + 1)
        x, y = tile % width, tile // width
        if x == 0 or y == 0 or x >= last_x or y >= last_y:
            skipped_void += 1
            continue
        kind = (type_arr[tile] >> 4) & 0x0F
        if kind == MP_VOID:
            skipped_void += 1
            continue
        if kind == MP_HOUSE:
            skipped_house += 1
            continue
        if water.data[tile]:
            skipped_water += 1
            continue
        label = labels[(y // factor) * coarse_width + (x // factor)]
        if label == NO_LABEL or label >= len(towns):
            skipped_unowned += 1
            continue
        is_road[tile] = 1
        owner[tile] = label

    cleaned = 0
    if min_cluster > 1:
        for tile in small_clusters(Grid(width, projection.size_y, is_road),
                                   min_cluster):
            is_road[tile] = 0
            del owner[tile]
            cleaned += 1

    # Pass two: write the tiles, pointing bits only at other road tiles.
    m1, m2, m3, m4 = tiles.m1, tiles.m2, tiles.m3, tiles.m4
    m5, m6, m7, m8 = tiles.m5, tiles.m6, tiles.m7, tiles.m8
    placed = dead_ends = isolated = 0

    for tile, label in owner.items():
        bits = 0
        if is_road[tile - width]:
            bits |= ROAD_MINUS_Y
        if is_road[tile + 1]:
            bits |= ROAD_PLUS_X
        if is_road[tile + width]:
            bits |= ROAD_PLUS_Y
        if is_road[tile - 1]:
            bits |= ROAD_MINUS_X
        if bits == 0:
            isolated += 1
            # A tile with no road pieces is invalid, so leave a straight stub.
            bits = ROAD_PLUS_X | ROAD_MINUS_X
        elif bits in SINGLE_BITS:
            dead_ends += 1

        # Use the mask, not the map. Houses are placed after roads.
        houses = 0
        for step in (-1, 1, -width, width, -width - 1, -width + 1,
                     width - 1, width + 1):
            if built.data[tile + step]:
                houses += 1

        type_arr[tile] = ROAD_TYPE_BYTE
        m1[tile] = OWNER_TOWN
        m2[tile] = label
        m3[tile] = ROAD_M3
        m4[tile] = 0
        m5[tile] = bits
        m6[tile] = (ROADSIDE_LIGHTS if houses >= LIGHTS_AT
                    else ROADSIDE_PAVED if houses >= PAVED_AT
                    else ROADSIDE_GRASS)
        m7[tile] = 0
        m8[tile] = ROAD_M8
        placed += 1

    return RoadResult(placed=placed, skipped_house=skipped_house,
                      skipped_water=skipped_water, skipped_void=skipped_void,
                      skipped_unowned=skipped_unowned, dead_ends=dead_ends,
                      isolated=isolated, thinned_away=thinned_away,
                      blocks_left=count_blocks(network),
                      cleaned=cleaned, cluster_min=min_cluster)