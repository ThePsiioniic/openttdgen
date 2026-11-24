from __future__ import annotations

from dataclasses import dataclass, field

from ..openttd.chunks import build_table_chunk, decode_record
from ..openttd.savegame import Savegame
from ..openttd.tiles import (
    MP_CLEAR,
    MP_HOUSE,
    MP_INDUSTRY,
    MP_OBJECT,
    MP_ROAD,
    MP_STATION,
    MP_TREES,
    MP_TUNNELBRIDGE,
    OWNER_NONE,
    SLOPE_E,
    SLOPE_N,
    SLOPE_S,
    SLOPE_W,
    TILE_TYPE_NAMES,
    TileMap,
    tile_slope,
)
from .plant import default_record
from .roads import (
    ROAD_M3,
    ROAD_M8,
    ROAD_MINUS_X,
    ROAD_MINUS_Y,
    ROAD_PLUS_X,
    ROAD_PLUS_Y,
    ROAD_TILE_KIND,
    ROAD_TILE_NORMAL,
    ROAD_TYPE_BYTE,
    ROADSIDE_GRASS,
    road_shape_misdraws,
)

HEAD_TYPE_BYTE = MP_TUNNELBRIDGE << 4
HEAD_M1 = OWNER_NONE
HEAD_M3 = 0xF0
HEAD_M4 = 8
HEAD_M7 = 16
HEAD_M8 = 4032

IS_BRIDGE = 0x80
TRANSPORT_ROAD = 1

# m6 bits 3..5 on a road tile.
ROADSIDE_MASK = 0x38

DIAGDIR_NE, DIAGDIR_SE, DIAGDIR_SW, DIAGDIR_NW = 0, 1, 2, 3

# Type byte bits 2..3 on the tiles a bridge passes over.
BRIDGE_ABOVE = 0x0C
AXIS_X, AXIS_Y = 1, 2

TUNNEL_CHUNK = b"TUNN"

MIN_SPAN = 3
FALLBACK_MAX_SPAN = 99
FALLBACK_MAX_HEIGHT = 30
DEFAULT_BRIDGE_TYPE = 5
KNOWN_BRIDGE_TYPES = tuple(range(9))

HEAD_GROUND = (MP_CLEAR, MP_TREES, MP_ROAD)
UNDER_FORBIDDEN = (MP_TUNNELBRIDGE, MP_HOUSE, MP_STATION, MP_INDUSTRY, MP_OBJECT)

# Which road piece points from a tile toward its neighbor, by step.
ROAD_BIT = {(1, 0): ROAD_PLUS_X, (-1, 0): ROAD_MINUS_X,
            (0, 1): ROAD_PLUS_Y, (0, -1): ROAD_MINUS_Y}


class BridgeError(Exception):
    pass


@dataclass
class BridgePlan:
    head_a: int
    head_b: int
    axis: int
    step: int
    dir_a: int
    dir_b: int
    span: int
    deck: int
    middles: list[int] = field(default_factory=list)


@dataclass
class BridgeResult:
    span: int
    axis: int
    bridge_type: int
    deck: int
    head_a: tuple[int, int]
    head_b: tuple[int, int]
    marked: int
    roads_linked: int


def _setting(savegame: Savegame, name: str, fallback: int) -> int:
    chunk = savegame.get("PATS")
    fields = chunk.table_header() if chunk is not None else None
    if fields is None:
        return fallback
    for block in chunk.blocks():
        if block.is_header:
            continue
        value = decode_record(fields, block.data).get(name)
        return fallback if value is None else int(value)
    return fallback


def max_bridge_length(savegame: Savegame) -> int:
    return _setting(savegame, "construction.max_bridge_length", 0) or FALLBACK_MAX_SPAN


def bridge_limits(savegame: Savegame) -> dict:
    # The scenario settings plan_bridge checks against.
    return {"max_span": max_bridge_length(savegame),
            "max_height": (_setting(savegame, "construction.max_bridge_height", 0)
                           or FALLBACK_MAX_HEIGHT),
            "foundations": bool(_setting(savegame, "construction.build_on_slopes", 1))}


