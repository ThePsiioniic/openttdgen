from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen.util.noise import PERIOD, cosmetic


def test_cosmetic_bits_repeat_every_period_and_vary_within_it() -> None:
    width = 300
    tile = 7 * width + 11
    assert cosmetic(tile, width) == cosmetic(tile + PERIOD, width)
    assert cosmetic(tile, width) == cosmetic(tile + PERIOD * width, width)
    row = {cosmetic(tile + dx, width) & 0xFF for dx in range(PERIOD)}
    assert len(row) > PERIOD // 2
    column = {cosmetic(tile + dy * width, width) & 0xFF for dy in range(PERIOD)}
    assert len(column) > PERIOD // 2