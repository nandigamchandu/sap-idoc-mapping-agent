"""Workbook generation against a synthetic template (same shape as the reference)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from app.agents.validation_agent import validate_mappings
from app.excel.fidelity import compare_layout
from app.excel.mapping_sheet import TemplateMismatchError
from app.excel.profile import (
    ControlSection,
    MappingSheetBinding,
    RecordSheetBinding,
    WorkbookProfile,
    load_profile,
    service_matches,
)
from app.excel.record_sheet import record_field_mappings, write_record_sheet
from app.excel.rules import idoc_location, idoc_location_in_condition, rule_text
from app.excel.translation_sheet import write_translation_sheet
from app.models.analysis import ReviewRound
from app.models.document import TranslationEntry, TranslationObject
from app.models.mapping import Evidence, ExcelGenerationResult, FieldMapping, MappingType
from app.parsers.mapping_rules import default_mapping_rules
from app.services.excel_service import ExcelTemplateError, generate_workbook
from tests.analysed_package import Analysed
from tests.flow_builder import build_service, field, invoke, set_
from tests.workbook_template import build_template

SHEET = "HCS_ItemMaster_to_MARC"


def _profile(**overrides: Any) -> WorkbookProfile:
    profile = load_profile()
    binding = MappingSheetBinding(
        sheet=SHEET,
        service="maps:toMarc",
        upstream_services=["maps:idocToCanon"],
        control_section=ControlSection(title="UDM Control", target_marker="Header/ID"),
        data_section_title="UDM Data",
    )
    return profile.model_copy(update={"mapping_sheets": [binding], "record_sheets": [], **overrides})


def _generate(
    tmp_path: Path,
    analysed: Analysed,
    profile: WorkbookProfile | None = None,
    reviews: list[ReviewRound] | None = None,
) -> tuple[ExcelGenerationResult, Path, Path]:
    template = build_template(tmp_path / "template.xlsx")
    output = tmp_path / "out" / "spec.xlsx"
    validate_mappings(
        analysed.analysis, inventory_files=analysed.inventory_files, classification=None, min_confidence=1.0
    )
    result = generate_workbook(
        template=template,
        output=output,
        profile=profile or _profile(),
        analysis=analysed.analysis,
        parsed=analysed.parsed,
        structure=analysed.structure,
        reviews=reviews or [],
        rules=default_mapping_rules(),
        generator="Agent",
    )
    return result, template, output


def _rows(ws: Worksheet) -> list[dict[str, Any]]:
    return [
        {c: ws[f"{c}{r}"].value for c in "ACDGNOPQTUVWXY"}
        for r in range(4, ws.max_row + 1)
        if any(ws[f"{c}{r}"].value is not None for c in "ACDNOPU")
    ]


def _field(rows: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(r for r in rows if r["P"] == name)


def test_template_is_never_modified(tmp_path: Path, analysed: Analysed) -> None:
    template = build_template(tmp_path / "template.xlsx")
    before = hashlib.sha256(template.read_bytes()).hexdigest()
    generate_workbook(
        template=template,
        output=tmp_path / "o.xlsx",
        profile=_profile(),
        analysis=analysed.analysis,
        parsed=analysed.parsed,
        structure=analysed.structure,
        reviews=[],
        rules=default_mapping_rules(),
        generator="Agent",
    )
    assert hashlib.sha256(template.read_bytes()).hexdigest() == before
    with pytest.raises(ExcelTemplateError, match="differ"):
        generate_workbook(
            template=template,
            output=template,
            profile=_profile(),
            analysis=analysed.analysis,
            parsed=analysed.parsed,
            structure=analysed.structure,
            reviews=[],
            rules=default_mapping_rules(),
            generator="Agent",
        )


def test_mapping_sheet_content(tmp_path: Path, analysed: Analysed) -> None:
    result, _, output = _generate(tmp_path, analysed)
    ws = load_workbook(output)[SHEET]
    rows = _rows(ws)
    assert all("old content" not in str(v) for r in rows for v in r.values())  # template data replaced
    sections = [r["A"] for r in rows if r["A"]]
    assert sections == ["UDM Control", "UDM Data"]

    sku = _field(rows, "SKU")
    assert (sku["C"], sku["D"], sku["N"], sku["Q"]) == ("E1MARAM", "MATNR", "Header/ID", 0)
    assert sku["O"] == "Direct from Header/ID"
    assert sku["U"] == "auto verified" and sku["T"] == "direct"
    assert sku["X"] and "flow.xml" in sku["X"]  # evidence
    assert "←" in sku["Y"]  # downstream ← upstream mapping ids

    prod = _field(rows, "PROD_CAT")
    assert (prod["C"], prod["D"]) == ("E1MARAM", "WRKST")
    assert prod["O"] == 'Use translation object "SAP_ProductCategory_MARC" on Header/Cat'

    note1 = _field(rows, "NOTE1")
    assert note1["O"] == "No Mapping" and note1["U"] == "REQUIRES REVIEW"
    note2 = _field(rows, "NOTE2")
    assert note2["U"] == "REQUIRES REVIEW" and "inferred" in note2["W"]
    assert ws[f"U{4 + rows.index(note2)}"].fill.fgColor.rgb == "FFFFEB9C"

    control = rows[1]  # first row after the 'UDM Control' section row
    assert control["N"] == "Header/ID" and (control["C"], control["D"]) == ("E1MARAM", "MATNR")
    assert result.review_flagged_rows >= 2 and SHEET in result.sheets_written


def test_layout_is_preserved(tmp_path: Path, analysed: Analysed) -> None:
    result, template, output = _generate(tmp_path, analysed)
    assert not [w for w in result.warnings if w.startswith("Layout differs")]
    assert compare_layout(template, output, {SHEET: 3}) == []
    ws = load_workbook(output)[SHEET]
    assert [k for k, d in ws.column_dimensions.items() if d.hidden] == list("HIJKLM")
    assert ws.freeze_panes == "B5"
    assert {str(m) for m in ws.merged_cells.ranges} == {"A1:C1", "C2:G2"}
    assert [ws[f"{c}3"].value for c in "TUVWXY"] == [
        "Mapping Type",
        "Review Status",
        "Confidence",
        "Notes",
        "Evidence",
        "Mapping ID",
    ]
    assert ws["T2"].value == "TRACEABILITY (generated)"
    assert ws.auto_filter.ref is not None and ws.auto_filter.ref.startswith("A3:Y")


def test_fidelity_check_detects_changes(tmp_path: Path, analysed: Analysed) -> None:
    _, template, output = _generate(tmp_path, analysed)
    wb = load_workbook(output)
    wb[SHEET]["P3"] = "Renamed"
    wb[SHEET].column_dimensions["A"].width = 99
    del wb["MARC Trailer"]
    wb.save(output)
    issues = compare_layout(template, output, {SHEET: 3})
    assert any("P3" in i for i in issues)
    assert any("column A width" in i for i in issues)
    assert "sheet 'MARC Trailer' missing" in issues


def test_template_mismatch_fails_loudly(tmp_path: Path, analysed: Analysed) -> None:
    profile = _profile()
    profile.mapping_layout.columns.expected_headers["P"] = "Something Else"
    with pytest.raises(TemplateMismatchError, match="P3"):
        _generate(tmp_path, analysed, profile)


def test_missing_bound_service_is_reported_in_sheet(tmp_path: Path, analysed: Analysed) -> None:
    profile = _profile()
    extra = MappingSheetBinding(sheet="HCS_ItemClassification_to_MARC", service="maps:doesNotExist")
    profile = profile.model_copy(update={"mapping_sheets": [*profile.mapping_sheets, extra]})
    result, _, output = _generate(tmp_path, analysed, profile)
    ws = load_workbook(output)["HCS_ItemClassification_to_MARC"]
    assert "not found" in str(ws["A4"].value)
    assert ws["U5"].value == "REQUIRES REVIEW"
    assert any("doesNotExist" in w for w in result.warnings)


def test_unbound_package_gets_one_sheet_per_mapping_service(tmp_path: Path, analysed: Analysed) -> None:
    result, _, output = _generate(tmp_path, analysed, load_profile())  # default profile binds nothing here
    wb = load_workbook(output)
    assert {"idocToCanon", "toMarc"} <= set(wb.sheetnames)
    assert all(len(name) <= 31 for name in wb.sheetnames)
    assert "_template_" not in wb.sheetnames
    generic = wb["toMarc"]
    assert generic["A1"].value.endswith("maps:toMarc")
    assert any("No profile binding matched" in w for w in result.warnings)


def test_revisions_and_translation_sheets(tmp_path: Path, analysed: Analysed) -> None:
    review = ReviewRound(reviewer="ana", applied=3, finalized=True)
    _, _, output = _generate(tmp_path, analysed, reviews=[review])
    wb = load_workbook(output)
    rev = wb["Revisions"]
    assert rev["D1"].value.endswith("mapping specification")
    # chronological: the review happened before this workbook was generated
    assert rev["D3"].value == "Human review: 3 decision(s) applied, finalized" and rev["E3"].value == "ana"
    assert "Generated from package" in rev["D4"].value and rev["E4"].value == "Agent"
    assert [rev["B3"].value, rev["B4"].value] == ["G1", "G2"]
    assert "Old revision entry" not in [rev[f"D{r}"].value for r in range(3, 10)]
    xref = wb["Translation objects"]
    assert xref["A1"].value == "SAP_ProductCategory_MARC"
    assert xref["A2"].value == "In Value" and xref["B2"].value == "Out Value"
    assert xref["A3"].value == "REQUIRES REVIEW: values not in upload"
    assert "OLD_OBJECT" not in [xref.cell(1, c).value for c in range(1, 10)]


def test_translation_blocks_with_entries(tmp_path: Path) -> None:
    template = build_template(tmp_path / "t.xlsx")
    wb = load_workbook(template)
    objects = [
        TranslationObject(
            name="UOM", source_file="f", entries=[TranslationEntry(in_value="AK", out_value="PH")]
        ),
        TranslationObject(name="EMPTY", source_file="f"),
    ]
    stats = write_translation_sheet(wb["Translation objects"], load_profile().translation, objects)  # type: ignore[arg-type]
    ws = wb["Translation objects"]
    assert [ws["A1"].value, ws["A3"].value, ws["B3"].value] == ["UOM", "AK", "PH"]
    assert ws["D1"].value == "EMPTY" and "REQUIRES REVIEW" in ws["D3"].value
    assert {str(m) for m in ws.merged_cells.ranges} == {"A1:B1", "D1:E1"}
    assert stats.review_rows == 1


def test_record_sheet_from_traced_header(tmp_path: Path) -> None:
    service = build_service(
        tmp_path,
        invoke(
            "pkg.common:processHeader",
            [
                set_("header/TRNH/RECORD_ID", "TRNH"),
                set_("header/TRNH/TRAN_FORMAT", "CSV"),
                set_("header/TRNH/TRAN_NO", "%transmissionID%", variables=True),
            ],
            [],
        ),
        inputs=[field("transmissionID")],
        namespace="pkg.target:processSweep",
    )
    mappings = record_field_mappings(service, "TRNH", default_mapping_rules())
    assert sorted(m.target_field for m in mappings) == ["TRNH/RECORD_ID", "TRNH/TRAN_FORMAT", "TRNH/TRAN_NO"]

    wb = load_workbook(build_template(tmp_path / "t.xlsx"))
    binding = RecordSheetBinding(sheet="MARC Header", service="target:processSweep", record_name="TRNH")
    stats = write_record_sheet(wb["MARC Header"], binding, service, default_mapping_rules())
    ws = wb["MARC Header"]
    values = {ws[f"A{r}"].value: ws[f"D{r}"].value for r in range(3, 6)}
    assert values == {"RECORD_ID": '"TRNH"', "TRAN_FORMAT": '"CSV"', "TRAN_NO": "Direct from transmissionID"}
    assert ws["B3"].value is None and ws["C3"].value is None  # position/type not invented
    assert ws["E3"].value == "REQUIRES REVIEW" and "flat file schema" in ws["F3"].value
    assert "OLD_FIELD" not in [ws[f"A{r}"].value for r in range(3, 8)]
    assert stats.rows == 3


def test_record_sheet_when_service_missing(tmp_path: Path) -> None:
    wb = load_workbook(build_template(tmp_path / "t.xlsx"))
    binding = RecordSheetBinding(sheet="MARC Trailer", service="x:missing", record_name="TRLR")
    stats = write_record_sheet(wb["MARC Trailer"], binding, None, default_mapping_rules())
    assert "not found" in wb["MARC Trailer"]["F3"].value and stats.warnings


# --- cell text rules ------------------------------------------------------------------------------


def _m(**kw: Any) -> FieldMapping:
    base: dict[str, Any] = {
        "target_field": "X",
        "mapping_type": MappingType.DIRECT,
        "source_field": "a/b",
        "confidence": 1.0,
        "evidence": [Evidence(source_file="f", extractor="t")],
    }
    base.update(kw)
    return FieldMapping(**base)


def test_rule_text_vocabulary() -> None:
    assert rule_text(_m()) == "Direct from a/b"
    assert (
        rule_text(_m(mapping_type=MappingType.CONSTANT, source_field=None, constant_value="N"))
        == 'Hard Code to "N"'
    )
    assert (
        rule_text(
            _m(
                mapping_type=MappingType.CONDITIONAL,
                condition="x = '1'",
                source_field=None,
                constant_value="Y",
            )
        )
        == "If x = '1': Hard Code to \"Y\""
    )
    assert rule_text(_m(mapping_type=MappingType.TRANSLATION, translation_object="UOM")).startswith(
        'Use translation object "UOM"'
    )
    assert rule_text(_m(mapping_type=MappingType.UNMAPPED, source_field=None, evidence=[])) == "No Mapping"


def test_idoc_locations() -> None:
    assert idoc_location("IDOC_Canonical/ZMATMA05/IDOC/E1MARAM/MATNR") == ("E1MARAM", "MATNR")
    assert idoc_location("IDOC_Canonical/ZMATMA05/IDOC/E1MARAM/E1MAKTM[0]/MAKTX") == ("E1MAKTM", "MAKTX")
    assert idoc_location("IDOC_Canonical/Header/idocNumber") is None
    assert idoc_location("IDOC_Canonical/ZMATMA05/IDOC/E1MARAM") is None  # whole segment, no field
    assert idoc_location_in_condition("%IDOC_Canonical/ZMATMA05/IDOC/E1MARAM/XCHPF% == 'X'") == (
        "E1MARAM",
        "XCHPF",
    )
    assert idoc_location_in_condition("Header/Type = 'C'") is None


def test_service_matching() -> None:
    assert service_matches("Pkg_v1.targetMARC.maps:mapX", "targetMARC.maps:mapX")
    assert service_matches("Pkg_v1.targetMARC.maps:mapX", "Pkg_v1.targetMARC.maps:mapX")
    assert not service_matches("Pkg_v1.targetMARC.maps:mapXY", "maps:mapX")
    assert not service_matches("Pkg_v1.othertargetMARC.maps:mapX", "targetMARC.maps:mapX")
