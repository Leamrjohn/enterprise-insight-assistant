"""Shared text cleanup helpers."""

from __future__ import annotations

import re

# Control characters (keeping \t, \n, \r), zero-width, soft hyphen, BOM,
# bidi formatting/override/isolate, interlinear annotation, and tag characters.
_INVISIBLE_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"
    r"\u00ad\u061c\u180e"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f"
    r"\ufeff\ufff9-\ufffb"
    r"\U000e0000-\U000e007f]"
)


def strip_invisible_chars(text: str) -> str:
    """Remove invisible control, zero-width, BOM, and bidi override characters."""
    return _INVISIBLE_CHARS_RE.sub("", text)


def strip_invisible_if_str(value: object) -> object:
    """Strip invisible chars from string inputs while leaving other types untouched."""
    return strip_invisible_chars(value) if isinstance(value, str) else value
