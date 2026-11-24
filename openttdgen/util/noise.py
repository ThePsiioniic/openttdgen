"""Cosmetic random bits from a repeating PERIOD x PERIOD table, so lzma compresses them.

Only for looks, such as random bits and tree species. Never for placement,
where the repeat would show.
"""
from __future__ import annotations

PERIOD = 64


def _mix(value: int) -> int:
    value = (value ^ 0x7F4A7C15) ^ (value >> 15)
    value = (value * 0x2C1B3C6D) & 0xFFFFFFFF
    value ^= value >> 12
    value = (value * 0x297A2D39) & 0xFFFFFFFF
    return value ^ (value >> 15)


_TABLE = [_mix(i) for i in range(PERIOD * PERIOD)]


def cosmetic(tile: int, width: int) -> int:
    return _TABLE[(tile // width % PERIOD) * PERIOD + tile % width % PERIOD]