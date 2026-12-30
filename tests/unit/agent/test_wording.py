"""Wording rules of the mapping sheet. Names are made up: the rules depend on structure only."""

import pytest

from app.agent.rows import Candidate, _copy_kind, _without_parent_checks
from app.agent.workbook import _with_fallback, readable
from app.models.flow import SourceLocation
from app.models.mapping import FieldMapping, MappingType
from app.parsers.flow_lineage import Choice, Constant, OpRef, SourceRef, _alternatives
from app.parsers.flow_path import parse_path


@pytest.mark.parametrize(
    ("condition", "kept"),
    [
        ("ORDER/LINE is not null", ""),
        ("ORDER/LINE (from ORDER/LINE) is not null", ""),
        ("ORDER/LINE is not null AND ORDER/KIND = 'A'", "ORDER/KIND = 'A'"),
        ("ORDER/OTHER is not null", "ORDER/OTHER is not null"),
        ("ORDER/LINE/QTY is not null", "ORDER/LINE/QTY is not null"),
        ("ORDER/LINE is null", "ORDER/LINE is null"),
    ],
)
def test_only_the_check_of_a_parent_segment_is_dropped(condition: str, kept: str) -> None:
    assert _without_parent_checks(condition, ["ORDER/LINE/QTY"]) == kept


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("A/B (from A/B) is not null", "A/B is not null"),
        ("tmp (from A/B) = 'x' or tmp = 'y'", "A/B = 'x' or A/B = 'y'"),
        ("tmp (= output 'o' of service p:s for '1') is null", "output 'o' of service p:s for '1' is null"),
        ("A/tmp = 'tmp' and tmp (from C/D) = 'z'", "A/tmp = 'tmp' and C/D = 'z'"),
    ],
)
def test_temporary_variables_are_named_by_their_source(text: str, shown: str) -> None:
    assert readable(text) == shown


def _mapping(kind: MappingType) -> FieldMapping:
    # Only the type matters to the rule; the other fields are not validated.
    return FieldMapping.model_construct(mapping_type=kind)


def test_an_unchanged_value_is_a_direct_copy() -> None:
    m = _mapping(MappingType.TRANSFORMATION)
    assert _copy_kind(m, "REC/F", ["REC/F"], "") is MappingType.DIRECT
    assert _copy_kind(m, "REC/F", ["REC/F"], "x = 1") is MappingType.CONDITIONAL
    assert _copy_kind(m, "REC/F in upper case", ["REC/F"], "") is MappingType.TRANSFORMATION


def _candidate(logic: str, condition: str) -> Candidate:
    return Candidate(logic, condition, [], MappingType.CONDITIONAL, None, [], [], False)


def test_convert_or_keep_is_one_sentence() -> None:
    converted = "R/F translated with object 'X'"
    pair = [
        _candidate("R/F", f"tmp (= {converted}) is null"),
        _candidate(converted, f"tmp (= {converted}) is not null"),
    ]
    assert _with_fallback(pair) == f"{converted}; R/F unchanged when that gives no value"
    assert _with_fallback([pair[0], _candidate("R/G", "a is not null")]) is None


def test_a_code_or_the_field_is_explained() -> None:
    op = OpRef(SourceLocation(source_file="f", xpath="p"), "s")
    value = Choice(
        (
            ('%REC/site% = "A1"', Constant("Z9", op)),
            ("none of the preceding conditions hold (x)", SourceRef(parse_path("REC/site"), True)),
        )
    )
    assert _alternatives(value) == "'Z9' when site = \"A1\", otherwise REC/site"
