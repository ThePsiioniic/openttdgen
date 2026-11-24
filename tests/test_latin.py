from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openttdgen.localization.latin import latinize
from openttdgen.localization.pinyin_table import SYLLABLES, reading


# Readings

@pytest.mark.parametrize("char,expected", [
    ("中", "zhong"),
    ("北", "bei"),
    ("京", "jing"),
    ("绿", "lu"),      # lu:, folded to ASCII
    ("女", "nu"),      # nu:, likewise
])
def test_reading_is_toneless_ascii(char, expected) -> None:
    assert reading(char) == expected


def test_readings_are_plain_lowercase_ascii() -> None:
    assert all(s.isascii() and s.isalpha() and s.islower() for s in SYLLABLES)


# Names

@pytest.mark.parametrize("name,expected", [
    ("北京", "Beijing"),
    ("上海", "Shanghai"),
    ("石家庄", "Shijiazhuang"),
    # An apostrophe before a vowel-initial syllable, or Xi'an reads as Xian.
    ("西安", "Xi'an"),
    ("天安门", "Tian'anmen"),
    # Traditional characters carry readings too.
    ("龍山里", "Longshanli"),
])
def test_han_becomes_one_capitalized_word(name, expected) -> None:
    assert latinize(name) == expected


def test_full_width_punctuation_is_redrawn_in_ascii() -> None:
    got = latinize("率洲管理区（军垦农场）")
    assert got == "Luzhouguanliqu (Junkennongchang)"


def test_latin_around_han_keeps_its_own_spacing() -> None:
    assert latinize("G30高速") == "G30 Gaosu"
    assert latinize("高速G30") == "Gaosu G30"


@pytest.mark.parametrize("name", [
    "Shanghai", "Zürich", "Москва",
    "Αθήνα", "",
])
def test_a_name_with_no_han_is_returned_unchanged(name) -> None:
    assert latinize(name) == name