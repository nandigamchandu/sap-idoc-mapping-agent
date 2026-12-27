"""Field-like words in a text the model wrote that do not occur in the evidence it was given."""

from __future__ import annotations

import re

_PATTERNS = (
    re.compile(r"[\w.$%@*\-\[\]]+(?:[/:][\w.$%@*\-\[\]]+)+"),  # paths and service names
    re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b"),  # ALL_CAPS
    re.compile(r"\b[a-zA-Z]+[a-z0-9]*[A-Z][A-Za-z0-9_]*\b"),  # camelCase
    re.compile(r"\b[A-Za-z]+_[A-Za-z0-9_]+\b"),  # snake_case
)
_QUOTED = re.compile(r"'([^']{1,60})'|\"([^\"]{1,60})\"")


def ungrounded_tokens(text: str, corpus: str) -> list[str]:
    found = {m.group(0).strip(".,;") for pattern in _PATTERNS for m in pattern.finditer(text)}
    found |= {m.group(1) or m.group(2) for m in _QUOTED.finditer(text)}
    return sorted(t for t in found if t and t not in corpus)
