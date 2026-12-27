"""Flat file schemas, and the header and trailer a scheduled service puts around the data."""

from __future__ import annotations

import base64
from pathlib import Path

import openpyxl
import pytest

from app.agent.integrations import find_integrations, pick
from app.agent.model import RulesModel
from app.agent.project import load_project
from app.agent.rows import Row, RowBuilder
from app.agent.runner import AgentRunner
from app.agent.skills_loader import load_skills
from app.agent.tools import RunState
from app.core.exceptions import ArtifactParseError
from app.parsers.idata_decoder import decode_idata
from tests.agent_package import package_files
from tests.conftest import make_settings
from tests.flow_builder import branch, copy, flow_xml, invoke, map_, set_
from tests.idata_encoder import encode, schema_node
from tests.package_builder import write_zip

TEMPLATE = Path(__file__).parents[3] / "templates" / "mapping_spec_template.xlsx"
SERVICE = (
    '<Values version="2.0"><value name="svc_type">flow</value>'
    '<record name="svc_sig" javaclass="com.wm.util.Values"/></Values>'
)
RECORD_TYPE = """<Values version="2.0"><record name="record" javaclass="com.wm.util.Values">
<value name="node_type">record</value><value name="field_type">record</value>
<array name="rec_fields" type="record" depth="1"><record javaclass="com.wm.util.Values">
<value name="node_type">record</value><value name="field_name">ITEM</value>
<value name="field_type">record</value><array name="rec_fields" type="record" depth="1">{}</array></record>
</array></record></Values>"""
FIELD = (
    '<record javaclass="com.wm.util.Values"><value name="node_type">record</value>'
    '<value name="field_name">{}</value><value name="field_type">string</value></record>'
)


def _files(*, shared_id: bool = True) -> dict[str, str]:
    """The shop package with one record in its target, a schema for it, and a scheduled sweep service."""
    files = package_files("")
    ns = "ns/Shop"
    fields = ("RECORD_ID", "SKU", "KIND")
    files[f"{ns}/docs/Record/node.ndf"] = RECORD_TYPE.format("".join(FIELD.format(n) for n in fields))
    files[f"{ns}/tgt/mapItemToRecord/flow.xml"] = flow_xml(
        map_(copy("Canon.docs:Item/ID", "Shop.docs:Record/ITEM/SKU"))
    )
    files[f"{ns}/docs/RecordSchema/node.ndf"] = schema_node(
        {
            "ITEM": [
                {"name": "RECORD_ID", "Offset": "0", "Length": "4"},
                {"name": "SKU", "Offset": "4", "Length": "18"},
                {"name": "KIND", "FixedValue": "STD", "BaseExtractor": {"Offset": "22", "Length": "3"}},
            ]
        },
        {"OFFSET": "0", "IDarray": ["ITEM"]},
    )
    interface = "SHOP_Item_File" if shared_id else "SHOP_Other_File"
    files[f"{ns}/tgt/processItem/flow.xml"] = flow_xml(
        map_(set_("interfaceID", "SHOP_Item_File")),
        invoke("Shop.tgt:mapItemToRecord", [], []),
        invoke("Files.staging:insert", [], []),
    )
    files[f"{ns}/ops/schedule/node.ndf"] = SERVICE
    files[f"{ns}/ops/schedule/flow.xml"] = flow_xml(
        invoke("Ops.jobs:create", [set_("id", interface), set_("job", "Shop.tgt:sweepFile")], [])
    )
    files[f"{ns}/tgt/sweepFile/node.ndf"] = SERVICE
    files[f"{ns}/tgt/sweepFile/flow.xml"] = flow_xml(
        invoke("Files.staging:read", [], []),
        invoke("Files.ids:next", [], []),
        branch(
            invoke(
                "Files.write:header",
                [
                    set_("header/HEAD/RECORD_ID", "HEAD"),
                    copy("runNumber", "header/HEAD/RUN"),
                    set_("log/program", "sweep"),
                    set_("log/step", "header"),
                ],
                [],
            ),
            switch="/mode",
        ),
        invoke(
            "Files.write:trailer",
            [set_("trailer/TAIL/RECORD_ID", "TAIL"), copy("runNumber", "trailer/TAIL/RUN")],
        ),
    )
    return files


