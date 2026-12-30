"""Wording rules of the mapping sheet. Names are made up: the rules depend on structure only."""

import pytest

from app.agent.rows import (
    Candidate,
    FieldInfo,
    Row,
    _copy_kind,
    _named_fields,
    _one_exception,
    _telling_values,
    _without_opposites,
    _without_parent_checks,
)
from app.agent.workbook import _state_once, _with_fallback, readable
from app.models.flow import SourceLocation
from app.models.mapping import FieldMapping, MappingType
from app.parsers.flow_lineage import (
    Call,
    CallOutput,
    Choice,
    Constant,
    OpRef,
    SourceRef,
    _alternatives,
    _filled_variable,
    _only_source,
)
from app.parsers.flow_path import parse_path
from app.parsers.logic_text import describe_tested
from app.parsers.mapping_extractor import _all_of
from app.parsers.mapping_rules import MappingRules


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
        ("tmp (= output 'o' of service p:s for '1') is null", "'o' returned by s for '1' is null"),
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


def test_a_reused_variable_is_not_given_one_of_its_sources() -> None:
    text = "tmp (= output 'o' of service p:s) is not null and tmp (from C/D) is not null"
    assert readable(text) == "'o' returned by s is not null and C/D is not null"


def test_an_or_inside_nested_conditions_is_bracketed() -> None:
    assert _all_of(("k = 'a' || k = 'b'", "s = '2'")) == "(k = 'a' || k = 'b') AND s = '2'"
    assert _all_of(("k = 'a or b'", "s = '2'")) == "k = 'a or b' AND s = '2'"
    assert _all_of(("k = 'a' || k = 'b'",)) == "k = 'a' || k = 'b'"


def test_blank_tests_of_one_variable_name_that_variable() -> None:
    assert _filled_variable([r"%v% ==/^\s*$/ || %v% == $null"]) == "v"
    assert _filled_variable([r"%v% == $null", r"%w% == $null"]) is None
    assert _filled_variable(["%v% == 'x'"]) is None


def test_a_variable_that_holds_one_field_or_nothing_is_that_field() -> None:
    field = SourceRef(parse_path("REC/F"), True)
    assert _only_source(Choice((("a", field), ("b", None)))) == parse_path("REC/F")
    other = SourceRef(parse_path("REC/G"), True)
    assert _only_source(Choice((("a", field), ("b", other)))) is None


def test_the_same_value_whether_or_not_a_field_is_null_has_no_such_condition() -> None:
    merged = _without_opposites(
        [_candidate("L", "n > 0 AND x is not null"), _candidate("L", "n > 0 AND x is null")]
    )
    assert [c.condition for c in merged] == ["n > 0"]


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("flag (set when a = '1' or b has a value) is not null", "(a = '1' or b has a value)"),
        ("n (= number of entries in R/L) not in ('0')", "R/L has entries"),
        ("R/L (= output 'R/L' of service p.q:s) is null", "R/L is null"),
        ("x when a; '1' when none of the preceding conditions hold (a)", "x when a; otherwise '1'"),
        (
            "'Y' when a; 'N' when none of the preceding conditions hold (a) and b",
            "'Y' when a; 'N' when none of the preceding conditions hold (a) and b",
        ),
    ],
)
def test_flow_jargon_is_put_in_plain_words(text: str, shown: str) -> None:
    assert readable(text) == shown


def test_a_tested_result_cannot_be_read_as_its_last_input_being_tested() -> None:
    text = "output 'o' of service p:s for value REC/F or '1', size '13' is not null"
    assert readable(text) == "there is a 'o' from s (value REC/F or '1', size '13')"


def test_only_segment_fields_count_as_fields_read() -> None:
    assert _named_fields("E1ABC/FLD = '2' and a/b = 1") == ["E1ABC/FLD"]


def test_a_condition_of_a_whole_record_is_stated_once() -> None:
    def row(name: str) -> Row:
        info = FieldInfo(record="R", name=name)
        return Row(name, name, "T", info, "", [_candidate("x", "a = '1'")])

    result = _state_once([row("F1"), row("F2"), row("F3")], {})
    assert [note for _, note in result] == ["This record is written only when a = '1'", "", ""]
    assert all(not r.candidates[0].condition for r, _ in result)


def _written(value: str | None) -> list[tuple[str, FieldMapping]]:
    return [("s", FieldMapping.model_construct(constant_value=value))]


def test_a_repeated_record_is_named_by_the_value_that_tells_it_apart() -> None:
    groups = [{"R/A": _written("N"), "R/B": _written("ONE")}, {"R/A": _written("N"), "R/B": _written("TWO")}]
    assert _telling_values(["R/A", "R/B"], groups) == ["ONE", "TWO"]
    assert _telling_values(["R/A"], groups) == []


def test_otherwise_is_only_said_when_every_path_has_a_value() -> None:
    other = "none of the preceding conditions hold"
    a, b = f"{other} (a)", f"{other} (b)"
    parts = [("'Y'", "a AND b"), ("'N'", f"a AND {b}"), ("'N'", f"{a} AND {b}")]
    complete = [*parts, ("'N'", f"{a} AND b")]
    assert _one_exception(complete) == [("'Y'", "a AND b"), ("'N'", other)]
    assert _one_exception(parts) == parts  # "not a, but b" leaves the field unwritten


def test_a_tested_service_result_names_the_data_that_went_in() -> None:
    op = OpRef(SourceLocation(source_file="f", xpath="p"), "s")
    value = Choice((("c", SourceRef(parse_path("REC/F"), True)), ("d", Constant("1", op))))
    call = Call("p:pad", (("value", value), ("size", Constant("13", op))), op, True)
    output = CallOutput(call, parse_path("out"), inferred=False)
    assert describe_tested(output, MappingRules()) == (
        "output 'out' of service p:pad for value REC/F or '1', size '13'"
    )
