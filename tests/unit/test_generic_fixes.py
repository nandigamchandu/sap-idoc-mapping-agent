"""Behaviour that must hold for any package: value types, segment paths and variable wording."""

from app.agent.accumulate import find_accumulations
from app.agent.rows import FieldInfo, _replace_value, segment_path
from app.agent.workbook import readable
from app.models.flow import (
    BranchStep,
    LoopStep,
    MapBlock,
    MapCopy,
    MapInvoke,
    MapStep,
    SequenceStep,
    SourceLocation,
)
from app.parsers.is_values_parser import parse_values_bytes


def test_boxed_values_and_lists_are_read() -> None:
    xml = b'<Values><Boolean name="flag">true</Boolean><list name="table"><value>a</value></list></Values>'

    assert parse_values_bytes(xml, source_file="node.ndf") == {"flag": "true", "table": ["a"]}


def test_nested_segment_shows_the_segments_that_hold_it() -> None:
    nested = FieldInfo(record="E1CHILD", name="F", path="DOC/IDOC/E1PARENT/E1CHILD/F")
    plain = FieldInfo(record="header", name="F", path="doc/header/F")

    assert segment_path(nested) == "E1PARENT/E1CHILD"
    assert segment_path(plain) == "header"


def test_variable_is_replaced_only_where_its_value_is_used() -> None:
    text = "count = count, id = 'count', total/count"

    assert _replace_value(text, "count", "X") == "count = X, id = 'count', total/count"


def test_loop_syntax_is_worded() -> None:
    assert readable("lines[%$iteration%-1]/number") == "number of the current lines entry"
    assert readable("lines[%$iteration%]/number") == "number of the next lines entry"
    assert readable("$iteration = '1'") == "this is the first pass of the loop"


def test_value_built_up_in_a_loop_is_recognised_by_its_shape() -> None:
    at = SourceLocation(source_file="flow.xml", xpath="/")

    def copy(source: str, target: str) -> MapCopy:
        return MapCopy(from_path=source, to_path=target, location=at)

    first = MapStep(
        label="$null", map=MapBlock(mode="STANDALONE", operations=[copy("/in/item", "/all")]), location=at
    )
    call = MapInvoke(
        service="any:join",
        input_ops=[copy("/all", "/a"), copy("/in/item", "/b")],
        output_ops=[copy("/out", "/all")],
        location=at,
    )
    more = SequenceStep(
        label="$default",
        location=at,
        children=[MapStep(map=MapBlock(mode="STANDALONE", operations=[call]), location=at)],
    )
    loop = LoopStep(location=at, children=[BranchStep(switch="/all", children=[first, more], location=at)])

    found = list(find_accumulations([loop]))

    assert [(a.variable, a.item, a.arguments) for a in found] == [
        ("all", "in/item", (("a", "the value so far"), ("b", "in/item")))
    ]
