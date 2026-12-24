"""Generated workbook vs the real reference workbook (skipped when the samples are absent).

Expectations were measured against the human-authored reference and checked by hand.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from app.agents.mapping_analyzer import compose_chains
from app.agents.structure_analyzer import analyze_structure
from app.agents.validation_agent import validate_mappings
from app.excel.profile import load_profile
from app.models.mapping import ExcelGenerationResult
from app.parsers.inventory import build_inventory
from app.parsers.mapping_rules import default_mapping_rules
from app.parsers.webmethods_parser import extract_mappings, parse_package
from app.parsers.zip_parser import ArchiveLimits, extract_zip_safely
from app.services.excel_service import generate_workbook

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "samples" / "reference_mapping.xlsx"
PACKAGE = ROOT / "samples" / "sample_packages" / "MU007_USREGION_ItemMaster_v1.zip"
MASTER = "HCS_ItemMaster_to_MARC"


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory) -> tuple[ExcelGenerationResult, Path]:
    if not (TEMPLATE.is_file() and PACKAGE.is_file()):
        pytest.skip("reference workbook / sample package not present")
    work = tmp_path_factory.mktemp("wb")
    limits = ArchiveLimits(max_extracted_bytes=500 * 2**20, max_entries=20_000, max_compression_ratio=200)
    root = extract_zip_safely(PACKAGE, work / "x", limits).root
    inventory = build_inventory(
        root, job_id="a" * 32, source_archive=PACKAGE.name, max_parse_bytes=50 * 2**20
    )
    parsed = parse_package(root, inventory, max_bytes=50 * 2**20)
    structure = analyze_structure(parsed)
    analysis = extract_mappings(parsed)
    analysis.chains = compose_chains(analysis, structure)
    validate_mappings(
        analysis,
        inventory_files={a.relative_path for a in inventory.artifacts},
        classification=None,
        min_confidence=1.0,
    )
    before = hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()
    result = generate_workbook(
        template=TEMPLATE,
        output=work / "spec.xlsx",
        profile=load_profile(),
        analysis=analysis,
        parsed=parsed,
        structure=structure,
        reviews=[],
        rules=default_mapping_rules(),
        generator="Agent",
    )
    assert hashlib.sha256(TEMPLATE.read_bytes()).hexdigest() == before  # template untouched
    return result, work / "spec.xlsx"


def _fields(ws: Worksheet) -> dict[tuple[str | None, str], dict[str, Any]]:
    out: dict[tuple[str | None, str], dict[str, Any]] = {}
    section: str | None = None
    current: tuple[str | None, str] | None = None
    for r in range(4, ws.max_row + 1):
        a, p = ws[f"A{r}"].value, ws[f"P{r}"].value
        if a and not p and ws[f"A{r}"].font.bold and not ws[f"N{r}"].value:
            section = str(a).strip()
        if p:
            current = (section, str(p).strip())
            out.setdefault(current, {"pos": ws[f"Q{r}"].value, "idoc": set(), "rule": []})
        if current and ws[f"C{r}"].value and ws[f"D{r}"].value:
            out[current]["idoc"].add((str(ws[f"C{r}"].value).strip(), str(ws[f"D{r}"].value).strip()))
        if current and ws[f"O{r}"].value:
            out[current]["rule"].append(str(ws[f"O{r}"].value))
    return out


def test_layout_identical_to_reference(generated: tuple[ExcelGenerationResult, Path]) -> None:
    result, _ = generated
    assert not [w for w in result.warnings if w.startswith("Layout differs")]
    assert result.sheets_written == [
        MASTER,
        "HCS_ItemClassification_to_MARC",
        "MARC Header",
        "MARC Trailer",
        "Translation objects",
        "Revisions",
    ]


def test_item_master_agrees_with_reference(generated: tuple[ExcelGenerationResult, Path]) -> None:
    _, output = generated
    ref = _fields(load_workbook(TEMPLATE)[MASTER])
    gen = _fields(load_workbook(output)[MASTER])
    sku = {k: v for k, v in ref.items() if k[0] == "SKU"}
    assert all(str(gen[k]["pos"]) == str(v["pos"]) for k, v in sku.items() if k in gen)  # SKU positions
    for field, idoc in [
        ("SKU", ("E1MARAM", "MATNR")),
        ("SKU_KEY1", ("E1MARAM", "MATNR")),
        ("DEF_UOM", ("E1MVKEM", "SCHME")),
        ("HAZ_MAT_CLASS", ("Z1MARAM", "ZHAZMAT_CODE")),
        ("LOT_CNTRL_FLG", ("E1MARAM", "XCHPF")),
        ("PROD_CAT", ("E1MARAM", "WRKST")),
    ]:
        assert idoc in ref[("SKU", field)]["idoc"], field  # the reference says so...
        assert idoc in gen[("SKU", field)]["idoc"], field  # ...and so does the extraction
    rules = {f: " ".join(gen[("SKU", f)]["rule"]) for f in ("PROD_CAT", "NOTE1", "DEF_UOM", "ACTION")}
    assert 'translation object "SAP_ProductCategory_MARC"' in rules["PROD_CAT"]
    assert 'translation object "SAP_StockStatus_MARC"' in rules["NOTE1"]
    assert 'translation object "UOM"' in rules["DEF_UOM"]
    assert rules["ACTION"] == 'Hard Code to "N"'


def test_classification_positions_match_reference(generated: tuple[ExcelGenerationResult, Path]) -> None:
    _, output = generated
    sheet = "HCS_ItemClassification_to_MARC"
    ref, gen = _fields(load_workbook(TEMPLATE)[sheet]), _fields(load_workbook(output)[sheet])
    common = set(ref) & set(gen)
    assert len(common) >= 75
    assert all(str(ref[k]["pos"]) == str(gen[k]["pos"]) for k in common)


def test_header_trailer_and_translations(generated: tuple[ExcelGenerationResult, Path]) -> None:
    _, output = generated
    wb = load_workbook(output)
    header = {wb["MARC Header"][f"A{r}"].value: str(wb["MARC Header"][f"D{r}"].value) for r in range(3, 20)}
    assert 'Hard Code to "TRNH"' in header["RECORD_ID"] and 'Hard Code to "CSV"' in header["TRAN_FORMAT"]
    trailer = {wb["MARC Trailer"][f"A{r}"].value for r in range(3, 10)}
    assert {"RECORD_ID", "TRAN_NO", "NO_DETAIL_RECORDS", "NO_HDR_RECORDS"} <= trailer
    xref = wb["Translation objects"]
    names = [xref.cell(1, c).value for c in range(1, 30) if xref.cell(1, c).value]
    assert {"SAP_ProductCategory_MARC", "SAP_StockStatus_MARC", "SAP_TempZone_MARC", "UOM"} <= set(names)
    inline = next(c for c in range(1, 30) if "lookupTable" in str(xref.cell(1, c).value))
    assert (xref.cell(3, inline).value, xref.cell(3, inline + 1).value) == ("BW", "CC")
