from __future__ import annotations

from .pinyin_table import reading

NEEDS_APOSTROPHE = ("a", "e", "o")

# Full-width and CJK punctuation, mapped to what a Latin font can draw.
PUNCTUATION = {
    "　": " ", "（": " (", "）": ")", "、": ", ",
    "。": ". ", "，": ", ", "：": ": ", "；": "; ",
    "！": "!", "？": "?", "「": '"', "」": '"',
    "『": '"', "』": '"', "【": " (", "】": ")",
    "－": "-", "‐": "-", "–": "-", "—": "-",
    "・": " ", "·": " ",
}


def _word(syllables: list[str]) -> str:
    word = syllables[0]
    for syllable in syllables[1:]:
        if syllable.startswith(NEEDS_APOSTROPHE):
            word += "'"
        word += syllable
    return word[:1].upper() + word[1:]


def latinize(name: str) -> str:
    out: list[str] = []
    run: list[str] = []
    was_pinyin = False
    found = False

    for char in name:
        syllable = reading(char)
        if syllable is not None:
            run.append(syllable)
            found = True
            continue
        if run:
            if out and out[-1][-1:].isalnum():
                out.append(" ")
            out.append(_word(run))
            run = []
            was_pinyin = True
        replacement = PUNCTUATION.get(char)
        if replacement is not None:
            out.append(replacement)
        else:
            if was_pinyin and char.isalnum():
                out.append(" ")
            out.append(char)
        was_pinyin = False

    if run:
        if out and out[-1][-1:].isalnum():
            out.append(" ")
        out.append(_word(run))

    if not found:
        return name
    return " ".join("".join(out).split())