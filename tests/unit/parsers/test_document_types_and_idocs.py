from __future__ import annotations

from typing import Any

from app.models.document import Cardinality, DocumentDefinition, FieldDefinition, IDocCompleteness
from app.parsers.document_type_parser import document_from_record, iter_fields, parse_signature
from app.parsers.flow_path import parse_path
from app.parsers.sap_idoc_parser import idocs_from_document, idocs_from_paths, is_segment_name


def _f(name: str, field_type: str = "string", dim: str = "0", **extra: Any) -> dict[str, Any]:
    return {"node_type": "record", "field_name": name, "field_type": field_type, "field_dim": dim, **extra}


MARC_RECORD: dict[str, Any] = {
    "node_type": "record",
    "rec_fields": [
        _f(
            "SKU ",
            "record",
            "1",
            field_opt="true",
            rec_fields=[_f("@record-id"), _f("SKU", node_comment="Item")],
        ),
        _f("Header", "recref", rec_ref="pkg.docs:Header"),
        _f("Loop", "recref", rec_ref="pkg.docs:Loop"),
        _f("Ext", "recref", rec_ref="other.pkg:Missing"),
        _f("Required", field_opt="false"),
    ],
}
REFS: dict[str, dict[str, Any]] = {
    "pkg.docs:Header": {"node_type": "record", "rec_fields": [_f("TRAN_NO")]},
    "pkg.docs:Loop": {"node_type": "record", "rec_fields": [_f("again", "recref", rec_ref="pkg.docs:Loop")]},
}


def test_document_fields_cardinality_lists_and_names_preserved() -> None:
    doc = document_from_record(MARC_RECORD, namespace="pkg.docs:MARC", source_file="m.ndf", resolver=REFS.get)
    assert doc.name == "MARC"
    sku = doc.fields[0]
    assert sku.name == "SKU " and sku.is_list and sku.cardinality is Cardinality.OPTIONAL
    assert [c.path for c in sku.children] == ["SKU /@record-id", "SKU /SKU"]
    assert sku.children[1].description == "Item"
    assert sku.children[1].cardinality is Cardinality.UNKNOWN  # field_opt absent: not guessed
    assert doc.fields[-1].cardinality is Cardinality.MANDATORY


def test_recref_resolution_recursion_guard_and_unresolved_refs() -> None:
    doc = document_from_record(MARC_RECORD, namespace="pkg.docs:MARC", source_file="m.ndf", resolver=REFS.get)
    by_name = {f.name: f for f in doc.fields}
    assert [c.name for c in by_name["Header"].children] == ["TRAN_NO"]
    assert by_name["Header"].reference == "pkg.docs:Header"
    loop = by_name["Loop"]
    assert [c.name for c in loop.children] == ["again"]
    assert loop.children[0].children == []  # recursion stopped
    assert by_name["Ext"].children == [] and by_name["Ext"].reference == "other.pkg:Missing"
    assert doc.referenced_documents == ["other.pkg:Missing", "pkg.docs:Header", "pkg.docs:Loop"]
    assert [f.path for f in iter_fields(doc.fields)][:3] == ["SKU ", "SKU /@record-id", "SKU /SKU"]


def test_service_signature() -> None:
    data = {
        "svc_sig": {
            "sig_in": {
                "rec_fields": [_f("pkg.docs:Header", "recref", rec_ref="pkg.docs:Header"), _f("plantCode")]
            },
            "sig_out": {"rec_fields": [_f("result")]},
        }
    }
    sig = parse_signature(data, source_file="node.ndf", resolver=REFS.get)
    assert [f.name for f in sig.inputs] == ["pkg.docs:Header", "plantCode"]
    assert sig.inputs[0].children[0].name == "TRAN_NO"
    assert [f.name for f in sig.outputs] == ["result"]
    assert parse_signature({}, source_file="x").inputs == []


# --- IDoc ---------------------------------------------------------------------------------------


def test_segment_names() -> None:
    for name in ("EDI_DC40", "E1MARAM", "E2MARAM005", "Z1MARAM", "Y1ABC"):
        assert is_segment_name(name)
    for name in ("IDOC", "MATNR", "E1", "ZMATMA05", "Header"):
        assert not is_segment_name(name)


def test_idoc_from_observed_paths_is_partial() -> None:
    paths = [
        (parse_path("/IDOC_Canonical/ZMATMA05/IDOC/E1MARAM/MATNR"), "a.xml"),
        (parse_path("/IDOC_Canonical/ZMATMA05/IDOC/E1MARAM/E1MAKTM[0]/MAKTX"), "a.xml"),
        (parse_path("/IDOC_Canonical/ZMATMA05/IDOC/E1MARAM/MATNR"), "b.xml"),
        (parse_path("/IDOC_Canonical/Header/idocNumber"), "a.xml"),  # not an IDoc path
        (parse_path("/IDOC_Canonical/ZMATMA05/IDOC/EDI_DC40"), "a.xml"),  # whole segment
    ]
    (idoc,) = idocs_from_paths(paths)
    assert idoc.basic_type == "ZMATMA05"
    assert idoc.completeness is IDocCompleteness.OBSERVED_USAGE
    segments = {s.name: s for s in idoc.segments}
    assert [f.name for f in segments["E1MARAM"].fields] == ["MATNR"]
    assert segments["E1MAKTM"].parent == "E1MARAM"
    assert [f.name for f in segments["E1MAKTM"].fields] == ["MAKTX"]
    assert segments["EDI_DC40"].fields == []
    assert all(f.data_type is None and f.length is None for s in idoc.segments for f in s.fields)
    assert "a.xml, b.xml" in idoc.notes[1]


def test_idoc_from_document_definition_is_full() -> None:
    def fld(
        name: str, children: list[FieldDefinition] | None = None, is_list: bool = False
    ) -> FieldDefinition:
        return FieldDefinition(name=name, path=name, children=children or [], is_list=is_list)

    doc = DocumentDefinition(
        name="ZMATMA05",
        source_file="idoc.ndf",
        fields=[
            fld(
                "ZMATMA05",
                [
                    fld(
                        "IDOC",
                        [
                            fld("EDI_DC40", [fld("DOCNUM")]),
                            fld("E1MARAM", [fld("MATNR"), fld("E1MAKTM", [fld("MAKTX")], is_list=True)]),
                        ],
                    )
                ],
            )
        ],
    )
    (idoc,) = idocs_from_document(doc)
    assert idoc.completeness is IDocCompleteness.FULL_DEFINITION
    assert idoc.basic_type == "ZMATMA05"
    segments = {s.name: s for s in idoc.segments}
    assert [f.name for f in segments["E1MARAM"].fields] == ["MATNR"]
    assert segments["E1MAKTM"].parent == "E1MARAM" and segments["E1MAKTM"].max_occurs is None
    assert segments["EDI_DC40"].max_occurs == 1