def deck_height(tiles: TileMap, tile: int) -> int:
    h, sx = tiles.height, tiles.size_x
    return max(h[tile], h[tile + 1], h[tile + sx], h[tile + sx + 1])


def _slope(tiles: TileMap, tile: int) -> int:
    return tile_slope(tiles.height, tile, tiles.size_x)


# Head slope by (axis, span direction). A ramp falls away toward its span and
# a tunnel mouth climbs into the hill, so the two tables are complements.
BRIDGE_RAMP = {(AXIS_X, 1): 12, (AXIS_X, -1): 3, (AXIS_Y, 1): 9, (AXIS_Y, -1): 6}
TUNNEL_MOUTH = {(AXIS_X, 1): 3, (AXIS_X, -1): 12, (AXIS_Y, 1): 6, (AXIS_Y, -1): 9}

# One corner raised on the edge away from the span. The game turns it into the
# ramp incline with a foundation.
AWAY_CORNERS = {(AXIS_X, 1): (SLOPE_N, SLOPE_E), (AXIS_X, -1): (SLOPE_S, SLOPE_W),
                (AXIS_Y, 1): (SLOPE_N, SLOPE_W), (AXIS_Y, -1): (SLOPE_S, SLOPE_E)}
ONE_CORNER = (SLOPE_W, SLOPE_S, SLOPE_E, SLOPE_N)
AXIS_INCLINES = {AXIS_X: (3, 12), AXIS_Y: (6, 9)}
STEEP = 16


def ramp_level(tiles: TileMap, tile: int, axis: int, toward: int,
               foundations: bool = True) -> tuple[int | None, str | None]:
    # The height the game compares between two ramps: the lowest corner, one
    # more on a leveling foundation. The deck is a level above it. Returns
    # None and the reason when no ramp fits the slope.
    h, sx = tiles.height, tiles.size_x
    low = min(h[tile], h[tile + 1], h[tile + sx], h[tile + sx + 1])
    slope = _slope(tiles, tile)
    want = BRIDGE_RAMP[(axis, toward)]
    if slope in (0, want):
        return low, None
    x, y = tile % sx, tile // sx
    if slope in AXIS_INCLINES[axis]:
        return None, ("(%d,%d) has slope %d, rising toward the span; a ramp "
                      "needs slope %d or a foundation" % (x, y, slope, want))
    if not foundations:
        return None, ("(%d,%d) has slope %d; without building on slopes a ramp "
                      "needs flat ground or slope %d" % (x, y, slope, want))
    if slope >= STEEP:
        return None, "(%d,%d) is too steep for a ramp" % (x, y)
    if slope in ONE_CORNER:
        if slope in AWAY_CORNERS[(axis, toward)]:
            return low, None
        return None, ("(%d,%d) has its raised corner toward the span, so its "
                      "foundation would tilt the wrong way" % (x, y))
    return low + 1, None