def _build(tmp_path: Path, files: dict[str, str]) -> tuple[RunState, dict[str, Row]]:
    staging = tmp_path / "staging"
    staging.mkdir()
    project = load_project(
        [write_zip(tmp_path / "Shop.zip", dict(files))],
        staging,
        make_settings(),
    )
    chosen = pick(find_integrations(project), "processItem)")
    assert chosen is not None
    builder = RowBuilder(project, chosen)
    state = RunState(
        project=project,
        integration=chosen,
        rows=builder.build(),
        evidence=builder.evidence,
        skills=load_skills(),
        template=TEMPLATE,
        workbook=tmp_path / "Mapping.xlsx",
    )
    return state, {f"{r.target.record}/{r.target.name}": r for r in state.rows}


def test_idata_round_trip() -> None:
    value = {"a": "x" * 300, "b": ["x", None, {"a": "again", "n": "é"}], "c": "again"}
    assert decode_idata(encode(value), source_file="s") == value


@pytest.mark.parametrize(
    "data",
    [b"", b"\0" * 6, b"\0" * 6 + b"\x04\x09\0a", b"\0" * 6 + b"\x00\x05", b"\0" * 6 + b"\x77\x01"],
)
def test_damaged_definitions_are_refused(data: bytes) -> None:
    with pytest.raises(ArtifactParseError):
        decode_idata(base64.b64encode(data).decode(), source_file="s")


def test_a_value_that_contains_itself_is_refused() -> None:
    own_reference = b"\0" * 6 + b"\x05\x00\x02\x00\x04\x01\0a\x00\x01"
    with pytest.raises(ArtifactParseError, match="not complete"):
        decode_idata(base64.b64encode(own_reference).decode(), source_file="s")


def test_schema_gives_identifier_fixed_values_and_lengths(tmp_path: Path) -> None:
    _, rows = _build(tmp_path, _files())
    identifier, fixed, sku = rows["ITEM/RECORD_ID"], rows["ITEM/KIND"], rows["ITEM/SKU"]
    assert identifier.candidates[0].constant == "ITEM" and identifier.settled
    assert fixed.candidates[0].constant == "STD" and "schema" in fixed.candidates[0].notes[0]
    assert (sku.target.description, sku.target.length) == ("Offset 4", "18")


def test_a_damaged_schema_is_a_warning_not_a_failure(tmp_path: Path) -> None:
    files = _files()
    files["ns/Shop/docs/RecordSchema/node.ndf"] = (
        '<Values version="2.0"><value name="node_type">Flat File Schema</value>'
        '<value name="IDataEncoded">AAAA</value></Values>'
    )
    state, rows = _build(tmp_path, files)
    assert any("Shop.docs:RecordSchema could not be read" in w for w in state.project.warnings)
    assert "no flat file schema" in rows["ITEM/RECORD_ID"].flags[0]


def test_header_and_trailer_come_from_the_scheduled_service(tmp_path: Path) -> None:
    state, rows = _build(tmp_path, _files())
    assert "Shop.tgt:sweepFile" in state.integration.delivery and state.integration.delivery_note is None
    assert {k for k, r in rows.items() if r.part == "envelope"} == {
        "header/HEAD/RECORD_ID",
        "header/HEAD/RUN",
        "trailer/TAIL/RECORD_ID",
        "trailer/TAIL/RUN",
    }  # the flat log document is not a record of the file
    assert rows["header/HEAD/RUN"].missing_services == rows["trailer/TAIL/RUN"].missing_services
    assert "Files.ids:next" in rows["header/HEAD/RUN"].candidates[0].logic


def test_a_link_without_a_shared_interface_id_must_be_confirmed(tmp_path: Path) -> None:
    state, rows = _build(tmp_path, _files(shared_id=False))
    assert state.integration.delivery_note is not None
    assert [r for r in rows.values() if any("confirm" in f for f in r.flags)] == [
        next(r for r in rows.values() if r.part == "envelope")
    ]


async def test_header_and_trailer_get_their_own_sheet(tmp_path: Path) -> None:
    state, _ = _build(tmp_path, _files())
    result = await AgentRunner(state, RulesModel(), tmp_path / "run").run()
    assert result.status == "finished"
    wb = openpyxl.load_workbook(state.workbook)
    ws = wb["Header and Trailer"]
    assert [ws.cell(r, 9).value for r in range(6, 10)] == ["header/HEAD"] * 2 + ["trailer/TAIL"] * 2
    assert ws["J4"].value == "Field Name"
