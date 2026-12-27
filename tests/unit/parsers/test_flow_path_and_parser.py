from __future__ import annotations

from pathlib import Path

import pytest

from app.core.exceptions import ArtifactParseError
from app.models.flow import BranchStep, InvokeStep, LoopStep, MapCopy, MapDelete, MapInvoke, MapSet, MapStep
from app.parsers.flow_parser import iter_map_operations, parse_flow_xml
from app.parsers.flow_path import parse_path, template_references
from tests.flow_builder import (
    branch,
    copy,
    drop,
    flow_xml,
    invoke,
    loop,
    map_,
    sequence,
    set_,
    transformer,
)

# --- paths --------------------------------------------------------------------------------------


def test_coded_path_with_document_reference_and_indices() -> None:
    raw = (
        "/MU007_Canonicals_v1.v9.SyncItemMaster:SyncItemMaster;4;0;MU007_Canonicals_v1.v9.SyncItemMaster:SyncItemMaster"
        "/SyncItemMaster;2;0/DataArea;2;0/ItemMaster[0];2;1/ItemID[0];4;1;pkg.docs:ItemID/ID;1;0"
    )
    path = parse_path(raw)
    assert path.root == "MU007_Canonicals_v1.v9.SyncItemMaster:SyncItemMaster"
    assert path.segments[0].doc_ref == "MU007_Canonicals_v1.v9.SyncItemMaster:SyncItemMaster"
    assert path.segments[0].type_name == "recref"
    item = path.segments[3]
    assert (item.name, item.index, item.dim, item.type_name) == ("ItemMaster", 0, 1, "record")
    assert path.display_below_root == "SyncItemMaster/DataArea/ItemMaster[0]/ItemID[0]/ID"
    assert path.short_display == path.display_below_root  # document-type root dropped
    assert path.key[-2:] == ("ItemID", "ID")  # indices ignored for matching


def test_object_subtype_and_plain_paths() -> None:
    assert parse_path("/updateCount_STGTable;3.6;0").segments[0].type_name == "object"
    plain = parse_path("/IDOC_Canonical/ZMATMA05/IDOC/E1MARAM[2]/MATNR")
    assert plain.display == "IDOC_Canonical/ZMATMA05/IDOC/E1MARAM[2]/MATNR"
    assert plain.short_display == plain.display  # plain variable roots are kept
    assert parse_path("").segments == ()


def test_list_without_index_and_trailing_space_names_preserved() -> None:
    path = parse_path("/itemMaster_MARC;4;0;pkg:MARC/SKU ;2;1/SKU;1;0")
    assert path.segments[1].name == "SKU "  # distinct from the 'SKU' field inside it
    assert path.display_below_root == "SKU []/SKU"
    assert parse_path("/valueList[1];1;1").display == "valueList[1]"


def test_template_references() -> None:
    text = "Id %INTERFACE_ID% for %a/b% and %INTERFACE_ID% again"
    assert template_references(text) == ["INTERFACE_ID", "a/b"]


# --- flow parser --------------------------------------------------------------------------------


def _parse(tmp_path: Path, xml: str):  # type: ignore[no-untyped-def]
    path = tmp_path / "flow.xml"
    path.write_text(xml, encoding="utf-8")
    return parse_flow_xml(path, source_file="flow.xml", namespace="p.f:svc")


def test_parses_every_step_kind_with_locations(tmp_path: Path) -> None:
    service = _parse(
        tmp_path,
        flow_xml(
            map_(copy("a", "b"), set_("c", "X"), drop("a"), comment="first map"),
            invoke("pub.string:concat", [copy("b", "inString1")], [copy("value", "out")]),
            branch(map_(set_("z", "1"), name="A"), map_(name="$default"), switch="/b"),
            loop(sequence(map_(copy("x", "y")), name="inner"), in_array="/list"),
        ),
    )
    first, inv, br, lp = service.steps
    assert isinstance(first, MapStep) and first.comment == "first map"
    assert [type(o) for o in first.map.operations] == [MapCopy, MapSet, MapDelete]
    assert first.location.xpath == "/FLOW/MAP"
    assert first.location.line == 2
    assert isinstance(inv, InvokeStep) and inv.service == "pub.string:concat"
    assert inv.input_map is not None and inv.output_map is not None
    assert isinstance(br, BranchStep) and br.switch == "/b"
    assert [c.label for c in br.children] == ["A", "$default"]
    assert isinstance(lp, LoopStep) and lp.in_array == "/list"
    assert service.flow_version == "3.0"


def test_mapset_string_structured_and_variables(tmp_path: Path) -> None:
    service = _parse(
        tmp_path,
        flow_xml(
            map_(
                set_("s", "plain"),
                set_("t", "%x%-%y%", variables=True),
                set_("table", [["BW", "CC"], ["A", "B"]]),
            )
        ),
    )
    step = service.steps[0]
    assert isinstance(step, MapStep)
    plain, template, table = step.map.operations
    assert isinstance(plain, MapSet) and plain.value == "plain" and not plain.variables
    assert isinstance(template, MapSet) and template.variables and template.value == "%x%-%y%"
    assert isinstance(table, MapSet) and table.value is None
    assert table.structured_value == [["BW", "CC"], ["A", "B"]]


def test_transformer_and_operation_iteration(tmp_path: Path) -> None:
    service = _parse(
        tmp_path,
        flow_xml(
            map_(transformer("pub.string:tokenize", [copy("id", "inString")], [copy("valueList[1]", "k")]))
        ),
    )
    step = service.steps[0]
    assert isinstance(step, MapStep)
    (t,) = step.map.operations
    assert isinstance(t, MapInvoke) and t.service == "pub.string:tokenize"
    assert len(list(iter_map_operations(service.steps))) == 3


def test_disabled_flags(tmp_path: Path) -> None:
    service = _parse(tmp_path, flow_xml(map_(copy("a", "b", disabled=True), disabled=True)))
    step = service.steps[0]
    assert step.disabled
    assert isinstance(step, MapStep) and step.map.operations[0].disabled


@pytest.mark.parametrize(
    ("xml", "message"),
    [
        ('<FLOW VERSION="3.0"><UNKNOWNSTEP/></FLOW>', "Unsupported flow element <UNKNOWNSTEP>"),
        ('<FLOW VERSION="3.0"><MAP MODE="STANDALONE"><MAPMOVE/></MAP></FLOW>', "Unsupported map operation"),
        (
            '<FLOW VERSION="3.0"><INVOKE SERVICE="s"><MAP MODE="WEIRD"/></INVOKE></FLOW>',
            "Unexpected MAP MODE",
        ),
        ('<FLOW VERSION="3.0"><INVOKE/></FLOW>', "without SERVICE"),
        ("<NOTFLOW/>", "Expected <FLOW> root"),
    ],
)
def test_unknown_constructs_fail_loudly(tmp_path: Path, xml: str, message: str) -> None:
    with pytest.raises(ArtifactParseError, match=message):
        _parse(tmp_path, xml)
