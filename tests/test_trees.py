from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_houses import SIZE, make_scenario, masks_with, projection

from openttdgen.map.raster import Grid
from openttdgen.openttd.savegame import Savegame
from openttdgen.openttd.tiles import MP_TREES
from openttdgen.scenario.trees import (
    TEMPERATE_TREE_TYPES,
    TREE_GROWN,
    TREE_M1,
    TREE_M2,
    TREE_TYPE_BYTE,
    place_trees,
    tree_m5,
)

ROOT = Path(__file__).resolve().parents[1]
EMPTY_SCN = ROOT / "templates" / "empty.scn"
needs_reference = pytest.mark.skipif(not EMPTY_SCN.exists(),
                                     reason="empty.scn not present")


def masks_with_trees(proj, trees: Grid):
    masks = masks_with(proj, Grid(proj.size_x, proj.size_y))
    masks.trees = trees
    return masks


# The m5 split

def test_tree_m5_packs_count_and_growth() -> None:
    assert tree_m5(1, 3) == 3
    assert tree_m5(2, 3) == 67
    assert tree_m5(3, 3) == 131
    assert tree_m5(4, 3) == 195


# Placement

def test_tree_tile_matches_the_observed_encoding(tmp_path: Path) -> None:
    proj = projection()
    trees = Grid(SIZE, SIZE)
    trees.set(20, 20)
    sg = Savegame.load(make_scenario(tmp_path))
    result = place_trees(sg, masks_with_trees(proj, trees), proj)

    assert result.placed == 1
    m = sg.map
    tile = 20 * SIZE + 20
    assert m.tile_type(tile) == MP_TREES
    assert m.type[tile] == TREE_TYPE_BYTE == 0x40
    assert m.m1[tile] == TREE_M1 == 112
    assert m.m2[tile] == TREE_M2 == 48
    assert m.m3[tile] in TEMPERATE_TREE_TYPES
    assert m.m4[tile] == 0 and m.m6[tile] == 0
    assert m.m7[tile] == 0 and m.m8[tile] == 0
    assert m.m5[tile] & 7 == TREE_GROWN, "plant mature woodland, not saplings"


# The reference scenario

@needs_reference
def test_reference_trees_match_the_documented_encoding() -> None:
    sg = Savegame.load(EMPTY_SCN)
    m = sg.map
    tiles = [i for i in range(m.num_tiles) if m.tile_type(i) == MP_TREES]
    assert len(tiles) > 1000

    assert {m.type[i] for i in tiles} == {TREE_TYPE_BYTE}
    assert {m.m1[i] for i in tiles} == {TREE_M1}
    for name in ("m4", "m6", "m7", "m8"):
        assert {getattr(m, name)[i] for i in tiles} == {0}
    assert {m.m3[i] for i in tiles} == set(TEMPERATE_TREE_TYPES)
