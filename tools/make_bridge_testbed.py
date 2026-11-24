from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen.openttd.savegame import Savegame
from openttdgen.openttd.tiles import MP_CLEAR
from openttdgen.scenario.plant import plant_towns, reference_record
from openttdgen.scenario.roads import (
    OWNER_TOWN,
    ROAD_M3,
    ROAD_M8,
    ROAD_MINUS_X,
    ROAD_MINUS_Y,
    ROAD_PLUS_X,
    ROAD_PLUS_Y,
    ROAD_TYPE_BYTE,
    ROADSIDE_GRASS,
)
from openttdgen.scenario.terrain import apply_levels, count_slope_breaks, enforce_slope_limit
from openttdgen.scenario.towns import Town
from openttdgen.scenario.trees import (
    TEMPERATE_TREE_TYPES,
    TREE_GROWN,
    TREE_M1,
    TREE_M2,
    TREE_TYPE_BYTE,
)
from openttdgen.scenario.water import RIVER_M1, WATER_TYPE_BYTE
from openttdgen.util.noise import cosmetic

PAD_HEIGHT = 8
SEA_FLOOR = 1
PLATFORM = 7
SITE_GAP = 7
ROW_PITCH = 22
ORIGIN_X = 120
ORIGIN_Y = 120

MOUNTAIN_MAX = 22
BLEND_MARGIN = 60
EDGE_MARGIN = 40
CHANNEL_HALF = 8
ROAD_BUFFER = 2

# (label, kind, depth or hill height, gap widths)
ROWS = (
    ("notch", "dry", 1, (2, 3, 4, 5)),
    ("river", "water", 2, (4, 6, 8, 10, 12, 16, 20, 24)),
    ("ravine", "dry", 3, (6, 8, 10, 12, 16, 20)),
    ("gorge", "dry", 6, (12, 16, 20, 24)),
    ("bare-river", "water", 2, (6, 10, 16)),
    ("bare-ravine", "dry", 3, (8, 12, 18)),
    ("ridge", "tunnel", 6, (8, 12, 16, 20)),
)
NO_ROAD_ROWS = ("bare-river", "bare-ravine")


def mountain(x: int, y: int) -> float:
    h = (math.sin(x / 61.0) * math.cos(y / 73.0) * 0.55
         + math.sin(x / 29.0 + 1.3) * math.cos(y / 31.0 - 0.7) * 0.28
         + math.sin(x / 13.0 - 2.1) * math.cos(y / 17.0 + 0.4) * 0.12
         + math.sin(x / 7.0) * math.cos(y / 5.0) * 0.05)
    return (h + 1.0) / 2.0


