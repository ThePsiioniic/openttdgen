from __future__ import annotations

import heapq
import itertools
import math
from dataclasses import dataclass, field

from ..map.raster import Grid
from ..openttd.savegame import Savegame
from ..openttd.tiles import (
    MP_CLEAR,
    MP_HOUSE,
    MP_ROAD,
    MP_TREES,
    MP_TUNNELBRIDGE,
    MP_WATER,
    TileMap,
    tile_slope,
)
from .bridges import (
    AXIS_X,
    BRIDGE_ABOVE,
    DEFAULT_BRIDGE_TYPE,
    DIAGDIR_NE,
    DIAGDIR_NW,
    DIAGDIR_SE,
    DIAGDIR_SW,
    FALLBACK_MAX_HEIGHT,
    FALLBACK_MAX_SPAN,
    IS_BRIDGE,
    KNOWN_BRIDGE_TYPES,
    ROADSIDE_MASK,
    TRANSPORT_ROAD,
    BridgeResult,
    bridge_limits,
    build_bridge,
    plan_bridge,
)
from .roads import (
    MIRROR_BIT,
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
    SINGLE_BITS,
    road_shape_misdraws,
)

# Tiles a new road may take.
LAND = (MP_CLEAR, MP_TREES)
# Rows or columns tried past the two ends, and how far a ramp may sit back
# from the water.
MARGIN = 4
# Road steps from an end that still count as its bank.
REACH = 12
# Longest new road on one bank.
MAX_ROAD = 10
# A new road tile costs two tiles of span, a turn one.
ROAD_COST = 2
TURN_COST = 1
# Ramp pairs tried per bridge, cheapest first.
MAX_CANDIDATES = 32
# A dead end this close to water is a road the water cut.
CUT_REACH = 2
# Longest dead-end stub cleared behind an end.
STUB_LIMIT = 8
# How far apart two cut ends may be for find_missing_bridges to pair them, and the
# longest span it proposes.
PAIR_REACH = 40
FIND_MAX_SPAN = 32
# A cut matches a real bridge when one lies on this share of the gap between
# its two ends. The road and the bridge come from the same data, so they line
# up to the tile, and tolerance widens the match by that many tiles.
REAL_COVER = 1.0
DEFAULT_TOLERANCE = 0
# Each end must point within 85 degrees of the other. A road running
# diagonally ends in a staircase, so its last few tiles misread its heading.
MIN_ALIGNMENT = math.cos(math.radians(85))
DEFAULT_LIMITS = {"max_span": FALLBACK_MAX_SPAN, "max_height": FALLBACK_MAX_HEIGHT,
                  "foundations": True}
# Road steps walked back from a cut end to read which way it points.
HEADING_STEPS = 6


class RiverBridgeError(Exception):
    pass


@dataclass
class RiverBridgePlan:
    ends: tuple[int, int]
    ramps: tuple[int, int]
    middles: list[int]
    span: int
    axis: int
    cost: int
    # New road tile to its bits, and the end whose owner and town it takes.
    roads: dict[int, int] = field(default_factory=dict)
    sources: dict[int, int] = field(default_factory=dict)
    # Existing road tile to its bits afterwards.
    edits: dict[int, int] = field(default_factory=dict)
    stubs: list[int] = field(default_factory=list)

    def tiles(self) -> set[int]:
        return (set(self.ramps) | set(self.middles) | set(self.roads)
                | set(self.edits) | set(self.stubs))


@dataclass
class RiverBridgeResult:
    plan: RiverBridgePlan
    bridge: BridgeResult