def _missing_link(tiles: TileMap, head: int, away: int) -> tuple[int, int] | None:
    neighbor = head + away
    if not 0 <= neighbor < tiles.num_tiles:
        return None
    if tiles.tile_type(neighbor) != MP_ROAD:
        return None
    if tiles.m5[neighbor] & ROAD_TILE_KIND != ROAD_TILE_NORMAL:
        return None
    step = -away
    bit = ROAD_BIT[(step, 0) if abs(step) == 1 else (0, step // tiles.size_x)]
    if tiles.m5[neighbor] & bit:
        return None
    return neighbor, bit


def _link_problem(tiles: TileMap, head: int, away: int) -> str | None:
    missing = _missing_link(tiles, head, away)
    if missing is None:
        return None
    neighbor, bit = missing
    slope = _slope(tiles, neighbor)
    if road_shape_misdraws(slope, tiles.m5[neighbor] | bit):
        return ("joining the road at (%d,%d) would make a curve or junction on "
                "slope %d, which OpenTTD cannot draw"
                % (neighbor % tiles.size_x, neighbor // tiles.size_x, slope))
    return None


def _link_roads(tiles: TileMap, head: int, away: int) -> int:
    """Point the road behind a ramp or mouth at it, so the network connects."""
    missing = _missing_link(tiles, head, away)
    if missing is None:
        return 0
    neighbor, bit = missing
    tiles.m5[neighbor] |= bit
    return 1


def _ends(tiles: TileMap, x0: int, y0: int, x1: int, y1: int, what: str,
          max_span: int):
    if (x0, y0) == (x1, y1):
        raise BridgeError("the two ends are the same tile")
    if x0 != x1 and y0 != y1:
        raise BridgeError("a %s must run along one axis: (%d,%d) and (%d,%d) "
                          "share neither x nor y" % (what, x0, y0, x1, y1))
    for x, y in ((x0, y0), (x1, y1)):
        if not (0 <= x < tiles.size_x - 1 and 0 <= y < tiles.size_y - 1):
            raise BridgeError("tile (%d,%d) is outside the buildable map" % (x, y))

    a, b = sorted(((x0, y0), (x1, y1)))
    if y0 == y1:
        axis, step, span = AXIS_X, 1, b[0] - a[0] + 1
    else:
        axis, step, span = AXIS_Y, tiles.size_x, b[1] - a[1] + 1
    problems = []
    if span < MIN_SPAN:
        problems.append("span %d is shorter than the %d tiles a %s needs"
                        % (span, MIN_SPAN, what))
    if span > max_span:
        problems.append("span %d is longer than the %d the scenario allows"
                        % (span, max_span))
    return problems, axis, step, a, b, span


def plan_bridge(tiles: TileMap, x0: int, y0: int, x1: int, y1: int,
                max_span: int = FALLBACK_MAX_SPAN,
                link_roads: bool = True, foundations: bool = True,
                max_height: int = FALLBACK_MAX_HEIGHT) -> tuple[list[str], BridgePlan | None]:
    try:
        problems, axis, step, a, b, span = _ends(tiles, x0, y0, x1, y1, "bridge", max_span)
    except BridgeError as exc:
        return [str(exc)], None
    head_a, head_b = tiles.index(*a), tiles.index(*b)
    dir_a, dir_b = (DIAGDIR_SW, DIAGDIR_NE) if axis == AXIS_X else (DIAGDIR_SE, DIAGDIR_NW)

    level = None
    for tile, (x, y), toward in ((head_a, a, step), (head_b, b, -step)):
        kind = tiles.tile_type(tile)
        if kind not in HEAD_GROUND:
            problems.append("(%d,%d) is %s; a ramp needs clear, trees or road"
                            % (x, y, TILE_TYPE_NAMES.get(kind, kind)))
            continue
        if tiles.type[tile] & BRIDGE_ABOVE:
            problems.append("(%d,%d) has a bridge over it; a ramp cannot sit "
                            "under another bridge" % (x, y))
        here, problem = ramp_level(tiles, tile, axis, 1 if toward > 0 else -1,
                                   foundations=foundations)
        if problem:
            problems.append(problem)
            continue
        if level is None:
            level = here
        elif here != level:
            problems.append("the two ramps are at different levels, %d and %d"
                            % (level, here))

    middles = list(range(head_a + step, head_b, step))
    if level is not None:
        h, sx = tiles.height, tiles.size_x
        for tile in middles:
            x, y = tile % sx, tile // sx
            kind = tiles.tile_type(tile)
            if kind in UNDER_FORBIDDEN:
                problems.append("(%d,%d) is %s and cannot sit under a bridge"
                                % (x, y, TILE_TYPE_NAMES.get(kind, kind)))
            if tiles.type[tile] & BRIDGE_ABOVE:
                problems.append("(%d,%d) already has a bridge over it" % (x, y))
            if deck_height(tiles, tile) > level:
                problems.append("the ground at (%d,%d) rises above the deck"
                                % (x, y))
            low = min(h[tile], h[tile + 1], h[tile + sx], h[tile + sx + 1])
            if level >= low + max_height:
                problems.append("the deck would stand more than %d levels above "
                                "(%d,%d)" % (max_height, x, y))
    if link_roads:
        for head, away in ((head_a, -step), (head_b, step)):
            problem = _link_problem(tiles, head, away)
            if problem:
                problems.append(problem)
    if problems:
        return problems, None
    return [], BridgePlan(head_a=head_a, head_b=head_b, axis=axis, step=step,
                          dir_a=dir_a, dir_b=dir_b, span=span, deck=level + 1,
                          middles=middles)


def build_bridge(savegame: Savegame, x0: int, y0: int, x1: int, y1: int,
                 bridge_type: int = DEFAULT_BRIDGE_TYPE,
                 link_roads: bool = True) -> BridgeResult:
    tiles = savegame.map
    if bridge_type not in KNOWN_BRIDGE_TYPES:
        raise BridgeError("bridge type %d is outside the %d..%d seen in a real "
                          "scenario" % (bridge_type, KNOWN_BRIDGE_TYPES[0],
                                        KNOWN_BRIDGE_TYPES[-1]))
    problems, plan = plan_bridge(tiles, x0, y0, x1, y1, link_roads=link_roads,
                                 **bridge_limits(savegame))
    if plan is None:
        raise BridgeError("; ".join(problems))

    for tile, direction in ((plan.head_a, plan.dir_a), (plan.head_b, plan.dir_b)):
        tropic = tiles.type[tile] & 0x03
        tiles.type[tile] = HEAD_TYPE_BYTE | tropic
        tiles.m1[tile] = HEAD_M1
        tiles.m2[tile] = 0
        tiles.m3[tile] = HEAD_M3
        tiles.m4[tile] = HEAD_M4
        tiles.m5[tile] = IS_BRIDGE | (TRANSPORT_ROAD << 2) | direction
        tiles.m6[tile] = bridge_type << 2
        tiles.m7[tile] = HEAD_M7
        tiles.m8[tile] = HEAD_M8

    for tile in plan.middles:
        # OpenTTD clears trees under a new bridge; left there they draw wrong.
        if tiles.tile_type(tile) == MP_TREES:
            tiles.make_clear(tile)
        tiles.type[tile] = (tiles.type[tile] & ~BRIDGE_ABOVE) | (plan.axis << 2)

    linked = 0
    if link_roads:
        linked = (_link_roads(tiles, plan.head_a, -plan.step)
                  + _link_roads(tiles, plan.head_b, plan.step))

    return BridgeResult(
        span=plan.span, axis=plan.axis, bridge_type=bridge_type, deck=plan.deck,
        head_a=(plan.head_a % tiles.size_x, plan.head_a // tiles.size_x),
        head_b=(plan.head_b % tiles.size_x, plan.head_b // tiles.size_x),
        marked=len(plan.middles), roads_linked=linked)


@dataclass
class RemovedBridge:
    head_a: tuple[int, int]
    head_b: tuple[int, int]
    span: int
    roads_left: int


def _span_step(size_x: int, direction: int) -> int:
    return {DIAGDIR_NE: -1, DIAGDIR_SE: size_x, DIAGDIR_SW: 1, DIAGDIR_NW: -size_x}[direction]


def _unramp(tiles: TileMap, head: int, out: int) -> int:
    # A ramp the road behind still points at becomes the dead end it replaced.
    # Any other ramp becomes grass.
    n = tiles.size_x
    toward = (out, 0) if abs(out) == 1 else (0, out // n)
    behind = head + out
    if (tiles.tile_type(behind) == MP_ROAD
            and tiles.m5[behind] & ROAD_TILE_KIND == ROAD_TILE_NORMAL
            and tiles.m5[behind] & ROAD_BIT[(-toward[0], -toward[1])]):
        tiles.type[head] = ROAD_TYPE_BYTE | (tiles.type[head] & 0x03)
        tiles.m1[head] = tiles.m1[behind]
        tiles.m2[head] = tiles.m2[behind]
        tiles.m3[head] = ROAD_M3
        tiles.m4[head] = 0
        tiles.m5[head] = ROAD_BIT[toward]
        tiles.m6[head] = tiles.m6[behind] & ROADSIDE_MASK or ROADSIDE_GRASS
        tiles.m7[head] = 0
        tiles.m8[head] = ROAD_M8
        return 1
    tiles.make_clear(head)
    return 0


def remove_bridge(savegame: Savegame, x: int, y: int) -> RemovedBridge:
    tiles = savegame.map
    head = tiles.index(x, y)
    if tiles.tile_type(head) != MP_TUNNELBRIDGE or not tiles.m5[head] & IS_BRIDGE:
        raise BridgeError("(%d,%d) is not a bridge ramp" % (x, y))
    step = _span_step(tiles.size_x, tiles.m5[head] & 3)
    other = head + step
    while 0 <= other < tiles.num_tiles and tiles.tile_type(other) != MP_TUNNELBRIDGE:
        other += step
    if not 0 <= other < tiles.num_tiles or not tiles.m5[other] & IS_BRIDGE:
        raise BridgeError("the bridge at (%d,%d) has no ramp at its far end" % (x, y))
    for tile in range(head + step, other, step):
        tiles.type[tile] &= ~BRIDGE_ABOVE
    left = _unramp(tiles, head, -step) + _unramp(tiles, other, step)
    a, b = sorted((head, other))
    n = tiles.size_x
    return RemovedBridge(head_a=(a % n, a // n), head_b=(b % n, b // n),
                         span=abs(other - head) // abs(step) + 1, roads_left=left)


# Tunnels


@dataclass
class TunnelPlan:
    head_n: int
    head_s: int
    axis: int
    step: int
    span: int
    level: int
    middles: list[int] = field(default_factory=list)


@dataclass
class TunnelResult:
    span: int
    axis: int
    level: int
    index: int
    head_n: tuple[int, int]
    head_s: tuple[int, int]
    roads_linked: int


def bore_level(tiles: TileMap, tile: int) -> int:
    h, sx = tiles.height, tiles.size_x
    return min(h[tile], h[tile + 1], h[tile + sx], h[tile + sx + 1])


def max_tunnel_length(savegame: Savegame) -> int:
    return _setting(savegame, "construction.max_tunnel_length", 0) or FALLBACK_MAX_SPAN


def _tunnel_chunk(savegame: Savegame):
    chunk = savegame.get(TUNNEL_CHUNK)
    if chunk is None:
        raise BridgeError(
            "this savegame has no %s chunk, so it cannot carry tunnels; the "
            "patch pack writes one and vanilla does not"
            % TUNNEL_CHUNK.decode())
    fields = chunk.table_header()
    if fields is None:
        raise BridgeError("could not read the %s table header"
                          % TUNNEL_CHUNK.decode())
    if chunk.is_sparse:
        raise BridgeError("the %s chunk is a sparse table, which is not supported"
                          % TUNNEL_CHUNK.decode())
    records = [decode_record(fields, b.data)
               for b in chunk.blocks() if not b.is_header]
    return fields, records


def plan_tunnel(tiles: TileMap, x0: int, y0: int, x1: int, y1: int,
                max_span: int = FALLBACK_MAX_SPAN,
                link_roads: bool = True) -> tuple[list[str], TunnelPlan | None]:
    try:
        problems, axis, step, n, s, span = _ends(tiles, x0, y0, x1, y1, "tunnel", max_span)
    except BridgeError as exc:
        return [str(exc)], None
    head_n, head_s = tiles.index(*n), tiles.index(*s)

    level = None
    for tile, (x, y), toward in ((head_n, n, step), (head_s, s, -step)):
        kind = tiles.tile_type(tile)
        if kind not in HEAD_GROUND:
            problems.append("(%d,%d) is %s; a tunnel mouth needs clear, trees "
                            "or road" % (x, y, TILE_TYPE_NAMES.get(kind, kind)))
            continue
        if tiles.type[tile] & BRIDGE_ABOVE:
            problems.append("(%d,%d) has a bridge over it; a tunnel mouth "
                            "cannot sit under a bridge" % (x, y))
        slope = _slope(tiles, tile)
        want = TUNNEL_MOUTH[(axis, 1 if toward > 0 else -1)]
        if slope != want:
            problems.append(
                "(%d,%d) has slope %d; a tunnel mouth needs slope %d, rising "
                "into the hill it bores through (flat ground will not do)"
                % (x, y, slope, want))
        here = bore_level(tiles, tile)
        if level is None:
            level = here
        elif here != level:
            problems.append("the two mouths are at different levels, %d and %d"
                            % (level, here))

    middles = list(range(head_n + step, head_s, step))
    if level is not None:
        for tile in middles:
            x, y = tile % tiles.size_x, tile // tiles.size_x
            if bore_level(tiles, tile) <= level:
                problems.append("the ground at (%d,%d) is not above the bore; "
                                "a tunnel has to stay under the hill" % (x, y))
    if link_roads:
        for head, away in ((head_n, -step), (head_s, step)):
            problem = _link_problem(tiles, head, away)
            if problem:
                problems.append(problem)
    if problems:
        return problems, None
    return [], TunnelPlan(head_n=head_n, head_s=head_s, axis=axis, step=step,
                          span=span, level=level, middles=middles)


def build_tunnel(savegame: Savegame, x0: int, y0: int, x1: int, y1: int,
                 link_roads: bool = True) -> TunnelResult:
    tiles = savegame.map
    fields, records = _tunnel_chunk(savegame)
    problems, plan = plan_tunnel(tiles, x0, y0, x1, y1,
                                 max_span=max_tunnel_length(savegame),
                                 link_roads=link_roads)
    if plan is None:
        raise BridgeError("; ".join(problems))

    index = len(records)
    record = default_record(fields)
    for key, value in (("tile_n", plan.head_n), ("tile_s", plan.head_s),
                       ("height", plan.level)):
        if key not in record:
            raise BridgeError("the %s table has no %r field; this savegame "
                              "version is not understood"
                              % (TUNNEL_CHUNK.decode(), key))
        record[key] = value
    records.append(record)
    rebuilt = build_table_chunk(TUNNEL_CHUNK, fields, records)
    for position, current in enumerate(savegame.chunks):
        if current.id == TUNNEL_CHUNK:
            savegame.chunks[position] = rebuilt
            break

    for tile, direction in ((plan.head_n, DIAGDIR_SW if plan.axis == AXIS_X else DIAGDIR_SE),
                            (plan.head_s, DIAGDIR_NE if plan.axis == AXIS_X else DIAGDIR_NW)):
        tropic = tiles.type[tile] & 0x03
        tiles.type[tile] = HEAD_TYPE_BYTE | tropic
        tiles.m1[tile] = HEAD_M1
        tiles.m2[tile] = index
        tiles.m3[tile] = HEAD_M3
        tiles.m4[tile] = HEAD_M4
        tiles.m5[tile] = (TRANSPORT_ROAD << 2) | direction
        tiles.m6[tile] = 0
        tiles.m7[tile] = HEAD_M7
        tiles.m8[tile] = HEAD_M8

    linked = 0
    if link_roads:
        linked = (_link_roads(tiles, plan.head_n, -plan.step)
                  + _link_roads(tiles, plan.head_s, plan.step))

    return TunnelResult(
        span=plan.span, axis=plan.axis, level=plan.level, index=index,
        head_n=(plan.head_n % tiles.size_x, plan.head_n // tiles.size_x),
        head_s=(plan.head_s % tiles.size_x, plan.head_s // tiles.size_x),
        roads_linked=linked)