def smoothstep(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


class Site:

    def __init__(self, label: str, kind: str, depth: int, width: int,
                 x0: int, y: int) -> None:
        self.label = label
        self.kind = kind
        self.depth = depth
        self.width = width
        self.x0 = x0
        self.y = y
        self.gap0 = x0 + PLATFORM
        self.gap1 = self.gap0 + width - 1
        self.x1 = self.gap1 + PLATFORM

    @property
    def span(self) -> int:
        return self.width + 1


def lay_out() -> list[Site]:
    sites = []
    for row, (label, kind, depth, widths) in enumerate(ROWS):
        y = ORIGIN_Y + row * ROW_PITCH
        x = ORIGIN_X
        for width in widths:
            site = Site(label, kind, depth, width, x, y)
            sites.append(site)
            x = site.x1 + SITE_GAP
    return sites


def carve(levels: list[int], size_x: int, sites: list[Site],
          channel: int) -> None:
    """Sink or raise each site one level per tile of distance.

    Keeps diagonals within the slope limit.
    """
    for site in sites:
        y0, y1 = site.y - channel, site.y + channel
        for y in range(y0, y1 + 1):
            row = y * size_x
            for x in range(site.gap0, site.gap1 + 1):
                edge = min(x - site.gap0, site.gap1 - x,
                           y - y0, y1 - y) + 1
                step = min(edge, site.depth)
                levels[row + x] = (PAD_HEIGHT + step if site.kind == "tunnel"
                                   else PAD_HEIGHT - step)


def is_flat(levels: list[int], size_x: int, tile: int) -> bool:
    here = levels[tile]
    return (levels[tile + 1] == here and levels[tile + size_x] == here
            and levels[tile + size_x + 1] == here)


def build_terrain(size_x: int, size_y: int, sites: list[Site]) -> list[int]:
    lo_x = ORIGIN_X - BLEND_MARGIN
    hi_x = max(s.x1 for s in sites) + BLEND_MARGIN
    lo_y = ORIGIN_Y - BLEND_MARGIN
    hi_y = ORIGIN_Y + (len(ROWS) - 1) * ROW_PITCH + BLEND_MARGIN

    levels = [0] * (size_x * size_y)
    for y in range(size_y):
        row = y * size_x
        dy = max(lo_y - y, y - hi_y, 0)
        # Slope down to the height 0 void ring, so the map edge is not a cliff.
        edge_y = min(y, size_y - 1 - y)
        for x in range(size_x):
            dx = max(lo_x - x, x - hi_x, 0)
            coast = smoothstep(min(x, size_x - 1 - x, edge_y) / float(EDGE_MARGIN))
            away = smoothstep(max(dx, dy) / float(BLEND_MARGIN)) * coast
            peak = SEA_FLOOR + mountain(x, y) * (MOUNTAIN_MAX - SEA_FLOOR)
            base = PAD_HEIGHT + away * (peak - PAD_HEIGHT)
            levels[row + x] = int(round(SEA_FLOOR + coast * (base - SEA_FLOOR)))
    return levels


def lay_water(tiles, levels: list[int], sites: list[Site], channel: int) -> int:
    placed = 0
    for site in sites:
        if site.kind != "water":
            continue
        floor = PAD_HEIGHT - site.depth
        for y in range(site.y - channel, site.y + channel + 1):
            for x in range(site.gap0, site.gap1 + 1):
                tile = tiles.index(x, y)
                # Water only where all four corners are on the floor. The rest is bank.
                if levels[tile] != floor or not is_flat(levels, tiles.size_x, tile):
                    continue
                tiles.type[tile] = WATER_TYPE_BYTE
                tiles.m1[tile] = RIVER_M1
                tiles.m2[tile] = 0
                tiles.m3[tile] = 0
                tiles.m4[tile] = cosmetic(tile, tiles.size_x) & 0xFF
                for name in ("m5", "m6", "m7", "m8"):
                    tiles.arrays[name][tile] = 0
                placed += 1
    return placed


def clear_region(tiles, box: tuple[int, int, int, int]) -> int:
    lo_x, lo_y, hi_x, hi_y = box
    cleared = 0
    for y in range(lo_y, hi_y + 1):
        for x in range(lo_x, hi_x + 1):
            tile = tiles.index(x, y)
            if tiles.type[tile] == (MP_CLEAR << 4):
                continue
            tiles.make_clear(tile)
            cleared += 1
    return cleared


def lay_roads(tiles, sites: list[Site]) -> int:
    wanted = set()
    for site in sites:
        if site.label in NO_ROAD_ROWS:
            continue
        # Stop short of the bank, since a dead end stub on the slope misdraws.
        for x in range(site.x0, site.gap0 - ROAD_BUFFER + 1):
            wanted.add(tiles.index(x, site.y))
        for x in range(site.gap1 + ROAD_BUFFER, site.x1 + 1):
            wanted.add(tiles.index(x, site.y))

    width = tiles.size_x
    for tile in sorted(wanted):
        bits = 0
        for step, bit in ((-1, ROAD_MINUS_X), (1, ROAD_PLUS_X),
                          (-width, ROAD_MINUS_Y), (width, ROAD_PLUS_Y)):
            if tile + step in wanted:
                bits |= bit
        tiles.type[tile] = ROAD_TYPE_BYTE
        tiles.m1[tile] = OWNER_TOWN
        tiles.m2[tile] = 0
        tiles.m3[tile] = ROAD_M3
        tiles.m4[tile] = 0
        tiles.m5[tile] = bits
        tiles.m6[tile] = ROADSIDE_GRASS
        tiles.m7[tile] = 0
        tiles.m8[tile] = ROAD_M8
    return len(wanted)


def plant_trees(tiles, density: int, keep_clear: tuple[int, int, int, int]) -> int:
    planted = 0
    types = TEMPERATE_TREE_TYPES
    lo_x, lo_y, hi_x, hi_y = keep_clear
    width = tiles.size_x
    for tile in range(tiles.num_tiles):
        if tiles.type[tile] != (MP_CLEAR << 4):
            continue
        if tiles.height[tile] < PAD_HEIGHT + 2:
            continue  # trees on the mountains only, so the testbed stays clear
        x, y = tile % width, tile // width
        # Ridges are this high too, and tunnel mouths need bare ground.
        if lo_x <= x <= hi_x and lo_y <= y <= hi_y:
            continue
        noise = cosmetic(tile, tiles.size_x)
        if noise % 100 >= density:
            continue
        tiles.type[tile] = TREE_TYPE_BYTE
        tiles.m1[tile] = TREE_M1
        tiles.m2[tile] = TREE_M2
        tiles.m3[tile] = types[noise % len(types)]
        tiles.m4[tile] = 0
        tiles.m5[tile] = ((noise >> 5) % 4) << 6 | TREE_GROWN
        tiles.m6[tile] = 0
        tiles.m7[tile] = 0
        tiles.m8[tile] = 0
        planted += 1
    return planted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a scenario of flat pads separated by rivers, "
                    "ravines and ridges, so bridges and tunnels can be drawn "
                    "in the editor and their tile encoding read back.")
    parser.add_argument("out", nargs="?", default="bridge_testbed.scn")
    parser.add_argument("--template", default="templates/empty.scn")
    parser.add_argument("--reference",
                        help="scenario to clone the CITY record from instead "
                             "of the built-in one")
    parser.add_argument("--channel", type=int, default=CHANNEL_HALF,
                        help="half-length of each river or ravine across the "
                             "road, in tiles (default %d)" % CHANNEL_HALF)
    parser.add_argument("--trees", type=int, default=22,
                        help="percent of mountain tiles to plant (0 for none)")
    args = parser.parse_args(argv)

    sites = lay_out()
    sg = Savegame.load(args.template)
    tiles = sg.map
    span_x = max(s.x1 for s in sites)
    span_y = ORIGIN_Y + (len(ROWS) - 1) * ROW_PITCH
    if span_x + BLEND_MARGIN >= tiles.size_x or span_y + BLEND_MARGIN >= tiles.size_y:
        print("template is %dx%d, too small for the layout (needs %dx%d)"
              % (tiles.size_x, tiles.size_y, span_x + BLEND_MARGIN,
                 span_y + BLEND_MARGIN), file=sys.stderr)
        return 1

    levels = build_terrain(tiles.size_x, tiles.size_y, sites)
    for tile in range(tiles.num_tiles):
        if tiles.is_void(tile):
            levels[tile] = 0
    # Fix rounding steps before carving. The repair only lowers, so it would
    # eat the pads.
    fixed = enforce_slope_limit(levels, tiles.size_x)
    carve(levels, tiles.size_x, sites, args.channel)

    breaks = count_slope_breaks(levels, tiles.size_x, tiles.size_y)
    if breaks:
        print("refusing to write: %d tiles break the one-level slope limit"
              % breaks, file=sys.stderr)
        return 1
    info = apply_levels(sg, levels)
    print("terrain  : levels %d..%d, %d tiles changed, %d settled, 0 slope breaks"
          % (info["min"], info["max"], info["changed"], fixed))

    town = Town(name="Bridgeton", kind="town", is_city=False, size="small",
                grid_x=ORIGIN_X - 40, grid_y=ORIGIN_Y - 40,
                tile=tiles.index(ORIGIN_X - 40, ORIGIN_Y - 40),
                lon=0.0, lat=0.0, population=500)
    reference = (reference_record(Savegame.load(args.reference))
                 if args.reference else None)
    planted = plant_towns(sg, [town], template=reference)
    print("towns    : %d (roads belong to it)" % planted.towns)

    testbed = (ORIGIN_X - 4, ORIGIN_Y - args.channel - 4,
               span_x + 4, span_y + args.channel + 4)
    print("cleared  : %d tiles the template already had here"
          % clear_region(tiles, testbed))
    print("roads    : %d tiles" % lay_roads(tiles, sites))
    print("water    : %d tiles" % lay_water(tiles, levels, sites, args.channel))
    if args.trees:
        print("trees    : %d tiles" % plant_trees(tiles, args.trees, testbed))

    sg.save(args.out)
    print("wrote %s (%.1f MB)"
          % (args.out, Path(args.out).stat().st_size / 1e6))

    print()
    print("%-12s %-6s %5s %5s  %-9s  %s"
          % ("row", "kind", "span", "depth", "left pad", "right pad"))
    for site in sites:
        print("%-12s %-6s %5d %5d  %4d,%-4d  %4d,%-4d"
              % (site.label, site.kind, site.span, site.depth,
                 site.gap0 - 1, site.y, site.gap1 + 1, site.y))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())