class _View:
    # Raw map arrays, read without the per-tile overhead of TileMap.

    def __init__(self, tiles: TileMap) -> None:
        self.tiles = tiles
        self.n = tiles.size_x
        self.size_y = tiles.size_y
        self.type = tiles.type.values
        self.height = tiles.height.values
        self.m5 = tiles.m5.values
        self.bit_of = {-self.n: ROAD_MINUS_Y, 1: ROAD_PLUS_X,
                       self.n: ROAD_PLUS_Y, -1: ROAD_MINUS_X}
        self.step_of = {bit: step for step, bit in self.bit_of.items()}
        self.ramp_step = {DIAGDIR_NE: -1, DIAGDIR_SE: self.n,
                          DIAGDIR_SW: 1, DIAGDIR_NW: -self.n}
        self._slopes: dict[int, int] = {}

    def kind(self, tile: int) -> int:
        return self.type[tile] >> 4

    def road_bits(self, tile: int) -> int | None:
        if self.type[tile] >> 4 != MP_ROAD or self.m5[tile] & ROAD_TILE_KIND != ROAD_TILE_NORMAL:
            return None
        return self.m5[tile] & 0x0F

    def across(self, ramp: int, step: int) -> int | None:
        # The tile past the far ramp of a road bridge entered along step.
        m5 = self.m5[ramp]
        if (self.kind(ramp) != MP_TUNNELBRIDGE or not m5 & IS_BRIDGE
                or m5 >> 2 & 3 != TRANSPORT_ROAD or self.ramp_step[m5 & 3] != step):
            return None
        far = ramp + step
        while 0 <= far < len(self.type) and self.kind(far) != MP_TUNNELBRIDGE:
            far += step
        beyond = far + step
        return beyond if 0 <= beyond < len(self.type) else None

    def slope(self, tile: int) -> int:
        slope = self._slopes.get(tile)
        if slope is None:
            slope = self._slopes[tile] = tile_slope(self.height, tile, self.n)
        return slope

    def inside(self, tile: int) -> bool:
        x, y = tile % self.n, tile // self.n
        return 1 <= x < self.n - 1 and 1 <= y < self.size_y - 1

    def passable(self, tile: int, blocked: set[int]) -> bool:
        return (tile not in blocked and self.inside(tile)
                and self.type[tile] >> 4 in LAND
                and not self.type[tile] & BRIDGE_ABOVE)

    def xy(self, tile: int) -> tuple[int, int]:
        return tile % self.n, tile // self.n


def road_network(view: _View, start: int, reach: int = REACH) -> set[int]:
    seen = {start}
    frontier = [start]
    for _ in range(reach):
        grown = []
        for tile in frontier:
            bits = view.road_bits(tile) or 0
            for bit, step in view.step_of.items():
                other = tile + step
                if bits & bit and other not in seen and view.road_bits(other) is not None:
                    seen.add(other)
                    grown.append(other)
        frontier = grown
    return seen


def _bridged(view: _View, a: int, b: int) -> bool:
    # A road bridge in the window the planner searches, reached from each end
    # by no more road than the planner would use, already joins the two ends.
    (ax, ay), (bx, by) = view.xy(a), view.xy(b)
    x0, x1 = max(min(ax, bx) - MARGIN, 0), min(max(ax, bx) + MARGIN, view.n - 1)
    y0, y1 = max(min(ay, by) - MARGIN, 0), min(max(ay, by) + MARGIN, view.size_y - 1)
    heads = []
    for y in range(y0, y1 + 1):
        row = y * view.n
        heads += [row + x for x in range(x0, x1 + 1)
                  if view.type[row + x] >> 4 == MP_TUNNELBRIDGE]
    if not heads:
        return False
    near = road_network(view, a, REACH + MAX_ROAD)
    far = road_network(view, b, REACH + MAX_ROAD)
    for head in heads:
        step = view.ramp_step[view.m5[head] & 3]
        beyond = view.across(head, step)
        if beyond is None:
            continue
        behind = head - step
        if (behind in near and beyond in far) or (behind in far and beyond in near):
            return True
    return False


def _line_pairs(view: _View, line: list[int], step: int,
                max_span: int) -> list[tuple[int, int, int]]:
    # Ramp pairs around the first stretch of water met walking along the line.
    kinds = [view.kind(t) for t in line]
    first = next((i for i in range(1, len(kinds))
                  if kinds[i] == MP_WATER and kinds[i - 1] != MP_WATER), None)
    if first is None:
        return []
    nears = [i for i in (first - 1, first - 2) if i >= 0]
    fars = []
    for j in range(first + 1, len(kinds)):
        if kinds[j] != MP_WATER and kinds[j - 1] == MP_WATER:
            fars += [k for k in (j, j + 1) if k < len(kinds)]
    return [(line[i], line[j], step) for i in nears for j in fars
            if 3 <= j - i + 1 <= max_span]


