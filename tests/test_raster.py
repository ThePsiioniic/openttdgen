from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen.map.raster import (
    Grid,
    fill_rings,
    stamp_bounds,
)


def square(x0, y0, x1, y1):
    """A closed ring."""
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]


def set_cells(grid: Grid) -> set[tuple[int, int]]:
    return {(i % grid.width, i // grid.width)
            for i, v in enumerate(grid.data) if v}


# Polygon fill


def test_fill_respects_holes() -> None:
    g = Grid(12, 12)
    fill_rings(g, [square(1, 1, 10, 10), square(4, 4, 7, 7)])
    cells = set_cells(g)
    assert (2, 2) in cells
    assert (5, 5) not in cells, "hole should stay empty"
    assert (4, 4) not in cells and (6, 6) not in cells
    assert len(cells) == 9 * 9 - 3 * 3


def test_fill_clips_outside_the_grid() -> None:
    g = Grid(8, 8)
    fill_rings(g, [square(-20, -20, 3, 3)])
    assert set_cells(g) == {(x, y) for x in range(3) for y in range(3)}

    far = Grid(8, 8)
    fill_rings(far, [square(100, 100, 120, 120)])
    assert far.count_nonzero() == 0


# Stamping

def test_stamp_always_marks_at_least_one_tile() -> None:
    g = Grid(16, 16)
    stamp_bounds(g, 4.3, 4.3, 4.7, 4.7)
    assert set_cells(g) == {(4, 4)}


# Persistence


def test_save_load_roundtrip(tmp_path: Path) -> None:
    g = Grid(37, 19)
    g.fill_rect(3, 4, 20, 15, 3)
    path = tmp_path / "m.grid"
    g.save(path)
    back = Grid.load(path)
    assert (back.width, back.height) == (37, 19)
    assert back.data == g.data


# Erosion


def test_strict_erosion_peels_one_ring() -> None:
    from openttdgen.map.raster import erode
    g = Grid(9, 9)
    g.fill_rect(3, 3, 6, 6)
    assert erode(g, 1, min_neighbors=8).count_nonzero() == 1
    assert erode(g, 2, min_neighbors=8).count_nonzero() == 0

# Thinning


def test_thinning_narrows_a_two_wide_street() -> None:
    from openttdgen.map.raster import count_blocks, thin_blocks
    g = Grid(20, 20)
    for x in range(3, 17):
        g.set(x, 9)
        g.set(x, 10)
    out, removed = thin_blocks(g)
    assert count_blocks(out) == 0
    assert removed > 0
    cells = set_cells(out)
    for x, y in cells:
        assert any((x + dx, y + dy) in cells
                   for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))), \
            "thinning must not strand a tile"


# Clusters

def test_small_clusters_finds_runs_under_the_threshold() -> None:
    from openttdgen.map.raster import small_clusters
    g = Grid(20, 20)
    for x in range(2, 14):          # a 12-tile street
        g.set(x, 2)
    g.set(5, 10)                    # a lone tile
    g.set(8, 10)                    # a pair
    g.set(9, 10)

    strays = {10 * 20 + 5, 10 * 20 + 8, 10 * 20 + 9}
    street = {2 * 20 + x for x in range(2, 14)}

    assert small_clusters(g, 2) == [10 * 20 + 5], "only the lone tile"
    assert set(small_clusters(g, 4)) == strays, "the pair goes too"
    assert set(small_clusters(g, 12)) == strays, \
        "the street is exactly at the threshold and stays"
    assert set(small_clusters(g, 13)) == strays | street, \
        "one over, and the street goes with them"


def test_small_clusters_counts_corner_touches_as_separate() -> None:
    """Road pieces join along tile edges, so a corner touch is two networks."""
    from openttdgen.map.raster import small_clusters
    g = Grid(8, 8)
    g.set(2, 2)
    g.set(3, 3)                     # touches (2,2) only at a corner
    assert len(small_clusters(g, 2)) == 2

    g.set(3, 2)                     # bridge them into one run of three
    assert small_clusters(g, 3) == []


def test_thinning_keeps_the_network_connected() -> None:
    """A corridor may be narrowed but must not be cut in two."""
    from openttdgen.map.raster import thin_blocks
    g = Grid(24, 24)
    g.fill_rect(2, 10, 22, 12)          # a two-wide corridor
    out, _ = thin_blocks(g)
    cells = set_cells(out)
    stack, seen = [next(iter(cells))], {next(iter(cells))}
    while stack:
        x, y = stack.pop()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            n = (x + dx, y + dy)
            if n in cells and n not in seen:
                seen.add(n)
                stack.append(n)
    assert seen == cells, "the corridor was cut into pieces"
    assert min(x for x, _ in cells) <= 3 and max(x for x, _ in cells) >= 20


# Bridging corner touches


def test_bridge_makes_a_diagonal_run_four_connected() -> None:
    from openttdgen.map.raster import bridge_diagonals
    g = Grid(16, 16)
    for k in range(2, 12):
        g.set(k, k)
    bridge_diagonals(g)
    cells = set_cells(g)
    orphans = [c for c in cells
               if not any((c[0] + dx, c[1] + dy) in cells
                          for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)))]
    assert orphans == []
