from __future__ import annotations

from dataclasses import dataclass

from ..map.masks import MaskSet
from ..map.project import Projection
from ..openttd.savegame import Savegame
from ..openttd.tiles import (
    MP_HOUSE,
    MP_ROAD,
    MP_VOID,
    MP_WATER,
    SLOPE_E,
    SLOPE_N,
    SLOPE_S,
    SLOPE_W,
    TileMap,
    tile_slope,
)
from ..util.noise import cosmetic
from .terrain import enforce_slope_limit, neighborhood

WATER_TYPE_BYTE = MP_WATER << 4

OWNER_WATER = 17
WATER_CLASS_RIVER = 2

RIVER_M1 = OWNER_WATER | (WATER_CLASS_RIVER << 5)   # 81 in the reference

# The four inclines, with two adjacent corners raised. Water sits only on these.
INCLINED_SLOPES = frozenset({
    SLOPE_S | SLOPE_W,   # 3
    SLOPE_S | SLOPE_E,   # 6
    SLOPE_N | SLOPE_W,   # 9
    SLOPE_N | SLOPE_E,   # 12
})


class WaterError(Exception):
    pass


@dataclass
class WaterResult:
    placed: int
    skipped_slope: int
    skipped_built: int
    skipped_void: int

    def summary(self) -> str:
        return "\n".join([
            "water placed     : %d" % self.placed,
            "skipped (slope)  : %d" % self.skipped_slope,
            "skipped (built)  : %d" % self.skipped_built,
            "skipped (void)   : %d" % self.skipped_void,
        ])


def water_mask_tiles(mask, size_x: int, size_y: int) -> list[int]:
    out = []
    data = bytes(mask.data)
    last_x, last_y = size_x - 1, size_y - 1
    pos = data.find(1)
    while pos != -1:
        x, y = pos % size_x, pos // size_x
        if 0 < x < last_x and 0 < y < last_y:
            out.append(pos)
        pos = data.find(1, pos + 1)
    return out


def awkward_water_tiles(levels: list[int], candidates, size_x: int) -> list[int]:
    out = []
    for tile in candidates:
        slope = tile_slope(levels, tile, size_x)
        if slope and slope not in INCLINED_SLOPES:
            out.append(tile)
    return out


MAX_CUT_LENGTH = 256        # longer runs are open water, not a channel
SMALL_REACH_CORNERS = 12    # a dead-end reach this small is a notch in the bank
MAX_SETTLE_ROUNDS = 8       # the slope repair can lower a water corner; re-level

ROW_STEP, COLUMN_STEP = 1, 2
_NONZERO_TO_ONE = bytes([0] + [1] * 255)


def _runs(line: bytes, lo: int, hi: int):
    pos = line.find(1, lo, hi)
    while pos != -1:
        end = line.find(0, pos, hi)
        if end == -1:
            end = hi
        yield pos, end
        pos = line.find(1, end, hi)


def _find(parent: dict, c: int) -> int:
    root = c
    while parent[root] != root:
        root = parent[root]
    while parent[c] != root:
        parent[c], c = root, parent[c]
    return root


def _union(parent: dict, a: int, b: int) -> None:
    ra, rb = _find(parent, a), _find(parent, b)
    if ra != rb:
        parent[ra] = rb


