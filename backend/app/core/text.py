"""Shared text cleanup helpers."""

from __future__ import annotations

import re

_EMOJI_CHAR = r"\u2190-\u2bff\ufe0f\U0001f000-\U0001faff"
_LINE_BREAK_CONTROLS_RE = re.compile(r"[\x0b\x0c\x85]")

# Control characters (keeping \t, \n, \r; turning \x0b/\x0c/\x85 into \n),
# zero-width/filler, soft hyphen, BOM, bidi formatting/override/isolate,
# interlinear annotation, tag characters, and U+200D outside emoji sequences.
# Variation selectors (\ufe00-\ufe0f, \U000e0100-\U000e01ef) are preserved.
_INVISIBLE_CHARS_RE = re.compile(
    r"[\x00-\x08\x0e-\x1f\x7f-\x84\x86-\x9f"
    r"\u00ad\u034f\u061c\u115f\u1160\u180e"
    r"\u200b\u200c\u200e\u200f\u202a-\u202e\u2060-\u206f"
    r"\u2800\u3164\ufeff\uffa0\ufff9-\ufffb"
    r"\U000e0000-\U000e007f]"
    rf"|(?<![{_EMOJI_CHAR}])\u200d|\u200d(?![{_EMOJI_CHAR}])"
)
_ORPHAN_VARIATION_SELECTORS_RE = re.compile(
    r"(?<!\S)[\ufe00-\ufe0f\U000e0100-\U000e01ef]"
    r"[\ufe00-\ufe0f\U000e0100-\U000e01ef\u200d]*"
)


def strip_invisible_chars(text: str) -> str:
    """Remove invisible chars while keeping line breaks and emoji ZWJ sequences."""
    cleaned = _INVISIBLE_CHARS_RE.sub("", _LINE_BREAK_CONTROLS_RE.sub("\n", text))
    return _ORPHAN_VARIATION_SELECTORS_RE.sub("", cleaned)


def strip_invisible_if_str(value: object) -> object:
    """Strip invisible chars from string inputs while leaving other types untouched."""
    return strip_invisible_chars(value) if isinstance(value, str) else value
