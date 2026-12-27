"""Wording of the transformation logic."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.parsers.flow_lineage import Call, CallOutput, Constant
from app.parsers.flow_path import parse_path
from app.parsers.logic_text import describe
from app.parsers.mapping_rules import MappingRules


@pytest.mark.parametrize(
    ("index", "expected"),
    [
        (0, "text of 'A' before the first '-' (the whole value when it has no '-')"),
        (1, "text of 'A' after the first '-', up to the next '-' if any (empty when it has no '-')"),
        (2, "piece 3 of 'A', split at '-' (empty when it has fewer pieces)"),
    ],
)
def test_a_split_says_which_piece_and_what_happens_without_the_separator(index: int, expected: str) -> None:
    op = MagicMock()
    call = Call(
        "pub.string:tokenize",
        (("inString", Constant("A", op)), ("delim", Constant("-", op))),
        MagicMock(),
        True,
    )
    assert describe(CallOutput(call, parse_path(f"valueList[{index}]"), False), MappingRules()) == expected