def _ramp_pairs(view: _View, a: int, b: int,
                max_span: int) -> list[tuple[int, int, int]]:
    n = view.n
    (ax, ay), (bx, by) = view.xy(a), view.xy(b)
    pairs = []
    if bx != ax:
        sx = 1 if bx > ax else -1
        for y in range(min(ay, by) - MARGIN, max(ay, by) + MARGIN + 1):
            if not 1 <= y < view.size_y - 1:
                continue
            line = [y * n + x for x in range(ax - sx * MARGIN, bx + sx * (MARGIN + 1), sx)
                    if 1 <= x < n - 1]
            pairs += _line_pairs(view, line, sx, max_span)
    if by != ay:
        sy = 1 if by > ay else -1
        for x in range(min(ax, bx) - MARGIN, max(ax, bx) + MARGIN + 1):
            if not 1 <= x < n - 1:
                continue
            line = [y * n + x for y in range(ay - sy * MARGIN, by + sy * (MARGIN + 1), sy)
                    if 1 <= y < view.size_y - 1]
            pairs += _line_pairs(view, line, sy * n, max_span)
    return pairs


def _distance(view: _View, tile: int, others: set[int]) -> int:
    x, y = view.xy(tile)
    n = view.n
    return min(abs(x - o % n) + abs(y - o // n) for o in others)


def _search(view: _View, start: int, out: int, targets: set[int],
            blocked: set[int], bits_now):
    # Cheapest new road from start, which leaves a ramp in direction out, to
    # any tile of targets. States are (tile, step taken into it), so a turn
    # can be priced and every tile's shape checked against its slope.
    n = view.n
    bit_of = view.bit_of
    order = itertools.count()
    first = (start, out)
    best = {first: ROAD_COST}
    parent = {first: None}
    length = {first: 1}
    heap = [(ROAD_COST, next(order), first, None)]
    while heap:
        cost, _, key, goal = heapq.heappop(heap)
        if goal is not None:
            return _trace(parent, key, goal, cost, bit_of)
        if cost > best.get(key, cost):
            continue
        tile, entry = key
        back = bit_of[-entry]
        slope = view.slope(tile)
        for step in (1, -1, n, -n):
            if step == -entry:
                continue
            if road_shape_misdraws(slope, back | bit_of[step]):
                continue
            ahead = tile + step
            turn = TURN_COST if step != entry else 0
            if ahead in targets and ahead not in blocked:
                joined = bits_now(ahead) | bit_of[-step]
                if not road_shape_misdraws(view.slope(ahead), joined):
                    heapq.heappush(heap, (cost + turn, next(order), key, (ahead, step)))
            elif length[key] < MAX_ROAD and view.passable(ahead, blocked):
                state = (ahead, step)
                total = cost + turn + ROAD_COST
                if total < best.get(state, math.inf):
                    best[state] = total
                    parent[state] = key
                    length[state] = length[key] + 1
                    heapq.heappush(heap, (total, next(order), state, None))
    return None


def _trace(parent, key, goal, cost, bit_of):
    chain = []
    while key is not None:
        chain.append(key)
        key = parent[key]
    chain.reverse()
    path = [tile for tile, _ in chain]
    if len(set(path)) != len(path):
        return None
    join, last = goal
    roads = {}
    for i, (tile, entry) in enumerate(chain):
        leaving = chain[i + 1][1] if i + 1 < len(chain) else last
        roads[tile] = bit_of[-entry] | bit_of[leaving]
    return roads, join, bit_of[-last], cost


class _Planner:
    def __init__(self, view: _View, a: int, b: int, limits: dict, prune: bool,
                 avoid: set[int]) -> None:
        self.view = view
        self.a, self.b = a, b
        self.limits = limits
        self.max_span = limits["max_span"]
        self.prune = prune
        self.avoid = avoid
        self.sides = (road_network(view, a), road_network(view, b))
        self._searches: dict[tuple[int, int, int], object] = {}

    def candidates(self) -> list[tuple[int, int, int, int]]:
        view = self.view
        found = []
        for near, far, step in _ramp_pairs(view, self.a, self.b, self.max_span):
            if near in self.avoid or far in self.avoid:
                continue
            span = abs(far - near) // abs(step) + 1
            # Each bank needs at least as many new tiles as it is far from its road.
            bound = (span + ROAD_COST * _distance(view, near - step, self.sides[0])
                     + ROAD_COST * _distance(view, far + step, self.sides[1]))
            found.append((bound, near, far, step))
        found.sort()
        return found[:MAX_CANDIDATES]

    def _connect(self, which: int, start: int, out: int, blocked: set[int],
                 bits_now):
        # The search ignores the span it serves, so its result is shared by
        # every ramp pair on this bank. A path that runs into this span is
        # searched again.
        key = (which, start, out)
        if key not in self._searches:
            self._searches[key] = _search(self.view, start, out, self.sides[which],
                                          self.avoid, bits_now)
        found = self._searches[key]
        if found is not None:
            roads, join, _bit, _cost = found
            if join not in blocked and not blocked.intersection(roads):
                return found
        return _search(self.view, start, out, self.sides[which], blocked, bits_now)

    def _join(self, which: int, ramp: int, out: int, blocked: set[int],
              plan: RiverBridgePlan) -> int | None:
        # Road from the tile behind a ramp to the bank's network, or None.
        view = self.view
        side, end = self.sides[which], plan.ends[which]

        def bits_now(tile):
            return plan.edits.get(tile, view.road_bits(tile))

        start = ramp + out
        bits = view.road_bits(start)
        if bits is not None:
            if start not in side or start in blocked:
                return None
            joined = bits_now(start) | view.bit_of[-out]
            if road_shape_misdraws(view.slope(start), joined):
                return None
            plan.edits[start] = joined
            return 0
        if not view.passable(start, blocked):
            return None
        found = self._connect(which, start, out, blocked, bits_now)
        if found is None:
            return None
        roads, join, bit, cost = found
        plan.roads.update(roads)
        plan.sources.update((tile, end) for tile in roads)
        plan.edits[join] = bits_now(join) | bit
        return cost

    def _stub(self, end: int, protected: set[int], plan: RiverBridgePlan) -> None:
        # Clear the dead end the water left, back to the first tile still in
        # use. A street with houses on it stays.
        view = self.view
        tile = end
        for _ in range(STUB_LIMIT):
            if tile in protected or _serves_houses(view, tile):
                break
            bits = plan.edits.get(tile, view.road_bits(tile))
            if bits not in SINGLE_BITS:
                break
            behind = tile + view.step_of[bits]
            left = plan.edits.get(behind, view.road_bits(behind))
            if left is None:
                break
            plan.stubs.append(tile)
            plan.edits.pop(tile, None)
            plan.edits[behind] = left & ~MIRROR_BIT[bits]
            tile = behind

    def plan(self, near: int, far: int, step: int) -> tuple[RiverBridgePlan | None, str | None]:
        view = self.view
        (x0, y0), (x1, y1) = view.xy(near), view.xy(far)
        problems, bridge = plan_bridge(view.tiles, x0, y0, x1, y1,
                                       link_roads=False, **self.limits)
        if bridge is None:
            return None, problems[0]
        span_tiles = {near, far, *bridge.middles}
        if span_tiles & self.avoid:
            return None, "the bridge would overlap another planned bridge"
        plan = RiverBridgePlan(ends=(self.a, self.b), ramps=(near, far),
                            middles=bridge.middles, span=bridge.span,
                            axis=bridge.axis, cost=bridge.span)
        blocked = span_tiles | self.avoid
        for which, ramp, out in ((0, near, -step), (1, far, step)):
            bits = view.road_bits(ramp)
            if bits is not None:
                if ramp not in self.sides[which]:
                    return None, ("(%d,%d) belongs to another road; a ramp there "
                                  "would cut it" % view.xy(ramp))
                if bits & ~(view.bit_of[out] | view.bit_of[-out]):
                    return None, ("(%d,%d) is a curve or junction; a ramp there "
                                  "would cut it" % view.xy(ramp))
            cost = self._join(which, ramp, out, blocked, plan)
            if cost is None:
                return None, ("no road of up to %d tiles joins the ramp at (%d,%d) "
                              "to the road at (%d,%d)"
                              % ((MAX_ROAD,) + view.xy(ramp) + view.xy(plan.ends[which])))
            plan.cost += cost
            blocked |= set(plan.roads)

        if self.prune:
            protected = span_tiles | set(plan.roads) | set(plan.edits) | self.avoid
            for end in plan.ends:
                self._stub(end, protected, plan)
        stubs = set(plan.stubs)
        for ramp, out in ((near, -step), (far, step)):
            bits = view.road_bits(ramp)
            if bits is not None and bits & view.bit_of[-out] and ramp - out not in stubs:
                return None, ("the road at (%d,%d) runs on past the ramp into the "
                              "span" % view.xy(ramp))
            plan.edits.pop(ramp, None)
        for tile, bits in plan.edits.items():
            if bits == 0 or road_shape_misdraws(view.slope(tile), bits):
                return None, ("the road at (%d,%d) would be left in a shape "
                              "OpenTTD cannot draw" % view.xy(tile))
        return plan, None


def _serves_houses(view: _View, tile: int) -> bool:
    n = view.n
    return any(view.kind(tile + step) == MP_HOUSE for step in (1, -1, n, -n))


def _plan(view: _View, x0: int, y0: int, x1: int, y1: int, limits: dict,
          prune: bool, avoid: set[int]) -> tuple[list[str], RiverBridgePlan | None]:
    ends = []
    for x, y in ((x0, y0), (x1, y1)):
        if not (1 <= x < view.n - 1 and 1 <= y < view.size_y - 1):
            return ["tile (%d,%d) is outside the buildable map" % (x, y)], None
        tile = y * view.n + x
        if view.road_bits(tile) is None:
            return ["(%d,%d) is not a plain road tile" % (x, y)], None
        ends.append(tile)
    if _bridged(view, ends[0], ends[1]):
        return ["the two ends are already joined over a road bridge within %d "
                "tiles of them" % MARGIN], None
    planner = _Planner(view, ends[0], ends[1], limits, prune, avoid)
    if ends[1] in planner.sides[0]:
        return ["the two ends are already joined by %d tiles of road or fewer"
                % REACH], None

    candidates = planner.candidates()
    if not candidates:
        return ["no water lies between the two ends on any row or column "
                "within %d tiles of them" % MARGIN], None
    best, reasons = None, []
    for bound, near, far, step in candidates:
        if best is not None and bound >= best.cost:
            break
        plan, reason = planner.plan(near, far, step)
        if plan is None:
            if reason not in reasons:
                reasons.append(reason)
        elif best is None or plan.cost < best.cost:
            best = plan
    if best is None:
        return reasons[:3], None
    return [], best


def plan_river_bridge(tiles: TileMap, x0: int, y0: int, x1: int, y1: int,
                  limits: dict | None = None, prune: bool = True,
                  avoid: set[int] | None = None) -> tuple[list[str], RiverBridgePlan | None]:
    return _plan(_View(tiles), x0, y0, x1, y1, limits or DEFAULT_LIMITS, prune,
                 avoid or set())


def apply_river_bridge(savegame: Savegame, plan: RiverBridgePlan,
                   bridge_type: int = DEFAULT_BRIDGE_TYPE) -> RiverBridgeResult:
    tiles = savegame.map
    n = tiles.size_x
    near, far = plan.ramps
    if bridge_type not in KNOWN_BRIDGE_TYPES:
        raise RiverBridgeError("bridge type %d is outside %d..%d"
                            % (bridge_type, KNOWN_BRIDGE_TYPES[0], KNOWN_BRIDGE_TYPES[-1]))
    problems, bridge = plan_bridge(tiles, near % n, near // n, far % n, far // n,
                                   link_roads=False, **bridge_limits(savegame))
    if bridge is None:
        raise RiverBridgeError("; ".join(problems))

    looks = {}
    for tile, end in plan.sources.items():
        roadside = tiles.m6[end] & ROADSIDE_MASK or ROADSIDE_GRASS
        looks[tile] = (tiles.m1[end], tiles.m2[end], roadside)
    for tile in plan.stubs:
        tiles.make_clear(tile)
    for tile, bits in plan.roads.items():
        owner, town, roadside = looks[tile]
        tiles.type[tile] = ROAD_TYPE_BYTE | (tiles.type[tile] & 0x0F)
        tiles.m1[tile] = owner
        tiles.m2[tile] = town
        tiles.m3[tile] = ROAD_M3
        tiles.m4[tile] = 0
        tiles.m5[tile] = bits
        tiles.m6[tile] = roadside
        tiles.m7[tile] = 0
        tiles.m8[tile] = ROAD_M8
    for tile, bits in plan.edits.items():
        tiles.m5[tile] = (tiles.m5[tile] & ~0x0F) | bits
    result = build_bridge(savegame, near % n, near // n, far % n, far // n,
                          bridge_type=bridge_type, link_roads=False)
    return RiverBridgeResult(plan=plan, bridge=result)


def build_river_bridge(savegame: Savegame, x0: int, y0: int, x1: int, y1: int,
                   bridge_type: int = DEFAULT_BRIDGE_TYPE,
                   prune: bool = True) -> RiverBridgeResult:
    problems, plan = plan_river_bridge(savegame.map, x0, y0, x1, y1,
                                   limits=bridge_limits(savegame), prune=prune)
    if plan is None:
        raise RiverBridgeError("; ".join(problems))
    return apply_river_bridge(savegame, plan, bridge_type=bridge_type)


def axis_name(plan: RiverBridgePlan) -> str:
    return "x" if plan.axis == AXIS_X else "y"


# Finding missing bridges


def is_dead_end(view: _View, tile: int) -> bool:
    # One piece, leading to plain road. A piece into a bridge ramp is not a
    # dead end.
    bits = view.road_bits(tile)
    if bits not in SINGLE_BITS:
        return False
    return view.road_bits(tile + view.step_of[bits]) is not None


def _near_water(view: _View, kinds: bytes, tile: int) -> bool:
    n = view.n
    x, y = view.xy(tile)
    for dy in range(-CUT_REACH, CUT_REACH + 1):
        if not 0 <= y + dy < view.size_y:
            continue
        row = (y + dy) * n
        for dx in range(-CUT_REACH, CUT_REACH + 1):
            if 0 <= x + dx < n and kinds[row + x + dx] == MP_WATER:
                return True
    return False


def _cut_ends(view: _View, kinds: bytes, x: int, y: int, width: int,
              height: int) -> list[int]:
    n = view.n
    x0, y0 = max(x, 1), max(y, 1)
    x1, y1 = min(x + width, n - 1), min(y + height, view.size_y - 1)
    found = []
    for row in range(y0, y1):
        stop = row * n + x1
        tile = kinds.find(MP_ROAD, row * n + x0, stop)
        while tile != -1:
            # A dead end under a bridge already has its water crossed overhead.
            if (is_dead_end(view, tile) and not view.type[tile] & BRIDGE_ABOVE
                    and _near_water(view, kinds, tile)):
                found.append(tile)
            tile = kinds.find(MP_ROAD, tile + 1, stop)
    return found


def _heading(view: _View, end: int) -> tuple[int, int] | None:
    # Which way a dead end points, read from the road a few tiles back.
    tile, before = end, None
    for _ in range(HEADING_STEPS):
        bits = view.road_bits(tile) or 0
        ahead = [tile + step for bit, step in view.step_of.items()
                 if bits & bit and tile + step != before]
        if len(ahead) != 1 or view.road_bits(ahead[0]) is None:
            break
        before, tile = tile, ahead[0]
    (ex, ey), (tx, ty) = view.xy(end), view.xy(tile)
    return (ex - tx, ey - ty) if (ex, ey) != (tx, ty) else None


def _water_between(view: _View, kinds: bytes, a: int, b: int) -> bool:
    (ax, ay), (bx, by) = view.xy(a), view.xy(b)
    count = max(abs(bx - ax), abs(by - ay))
    for i in range(1, count):
        x = round(ax + (bx - ax) * i / count)
        y = round(ay + (by - ay) * i / count)
        if kinds[y * view.n + x] == MP_WATER:
            return True
    return False


def _facing(heading, dx: int, dy: int) -> bool:
    if heading is None:
        return False
    hx, hy = heading
    return (hx * dx + hy * dy) / (math.hypot(hx, hy) * math.hypot(dx, dy)) >= MIN_ALIGNMENT


def _candidate_pairs(view: _View, kinds: bytes, ends: list[int]) -> list[tuple[int, int]]:
    # Cut ends on either side of water that point at each other, nearest first.
    cells: dict[tuple[int, int], list[int]] = {}
    for end in ends:
        x, y = view.xy(end)
        cells.setdefault((x // PAIR_REACH, y // PAIR_REACH), []).append(end)
    headings = {end: _heading(view, end) for end in ends}
    pairs = []
    for (cx, cy), members in cells.items():
        nearby = [o for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                  for o in cells.get((cx + dx, cy + dy), ())]
        for a in members:
            ax, ay = view.xy(a)
            for b in nearby:
                if b <= a:
                    continue
                bx, by = view.xy(b)
                dx, dy = bx - ax, by - ay
                if dx * dx + dy * dy > PAIR_REACH * PAIR_REACH:
                    continue
                if not (_facing(headings[a], dx, dy) and _facing(headings[b], -dx, -dy)):
                    continue
                if _water_between(view, kinds, a, b):
                    pairs.append((dx * dx + dy * dy, a, b))
    pairs.sort()
    return [(a, b) for _, a, b in pairs]


def _real_bridge_cover(view: _View, real: Grid, a: int, b: int, reach: int) -> float:
    # The share of the gap between two cut ends that a real bridge lies on,
    # or within reach tiles of. The ends themselves are road and do not count.
    (ax, ay), (bx, by) = view.xy(a), view.xy(b)
    steps = max(abs(bx - ax), abs(by - ay))
    if steps < 2:
        return 0.0
    data, n = real.data, view.n
    covered = 0
    for i in range(1, steps):
        cx = ax + round((bx - ax) * i / steps)
        cy = ay + round((by - ay) * i / steps)
        lo, hi = max(0, cx - reach), min(n, cx + reach + 1)
        for row in range(max(0, cy - reach), min(view.size_y, cy + reach + 1)):
            if any(data[row * n + lo:row * n + hi]):
                covered += 1
                break
    return covered / (steps - 1)


class _Spacing:
    # Bridge heads on the map, bucketed so a nearby one is found fast.

    def __init__(self, view: _View, kinds: bytes, spacing: int) -> None:
        self.view = view
        self.spacing = spacing
        self.cells: dict[tuple[int, int], list[tuple[int, int]]] = {}
        # Tunnel mouths share the tile type and count as well.
        tile = kinds.find(MP_TUNNELBRIDGE)
        while tile != -1:
            self.add(tile)
            tile = kinds.find(MP_TUNNELBRIDGE, tile + 1)

    def add(self, tile: int) -> None:
        x, y = self.view.xy(tile)
        self.cells.setdefault((x // self.spacing, y // self.spacing), []).append((x, y))

    def crowded(self, tile: int) -> bool:
        x, y = self.view.xy(tile)
        cx, cy = x // self.spacing, y // self.spacing
        limit = self.spacing * self.spacing
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for ox, oy in self.cells.get((cx + dx, cy + dy), ()):
                    if (ox - x) ** 2 + (oy - y) ** 2 < limit:
                        return True
        return False


def find_missing_bridges(tiles: TileMap, x: int, y: int, width: int, height: int,
                   limits: dict | None = None, limit: int | None = None,
                   prune: bool = True, real: Grid | None = None,
                   tolerance: int = DEFAULT_TOLERANCE,
                   spacing: int = 0, cover: float = REAL_COVER) -> list[RiverBridgePlan]:
    limits = dict(limits or DEFAULT_LIMITS)
    limits["max_span"] = min(limits["max_span"], FIND_MAX_SPAN)
    view = _View(tiles)
    kinds = tiles.type_nibbles()
    used: set[int] = set()
    avoid: set[int] = set()
    heads = _Spacing(view, kinds, spacing) if spacing > 0 else None
    found = []
    for a, b in _candidate_pairs(view, kinds, _cut_ends(view, kinds, x, y, width, height)):
        if a in used or b in used:
            continue
        # Checked before planning, which is the slow part.
        if real is not None and _real_bridge_cover(view, real, a, b, tolerance) < cover:
            continue
        (x0, y0), (x1, y1) = view.xy(a), view.xy(b)
        _problems, plan = _plan(view, x0, y0, x1, y1, limits, prune, avoid)
        if plan is None:
            continue
        if heads is not None:
            if any(heads.crowded(ramp) for ramp in plan.ramps):
                continue
            for ramp in plan.ramps:
                heads.add(ramp)
        found.append(plan)
        used |= {a, b}
        avoid |= plan.tiles()
        if limit is not None and len(found) >= limit:
            break
    return found
