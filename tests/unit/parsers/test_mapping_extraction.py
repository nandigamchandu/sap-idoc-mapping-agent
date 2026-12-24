"""Lineage tracing + mapping classification on synthetic flows, one IS construct per test."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models.document import DocumentDefinition, FieldDefinition
from app.models.mapping import FieldMapping, MappingDefinition, MappingOrigin, MappingType, ReviewStatus
from app.parsers.flow_lineage import trace_flow
from app.parsers.mapping_extractor import MappingExtractor
from app.parsers.mapping_rules import default_mapping_rules
from tests.flow_builder import (
    branch,
    build_service,
    copy,
    drop,
    field,
    invoke,
    loop,
    map_,
    sequence,
    set_,
    transformer,
)

SRC = "pkg.docs:Item"  # source document variable (IS names it after its document type)
XLATE = "MU007_USREGION_TranslationObjects_v1:getXrefObjectDataValue"
INPUTS = [field(SRC, "recref", reference=SRC), field("plantCode")]
OUTPUTS = [field("out", "recref", reference="pkg.docs:Out")]


def _extract(
    tmp_path: Path, *steps: str, target_docs: dict[str, DocumentDefinition] | None = None
) -> tuple[MappingDefinition, MappingExtractor]:
    service = build_service(tmp_path, *steps, inputs=INPUTS, outputs=OUTPUTS)
    rules = default_mapping_rules()
    trace = trace_flow(
        service,
        service_outputs=rules.declared_outputs(),
        passthrough={r.service: r for r in rules.passthrough_services},
    )
    extractor = MappingExtractor(rules)
    return extractor.extract(service, trace, target_docs or {}), extractor


def _rows(definition: MappingDefinition, target: str) -> list[FieldMapping]:
    return [m for m in definition.field_mappings if m.target_field == target]


def _one(definition: MappingDefinition, target: str) -> FieldMapping:
    rows = _rows(definition, target)
    assert len(rows) == 1, [(r.mapping_type, r.condition) for r in rows]
    return rows[0]


# --- basic types --------------------------------------------------------------------------------


def test_direct_mapping_with_evidence(tmp_path: Path) -> None:
    d, _ = _extract(tmp_path, map_(copy(f"{SRC}/Header/ID", "out/SKU")))
    m = _one(d, "SKU")
    assert m.mapping_type is MappingType.DIRECT
    assert m.source_field == "Header/ID"
    assert m.source_document == SRC
    assert m.target_document == "out"
    assert m.confidence == 1.0
    assert m.origin is MappingOrigin.DETERMINISTIC
    assert m.review_status is ReviewStatus.PENDING  # validation decides later
    (ev,) = m.evidence
    assert ev.source_file == "ns/Test/maps/mapItem/flow.xml"
    assert ev.location is not None and "/FLOW/MAP/MAPCOPY" in ev.location
    assert ev.snippet is not None and ev.snippet.startswith("MAPCOPY FROM=")
    assert d.source_document == SRC and d.target_document == "pkg.docs:Out"


def test_constant(tmp_path: Path) -> None:
    m = _one(_extract(tmp_path, map_(set_("out/ACTION", "N")))[0], "ACTION")
    assert (m.mapping_type, m.constant_value, m.source_field) == (MappingType.CONSTANT, "N", None)


def test_value_through_temporary_variables_keeps_full_evidence_chain(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        map_(copy(f"{SRC}/Header/ID", "tmp1")),
        map_(copy("tmp1", "tmp2")),
        map_(copy("tmp2", "out/SKU")),
    )
    m = _one(d, "SKU")
    assert m.mapping_type is MappingType.DIRECT
    assert m.source_field == "Header/ID"
    assert len(m.evidence) == 3


def test_map_step_reads_pipeline_as_it_was_when_the_step_started(tmp_path: Path) -> None:
    # Within one MAP, a link does not see a value set by another operation of the same MAP.
    d, _ = _extract(tmp_path, map_(copy(f"{SRC}/Header/ID", "x")), map_(set_("x", "NEW"), copy("x", "out/A")))
    assert _one(d, "A").mapping_type is MappingType.DIRECT


def test_template_alone_is_direct_and_with_text_is_transformation(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        map_(
            set_("out/COMP", "%plantCode%", variables=True),
            set_("out/NOTE", "Plant %plantCode%!", variables=True),
        ),
    )
    comp = _one(d, "COMP")
    assert comp.mapping_type is MappingType.DIRECT and comp.source_field == "plantCode"
    note = _one(d, "NOTE")
    assert note.mapping_type is MappingType.TRANSFORMATION
    assert note.source_field == "plantCode"
    assert note.expression is not None and "%plantCode%=plantCode" in note.expression


# --- services -----------------------------------------------------------------------------------


def test_translation_service_with_constant_object(tmp_path: Path) -> None:
    d, extractor = _extract(
        tmp_path,
        invoke(
            XLATE,
            [copy(f"{SRC}/Header/Category", "In_Value"), set_("objectName", "SAP_ProductCategory_MARC")],
            [copy("Out_Value", "PROD_CAT"), drop("Out_Value")],
        ),
        map_(copy("PROD_CAT", "out/PROD_CAT")),
    )
    m = _one(d, "PROD_CAT")
    assert m.mapping_type is MappingType.TRANSLATION
    assert m.translation_object == "SAP_ProductCategory_MARC"
    assert m.source_field == "Header/Category"
    assert m.confidence == 1.0  # output declared by the translation rule: not inferred
    assert any("INVOKE" in (e.snippet or "") for e in m.evidence)
    (obj,) = extractor.translation_objects()
    assert obj.name == "SAP_ProductCategory_MARC" and obj.entries == []
    assert "MU007_USREGION_TranslationObjects_v1" in (obj.description or "")


def test_translation_with_variable_object_name_needs_review(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        invoke(
            XLATE,
            [copy(f"{SRC}/A", "In_Value"), copy(f"{SRC}/ObjName", "objectName")],
            [copy("Out_Value", "out/A")],
        ),
    )
    m = _one(d, "A")
    assert m.mapping_type is MappingType.TRANSFORMATION
    assert m.confidence < 1.0 and any("not a constant" in n for n in m.notes)


def test_transformer_keeps_explicit_output_index(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        map_(
            transformer(
                "pub.string:tokenize",
                [copy(f"{SRC}/ID", "inString"), set_("delim", "-")],
                [copy("valueList[0]", "out/SKU"), copy("valueList[1]", "out/SKU_KEY1")],
            )
        ),
    )
    sku, key1 = _one(d, "SKU"), _one(d, "SKU_KEY1")
    assert sku.mapping_type is MappingType.TRANSFORMATION
    assert sku.transformation is not None and sku.transformation.service == "pub.string:tokenize"
    assert sku.transformation.inputs == {"inString": "ID", "delim": "'-'"}
    assert sku.expression is not None and sku.expression.endswith(".valueList[0]")
    assert key1.expression is not None and key1.expression.endswith(".valueList[1]")
    assert sku.source_field == "ID"


def test_unknown_service_output_is_inferred_and_flagged(tmp_path: Path) -> None:
    d, _ = _extract(tmp_path, invoke("other.pkg:enrich", [copy(f"{SRC}/A", "in")], [copy("result", "out/A")]))
    m = _one(d, "A")
    assert m.mapping_type is MappingType.TRANSFORMATION
    assert m.confidence == 0.7
    assert any("inferred" in n for n in m.notes)


def test_wmpublic_output_is_attributed_by_signature(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        invoke("other.pkg:enrich", [copy(f"{SRC}/A", "in")], []),
        invoke("pub.date:getCurrentDateString", [set_("pattern", "MMddyyyy")], [copy("value", "out/DATE")]),
    )
    m = _one(d, "DATE")
    assert m.confidence == 1.0
    assert m.expression == "pub.date:getCurrentDateString(pattern='MMddyyyy').value"


def test_inline_lookup_table(tmp_path: Path) -> None:
    d, extractor = _extract(
        tmp_path,
        map_(
            transformer(
                "pub.string:lookupTable",
                [copy(f"{SRC}/Group", "key"), set_("lookupTable", [["BW", "CC"], ["%k%", "%k%"]])],
                [copy("value", "out/FAM")],
            )
        ),
    )
    m = _one(d, "FAM")
    assert m.mapping_type is MappingType.LOOKUP
    assert m.source_field == "Group"
    (table,) = extractor.translation_objects()
    assert [(e.in_value, e.out_value) for e in table.entries] == [("BW", "CC")]
    assert "%k% -> %k%" in (table.description or "")


# --- control flow -------------------------------------------------------------------------------


def test_branch_labels_become_conditions(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        map_(copy(f"{SRC}/Hazmat", "HAZ")),
        branch(
            map_(name="NA"),
            map_(copy(f"{SRC}/Hazmat", "out/HAZ_CLASS"), name="$default"),
            switch="/HAZ",
        ),
    )
    m = _one(d, "HAZ_CLASS")
    assert m.mapping_type is MappingType.CONDITIONAL
    assert m.source_field == "Hazmat"
    assert m.condition == "HAZ (from Hazmat) not in ('NA')"


def test_branch_without_default_has_implicit_no_match_path(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        branch(map_(set_("x", "1"), name="A"), map_(set_("x", "2"), name="B"), switch=f"/{SRC}/Type"),
        map_(copy("x", "out/X")),
    )
    rows = {r.condition: r for r in _rows(d, "X")}
    # x is a local of this flow: on the "no label matched" path it is simply unset, so no row.
    assert set(rows) == {"Type = 'A'", "Type = 'B'"}
    assert rows["Type = 'A'"].constant_value == "1"
    assert rows["Type = 'B'"].constant_value == "2"


def test_untouched_branch_keeps_prior_value(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        invoke(
            XLATE, [copy(f"{SRC}/UOM", "In_Value"), set_("objectName", "UOM")], [copy("Out_Value", "newUOM")]
        ),
        branch(map_(name="$null"), map_(copy("newUOM", f"{SRC}/UOM"), name="$default"), switch="/newUOM"),
        map_(copy(f"{SRC}/UOM", "out/DEF_UOM")),
    )
    rows = {r.condition: r for r in _rows(d, "DEF_UOM")}
    assert rows["newUOM is null"].mapping_type is MappingType.CONDITIONAL
    assert rows["newUOM is null"].source_field == "UOM"
    assert rows["newUOM (any value)"].mapping_type is MappingType.TRANSLATION
    assert rows["newUOM (any value)"].translation_object == "UOM"


def test_label_expressions_are_shortened(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        branch(
            map_(set_("out/F", "Y"), name=f'%{SRC}/Header/Div% == "DM"'),
            map_(set_("out/F", "N"), name="$default"),
            label_expressions=True,
        ),
    )
    conditions = sorted(r.condition or "" for r in _rows(d, "F"))
    assert conditions == [
        '%Header/Div% == "DM"',
        'none of the preceding conditions hold (%Header/Div% == "DM")',
    ]


def test_try_catch_sequence_marks_handler_rows(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        sequence(
            sequence(map_(copy(f"{SRC}/A", "out/A"))),
            sequence(map_(set_("out/ERR", "failed"))),
            exit_on="SUCCESS",
        ),
    )
    assert _one(d, "A").condition is None
    err = _one(d, "ERR")
    assert err.mapping_type is MappingType.CONDITIONAL
    assert err.condition == "only if the preceding block failed (error handler)"


def test_loop_context_and_disabled_steps(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        loop(
            map_(copy(f"{SRC}/Lines/No", "out/Lines/No"), copy(f"{SRC}/X", "out/Y", disabled=True)),
            in_array=f"/{SRC}/Lines",
        ),
        map_(set_("out/Z", "1"), disabled=True),
    )
    m = _one(d, "Lines/No")
    assert m.context == ["for each Lines"]
    assert _rows(d, "Y") == [] and _rows(d, "Z") == []


# --- records & lists ----------------------------------------------------------------------------


def test_segment_assembled_in_temp_record_and_appended_keeps_field_lineage(tmp_path: Path) -> None:
    append = "pub.list:appendToDocumentList"
    d, _ = _extract(
        tmp_path,
        map_(set_("seg", {"KZKFG": ""})),  # initialise structure
        map_(copy(f"{SRC}/SKU", "seg/MATNR"), set_("seg/MSTAV", "04")),
        invoke(
            append,
            [copy("out/IDOC/E1MARAM[]", "toList[]"), copy("seg", "fromItem")],
            [copy("toList[]", "out/IDOC/E1MARAM[]")],
        ),
        map_(set_("seg2/MATNR", "SECOND")),
        invoke(
            append,
            [copy("out/IDOC/E1MARAM[]", "fromList[]"), copy("seg2", "fromItem")],
            [copy("toList[]", "out/IDOC/E1MARAM[]")],
        ),
    )
    matnr = _rows(d, "IDOC/E1MARAM[]/MATNR")
    assert [(r.mapping_type, r.source_field or r.constant_value) for r in matnr] == [
        (MappingType.DIRECT, "SKU"),
        (MappingType.CONSTANT, "SECOND"),
    ]  # appended item wins; the existing element is not re-documented
    assert _one(d, "IDOC/E1MARAM[]/MSTAV").constant_value == "04"
    assert _one(d, "IDOC/E1MARAM[]/KZKFG").constant_value == ""
    assert _rows(d, "IDOC/E1MARAM[]") == []  # no row for the container itself


def test_whole_document_copy_from_source(tmp_path: Path) -> None:
    d, _ = _extract(tmp_path, map_(copy(f"{SRC}/Header", "out/Header")))
    m = _one(d, "Header")
    assert m.mapping_type is MappingType.DIRECT and m.source_field == "Header"


def test_reading_own_output_before_writing_is_unset_not_inferred(tmp_path: Path) -> None:
    d, _ = _extract(
        tmp_path,
        invoke("other.pkg:unknown", [], []),
        map_(copy("out/Existing", "out/Copy")),
    )
    assert _rows(d, "Copy") == []


# --- review signals -----------------------------------------------------------------------------


def test_undeclared_pipeline_input_is_flagged(tmp_path: Path) -> None:
    m = _one(_extract(tmp_path, map_(copy("callerVar", "out/A")))[0], "A")
    assert m.mapping_type is MappingType.DIRECT
    assert m.confidence == 0.7 and "not declared in the service signature" in m.notes[0]


def test_read_after_drop_is_unresolved(tmp_path: Path) -> None:
    m = _one(
        _extract(tmp_path, map_(copy(f"{SRC}/A", "t")), map_(drop("t")), map_(copy("t", "out/A")))[0], "A"
    )
    assert m.confidence == 0.4
    assert any("dropped" in n for n in m.notes)


def test_mapping_ids_are_stable_and_unique(tmp_path: Path) -> None:
    steps = (map_(set_("out/A", "1")), map_(copy(f"{SRC}/A", "out/A")), map_(copy(f"{SRC}/B", "out/B")))
    first, _ = _extract(tmp_path, *steps)
    second, _ = _extract(tmp_path, *steps)
    ids = [m.mapping_id for m in first.field_mappings]
    assert all(ids) and len(set(ids)) == len(ids)
    assert ids == [m.mapping_id for m in second.field_mappings]  # same input, same IDs


def test_unmapped_target_fields(tmp_path: Path) -> None:
    def fd(path: str, children: list[FieldDefinition] | None = None) -> FieldDefinition:
        return FieldDefinition(name=path.rsplit("/", 1)[-1], path=path, children=children or [])

    target = DocumentDefinition(
        name="Out",
        namespace="pkg.docs:Out",
        source_file="ns/pkg/docs/Out/node.ndf",
        fields=[
            fd("SKU ", [fd("SKU /@record-id"), fd("SKU /SKU"), fd("SKU /DESC")]),
            fd("Header", [fd("Header/A"), fd("Header/B")]),
        ],
    )
    d, _ = _extract(
        tmp_path,
        map_(copy(f"{SRC}/ID", "out/SKU []/SKU"), copy(f"{SRC}/Header", "out/Header")),
        target_docs={"pkg.docs:Out": target},
    )
    unmapped = [m for m in d.field_mappings if m.mapping_type is MappingType.UNMAPPED]
    # @record-id is flat-file bookkeeping; Header/* is covered by the whole-record copy.
    assert [m.target_field for m in unmapped] == ["SKU /DESC"]
    assert unmapped[0].evidence == [] and unmapped[0].source_file == "ns/pkg/docs/Out/node.ndf"


def test_service_without_outputs_documents_nothing(tmp_path: Path) -> None:
    service = build_service(tmp_path, map_(copy("a", "b")), inputs=[], outputs=[])
    trace = trace_flow(service)
    assert trace.assignments == []
    assert "declares no outputs" in trace.warnings[0]


@pytest.mark.parametrize("mapping_type", list(MappingType))
def test_every_mapping_type_is_reachable(tmp_path: Path, mapping_type: MappingType) -> None:
    """Guard: the extractor can produce every mapping type the model defines."""
    steps = {
        MappingType.DIRECT: [map_(copy(f"{SRC}/A", "out/X"))],
        MappingType.CONSTANT: [map_(set_("out/X", "1"))],
        MappingType.TRANSFORMATION: [
            map_(transformer("pub.string:trim", [copy(f"{SRC}/A", "inString")], [copy("value", "out/X")]))
        ],
        MappingType.CONDITIONAL: [branch(map_(set_("out/X", "1"), name="A"), switch=f"/{SRC}/T")],
        MappingType.LOOKUP: [
            map_(transformer("pub.string:lookupTable", [copy(f"{SRC}/A", "key")], [copy("value", "out/X")]))
        ],
        MappingType.TRANSLATION: [
            invoke(
                XLATE, [copy(f"{SRC}/A", "In_Value"), set_("objectName", "O")], [copy("Out_Value", "out/X")]
            )
        ],
    }
    if mapping_type is MappingType.UNMAPPED:
        target = DocumentDefinition(
            name="Out",
            namespace="pkg.docs:Out",
            source_file="o.ndf",
            fields=[FieldDefinition(name="X", path="X")],
        )
        d, _ = _extract(tmp_path, map_(set_("out/Y", "1")), target_docs={"pkg.docs:Out": target})
    else:
        d, _ = _extract(tmp_path, *steps[mapping_type])
    assert any(m.mapping_type is mapping_type for m in d.field_mappings)


def test_mapping_rules_load_from_json(tmp_path: Path) -> None:
    from app.parsers.mapping_rules import TranslationServiceRule, load_mapping_rules

    assert load_mapping_rules(None) == default_mapping_rules()
    custom = default_mapping_rules().model_copy(
        update={
            "translation_services": [
                TranslationServiceRule(
                    service="other.pkg:xlate", object_param="table", value_param="in", output_param="out"
                )
            ]
        }
    )
    path = tmp_path / "rules.json"
    path.write_text(custom.model_dump_json())
    rules = load_mapping_rules(path)
    assert rules.translation_rule("other.pkg:xlate") is not None
    assert rules.declared_outputs()["other.pkg:xlate"] == frozenset({"out"})
