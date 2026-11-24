"""MP_TREES tiles from the wooded landuse mask, laid out as the editor writes them.

type  0x40, so MP_TREES in bits 4..7
m1    112, so owner 16 (none) in bits 0..4 and 3 in bits 5..6
m2    ground in bits 6..8, density in bits 4..5
m3    tree type, 0..11 for the temperate set
m4    always 0
m5    tree count minus one in bits 6..7, growth in bits 0..2
m6    always 0
m7    always 0
m8    always 0
"""
from __future__ import annotations

from dataclasses import dataclass

from ..map.masks import MaskSet
from ..map.project import Projection
from ..openttd.savegame import Savegame
from ..openttd.tiles import MP_CLEAR, MP_TREES, TileMap
from ..util.noise import cosmetic

TREE_TYPE_BYTE = MP_TREES << 4

# Owner 16 (none) with 3 in bits 5..6, like every reference tile.
TREE_M1 = 112

# Grass at full density, the most common ground in the reference.
TREE_GROUND_GRASS = 0
TREE_M2 = (TREE_GROUND_GRASS << 6) | (3 << 4)   # 48

TEMPERATE_TREE_TYPES = tuple(range(12))

# Fully grown. Later stages are decline.
TREE_GROWN = 3

# (trees per tile, weight), weighted toward dense woodland.
TREE_COUNT_WEIGHTS = ((4, 40), (3, 30), (2, 20), (1, 10))


class TreeError(Exception):
    pass


@dataclass
class TreeResult:
    placed: int
    skipped_occupied: int
    skipped_void: int
    by_count: dict[int, int]

    def summary(self) -> str:
        total = sum(self.by_count.values()) or 1
        spread = ", ".join("%d trees %.0f%%" % (k, 100 * v / total)
                           for k, v in sorted(self.by_count.items()))
        return "\n".join([
            "trees placed     : %d" % self.placed,
            "skipped (in use) : %d" % self.skipped_occupied,
            "skipped (void)   : %d" % self.skipped_void,
            "density          : %s" % spread,
        ])


def tree_m5(count: int, growth: int = TREE_GROWN) -> int:
    if not 1 <= count <= 4:
        raise TreeError("a tile holds one to four trees, not %d" % count)
    if not 0 <= growth <= 6:
        raise TreeError("growth runs 0 to 6, not %d" % growth)
    return ((count - 1) << 6) | growth


def _count_table(weights=TREE_COUNT_WEIGHTS) -> list[int]:
    table: list[int] = []
    for count, share in weights:
        table.extend([count] * share)
    if not table:
        raise TreeError("no tree counts to choose from")
    return table


def place_trees(
    savegame: Savegame,
    masks: MaskSet,
    projection: Projection,
    tree_types=TEMPERATE_TREE_TYPES,
    count_weights=TREE_COUNT_WEIGHTS,
) -> TreeResult:
    if masks.trees is None:
        raise TreeError("mask set has no trees layer; rebuild the masks")
    if not tree_types:
        raise TreeError("no tree types to plant")

    tiles: TileMap = savegame.map
    if (tiles.size_x, tiles.size_y) != (projection.size_x, projection.size_y):
        raise TreeError("scenario is %dx%d but the masks are %dx%d"
                        % (tiles.size_x, tiles.size_y,
                           projection.size_x, projection.size_y))

    width = projection.size_x
    last_x, last_y = width - 1, projection.size_y - 1
    type_arr = tiles.type
    m1, m2, m3, m4 = tiles.m1, tiles.m2, tiles.m3, tiles.m4
    m5, m6, m7, m8 = tiles.m5, tiles.m6, tiles.m7, tiles.m8

    counts = _count_table(count_weights)
    n_types = len(tree_types)
    placed = occupied = void = 0
    by_count: dict[int, int] = {}

    data = bytes(masks.trees.data)
    pos = data.find(1)
    while pos != -1:
        tile = pos
        pos = data.find(1, pos + 1)

        x, y = tile % width, tile // width
        if x == 0 or y == 0 or x >= last_x or y >= last_y:
            void += 1
            continue
        if (type_arr[tile] >> 4) & 0x0F != MP_CLEAR:
            occupied += 1      # a house, road, river or existing wood
            continue

        noise = cosmetic(tile, width)
        count = counts[(noise >> 8) % len(counts)]

        type_arr[tile] = TREE_TYPE_BYTE
        m1[tile] = TREE_M1
        m2[tile] = TREE_M2
        m3[tile] = tree_types[noise % n_types]
        m4[tile] = 0
        m5[tile] = tree_m5(count)
        m6[tile] = 0
        m7[tile] = 0
        m8[tile] = 0

        by_count[count] = by_count.get(count, 0) + 1
        placed += 1

    return TreeResult(placed=placed, skipped_occupied=occupied,
                      skipped_void=void, by_count=by_count)