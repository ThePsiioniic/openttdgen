from __future__ import annotations

from ..map.dem import DEMError
from ..openttd.tiles import MP_HOUSE, MP_ROAD


def apply_levels(savegame, levels: list[int]) -> dict:
    tiles = savegame.map
    if tiles.num_tiles != len(levels):
        raise DEMError("scenario has %d tiles but the field has %d"
                       % (tiles.num_tiles, len(levels)))
    heights = tiles.height
    changed = 0
    for tile, level in enumerate(levels):
        if heights[tile] != level:
            heights[tile] = level
            changed += 1
    return {"changed": changed, "min": min(levels), "max": max(levels)}


def slope_report(savegame, levels: list[int], size_x: int, size_y: int) -> dict:
    tiles = savegame.map
    counts = {"house_sloped": 0, "house_total": 0,
              "road_sloped": 0, "road_total": 0, "steep": 0}
    for y in range(size_y - 1):
        row = y * size_x
        for x in range(size_x - 1):
            tile = row + x
            corners = (levels[tile], levels[tile + 1],
                       levels[tile + size_x], levels[tile + size_x + 1])
            spread = max(corners) - min(corners)
            if spread > 2:
                counts["steep"] += 1
            kind = (tiles.type[tile] >> 4) & 0x0F
            if kind == MP_HOUSE:
                counts["house_total"] += 1
                if spread:
                    counts["house_sloped"] += 1
            elif kind == MP_ROAD:
                counts["road_total"] += 1
                if spread:
                    counts["road_sloped"] += 1
    return counts


def neighborhood(tiles, size_x: int, total: int, radius: int = 2) -> set:
    """The given tiles plus everything within radius, clipped to the map."""
    out: set[int] = set()
    for tile in tiles:
        x = tile % size_x
        for dy in range(-radius, radius + 1):
            row = tile + dy * size_x
            for dx in range(-radius, radius + 1):
                nx = x + dx
                if 0 <= nx < size_x:
                    spot = row + dx
                    if 0 <= spot < total:
                        out.add(spot)
    return out


def flatten_tiles(levels: list[int], tiles, size_x: int,
                  rounds: int = 6, max_step: int = 1, stats=None) -> int:
    """Drop each tile's corners to their lowest, then repair slopes.

    Returns the number of corners moved.
    """
    total = len(levels)
    flattened = 0
    for _ in range(rounds):
        moved = 0
        touched: set[int] = set()
        for tile in tiles:
            corners = (tile, tile + 1, tile + size_x, tile + size_x + 1)
            if corners[-1] >= total:
                continue
            lowest = min(levels[c] for c in corners)
            for c in corners:
                if levels[c] != lowest:
                    levels[c] = lowest
                    moved += 1
                    touched.add(c)
        flattened += moved
        if moved == 0:
            break
        # Only the moved corners can have stranded a neighbor.
        enforce_slope_limit(levels, size_x, max_step, seeds=touched, stats=stats)
    return flattened


def count_slope_breaks(levels: list[int], size_x: int, size_y: int,
                       max_step: int = 1) -> int:
    """Adjacent pairs, diagonals included, differing by more than max_step."""
    breaks = 0
    for y in range(size_y - 1):
        row = y * size_x
        for x in range(size_x - 1):
            here = levels[row + x]
            if (abs(here - levels[row + x + 1]) > max_step
                    or abs(here - levels[row + size_x + x]) > max_step
                    or abs(here - levels[row + size_x + x + 1]) > max_step):
                breaks += 1
    return breaks


def enforce_slope_limit(levels: list[int], size_x: int, max_step: int = 1,
                        seeds=None, stats=None) -> int:
    """Lower tiles until none is more than max_step above a neighbor.

    seeds limits the first pass.
    """
    total = len(levels)
    steps = (1, -1, size_x, -size_x,
             size_x + 1, size_x - 1, -size_x + 1, -size_x - 1)
    changed = 0
    visited = 0
    passes = 0
    pending = set(range(total)) if seeds is None else {
        t for t in seeds if 0 <= t < total}

    while pending:
        visited += len(pending)
        passes += 1
        nxt: set[int] = set()
        for tile in pending:
            x = tile % size_x
            here = levels[tile]
            lowest = here
            for step in steps:
                other = tile + step
                if other < 0 or other >= total:
                    continue
                if abs(other % size_x - x) > 1:      # wrapped past a row end
                    continue
                value = levels[other]
                lowest = min(lowest, value)
            if here - lowest > max_step:
                levels[tile] = lowest + max_step
                changed += 1
                for step in steps:
                    other = tile + step
                    if 0 <= other < total and abs(other % size_x - x) <= 1:
                        nxt.add(other)
        pending = nxt
    if stats is not None:
        stats["visited"] = stats.get("visited", 0) + visited
        stats["rounds"] = stats.get("rounds", 0) + passes
    return changed