class WaterBodies:

    def __init__(self, water, still, size_x: int, size_y: int):
        self.size_x, self.size_y = size_x, size_y
        self.total = size_x * size_y
        self.tiles = water_mask_tiles(water, size_x, size_y)
        channel = bytes(water.data).translate(_NONZERO_TO_ONE)
        if still is not None:
            quiet = bytes(still.data).translate(_NONZERO_TO_ONE)
            channel = (int.from_bytes(channel, "little")
                       & ~int.from_bytes(quiet, "little")).to_bytes(len(channel), "little")
        cuts = self._choose_cuts(channel)

        # Drop cuts that separate nothing or only a notch. Rebuilding can expose more.
        for _ in range(3):
            self._build(cuts)
            keep = self._worthwhile(cuts)
            if len(keep) == len(cuts):
                break
            cuts = keep
        self.cuts = len(cuts)

    # Structure

    def _choose_cuts(self, channel: bytes) -> list[tuple[int, list[int]]]:
        size_x, size_y = self.size_x, self.size_y
        last_x, last_y = size_x - 1, size_y - 1
        candidates = []
        for y in range(1, last_y):
            row = channel[y * size_x:(y + 1) * size_x]
            for start, end in _runs(row, 1, last_x):
                if end - start <= MAX_CUT_LENGTH:
                    candidates.append((end - start, ROW_STEP, y * size_x + start, 1))
        for x in range(1, last_x):
            column = channel[x::size_x]
            for start, end in _runs(column, 1, last_y):
                if end - start <= MAX_CUT_LENGTH:
                    candidates.append((end - start, COLUMN_STEP, start * size_x + x, size_x))
        candidates.sort(key=lambda c: c[0])

        around = (-size_x - 1, -size_x, -size_x + 1, -1, 0, 1,
                  size_x - 1, size_x, size_x + 1)
        claimed: set[int] = set()
        cuts = []
        for length, kind, start, stride in candidates:
            windows = [start + i * stride for i in range(length)]
            if any(w in claimed for w in windows):
                continue
            cuts.append((kind, windows))
            for w in windows:
                for d in around:
                    claimed.add(w + d)
        return cuts

    def _build(self, cuts) -> None:
        size_x = self.size_x
        kind_of = {w: kind for kind, windows in cuts for w in windows}
        parent: dict[int, int] = {}
        for t in self.tiles:
            n, w, e, s = t, t + 1, t + size_x, t + size_x + 1
            for c in (n, w, e, s):
                parent.setdefault(c, c)
            kind = kind_of.get(t)
            if kind is None:
                _union(parent, n, w)
                _union(parent, n, e)
                _union(parent, n, s)
            elif kind == ROW_STEP:          # north row against south row
                _union(parent, n, w)
                _union(parent, e, s)
            else:                           # west column against east column
                _union(parent, n, e)
                _union(parent, w, s)

        index: dict[int, int] = {}
        members: list[list[int]] = []
        for c in parent:
            root = _find(parent, c)
            g = index.get(root)
            if g is None:
                g = index[root] = len(members)
                members.append([])
            members[g].append(c)
        self.members = members

        # The reaches on either side of each cut. The first window stands for the run.
        self._sides = []
        for kind, windows in cuts:
            t = windows[0]
            other = t + size_x if kind == ROW_STEP else t + 1
            self._sides.append((index[_find(parent, t)], index[_find(parent, other)]))
        self.edges = sorted(set(self._sides))

    def _worthwhile(self, cuts) -> list:
        touching = [0] * len(self.members)
        for a, b in self._sides:
            if a != b:
                touching[a] += 1
                touching[b] += 1
        keep = []
        for cut, (a, b) in zip(cuts, self._sides, strict=True):
            if a == b:
                continue
            if any(touching[g] == 1 and len(self.members[g]) < SMALL_REACH_CORNERS
                   for g in (a, b)):
                continue
            keep.append(cut)
        return keep

    # Leveling

    def target_levels(self, levels: list[int]) -> list[int]:
        level = [min(map(levels.__getitem__, m)) for m in self.members]
        edges = self.edges
        changed = True
        while changed:
            changed = False
            for a, b in edges:
                la, lb = level[a], level[b]
                if la > lb + 1:
                    level[a] = lb + 1
                    changed = True
                elif lb > la + 1:
                    level[b] = la + 1
                    changed = True
        return level

    def settle(self, levels: list[int], progress=None,
               rounds: int = MAX_SETTLE_ROUNDS) -> dict:
        stats = {"visited": 0, "rounds": 0}
        moved_total = 0
        settled = False
        for index in range(rounds):
            level = self.target_levels(levels)
            moved: set[int] = set()
            for want, m in zip(level, self.members, strict=True):
                for c in m:
                    if levels[c] > want:
                        levels[c] = want
                        moved.add(c)
            if not moved:
                settled = True
                break
            moved_total += len(moved)
            seeds = neighborhood(moved, self.size_x, self.total)
            enforce_slope_limit(levels, self.size_x, seeds=seeds, stats=stats)
            if progress is not None:
                progress({"what": "water", "round": index + 1,
                          "fixed": len(moved), "seeds": len(seeds),
                          "visited": stats["visited"]})

        return {"leveled": moved_total,
                "left": 0 if settled else len(self.awkward(levels)),
                "water_total": len(self.tiles),
                "visited": stats["visited"]}

    def awkward(self, levels: list[int]) -> list[int]:
        return awkward_water_tiles(levels, self.tiles, self.size_x)


def place_water(
    savegame: Savegame,
    masks: MaskSet,
    projection: Projection,
) -> WaterResult:
    tiles: TileMap = savegame.map
    if (tiles.size_x, tiles.size_y) != (projection.size_x, projection.size_y):
        raise WaterError("scenario is %dx%d but masks are: %dx%d"
                         % (tiles.size_x, tiles.size_y,
                            projection.size_x, projection.size_y))

    width = projection.size_x
    last_x, last_y = width - 1, projection.size_y - 1
    type_arr = tiles.type
    heights = tiles.height
    m1, m2, m3, m4 = tiles.m1, tiles.m2, tiles.m3, tiles.m4
    m5, m6, m7, m8 = tiles.m5, tiles.m6, tiles.m7, tiles.m8

    placed = on_slope = built = void = 0
    data = bytes(masks.water.data)
    pos = data.find(1)
    while pos != -1:
        tile = pos
        pos = data.find(1, pos + 1)

        x, y = tile % width, tile // width
        if x == 0 or y == 0 or x >= last_x or y >= last_y:
            void += 1
            continue
        kind = (type_arr[tile] >> 4) & 0x0F
        if kind in (MP_HOUSE, MP_ROAD, MP_VOID):
            built += 1
            continue

        slope = tile_slope(heights, tile, width)
        if slope and slope not in INCLINED_SLOPES:
            on_slope += 1
            continue

        type_arr[tile] = WATER_TYPE_BYTE
        m1[tile] = RIVER_M1
        m2[tile] = 0
        m3[tile] = 0
        m4[tile] = cosmetic(tile, width) & 0xFF   # random bits live in m4, not m3
        m5[tile] = 0
        m6[tile] = 0
        m7[tile] = 0
        m8[tile] = 0
        placed += 1

    return WaterResult(placed=placed, skipped_slope=on_slope,
                       skipped_built=built, skipped_void=void)