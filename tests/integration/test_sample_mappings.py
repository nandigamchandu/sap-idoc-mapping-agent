"""Mapping extraction on the real sample packages (skipped when they are absent).

Expectations below were verified by reading the flows by hand. They check that the
deterministic extractor reproduces relationships documented in the reference
mapping workbook (translation objects, IDoc segment fields, constants).
"""

from __future__ import annotations

from functools import cache
from pathlib import Path

import pytest

from app.models.mapping import MappingAnalysisResult, MappingDefinition, MappingType
from app.parsers.inventory import build_inventory
from app.parsers.webmethods_parser import extract_mappings, parse_package
from app.parsers.zip_parser import ArchiveLimits, extract_zip_safely

pytestmark = pytest.mark.integration

SAMPLES = Path(__file__).resolve().parents[2] / "samples" / "sample_packages"
MAIN = "MU007_USREGION_ItemMaster_v1.zip"
LIMITS = ArchiveLimits(max_extracted_bytes=500 * 1024 * 1024, max_entries=20_000, max_compression_ratio=200)


@cache
def _analyse(archive: str, workdir: str) -> MappingAnalysisResult:
    path = SAMPLES / archive
    extracted = extract_zip_safely(path, Path(workdir) / archive, LIMITS)
    inventory = build_inventory(
        extracted.root, job_id="a" * 32, source_archive=archive, max_parse_bytes=50 * 2**20
    )
    return extract_mappings(parse_package(extracted.root, inventory, max_bytes=50 * 2**20))


@pytest.fixture(scope="module")
def main_result(tmp_path_factory: pytest.TempPathFactory) -> MappingAnalysisResult:
    if not (SAMPLES / MAIN).is_file():
        pytest.skip(f"sample package {MAIN} not present")
    return _analyse(MAIN, str(tmp_path_factory.mktemp("samples")))


def _service(result: MappingAnalysisResult, suffix: str) -> MappingDefinition:
    return next(m for m in result.mappings if m.name.endswith(suffix))


def _targets(definition: MappingDefinition, target: str) -> list[tuple[str, str | None]]:
    return [
        (m.mapping_type.value, m.translation_object or m.constant_value or m.source_field)
        for m in definition.field_mappings
        if m.target_field == target
    ]


def test_traceability_invariants(main_result: MappingAnalysisResult) -> None:
    mapped = [m for m in main_result.all_field_mappings if m.mapping_type is not MappingType.UNMAPPED]
    assert len(mapped) > 1000
    assert main_result.issues == []
    assert all(m.evidence for m in mapped)
    assert all((e.location or "").startswith("line ") for m in mapped for e in m.evidence)
    assert all(m.notes for m in mapped if m.confidence < 1.0)  # every reduction is explained


def test_marc_item_master_translations(main_result: MappingAnalysisResult) -> None:
    marc = _service(main_result, "targetMARC.maps:mapSyncItemV9ToTargetMarc")
    assert ("translation", "SAP_ProductCategory_MARC") in _targets(marc, "SKU []/PROD_CAT")
    assert ("translation", "SAP_StockStatus_MARC") in _targets(marc, "SKU []/NOTE1")
    assert ("translation", "UOM") in _targets(marc, "SKU [0]/DEF_UOM")
    assert ("constant", "N") in _targets(marc, "SKU []/ACTION")
    names = {value for _, value in _targets(marc, "SKUA[]/Attr_name")}
    assert {"TEMP_ZONE", "SALESUOMQTY", "STDCOST"} <= names
    sku = next(m for m in marc.field_mappings if m.target_field == "SKU []/SKU")
    assert sku.transformation is not None and sku.transformation.service == "pub.string:tokenize"
    assert sku.expression is not None and sku.expression.endswith("valueList[0]")


def test_idoc_to_canonical(main_result: MappingAnalysisResult) -> None:
    udm = _service(main_result, "sourceSAP.maps:mapZMATMA05ToSyncItemMasterUDM")
    assert ("direct", "IDOC_Canonical/ZMATMA05/IDOC/E1MARAM/MATNR") in _targets(
        udm, "SyncItemMaster/DataArea/ItemMaster[0]/ItemMasterHeader/ItemID[0]/ID/*body"
    )
    assert ("constant", "SAP") in _targets(udm, "SyncItemMaster/ApplicationArea/Sender/LogicalID/*body")


def test_canonical_to_idoc_segment_fields(main_result: MappingAnalysisResult) -> None:
    matmas = _service(main_result, "targetSAP.maps:SyncItemMasterToMATMAS05")
    assert _targets(matmas, "ZMATMA05/IDOC[0]/E1MARAM[]/MATNR") == [
        (
            "direct",
            "SyncItemMaster/DataArea/ItemMaster/ItemMasterHeader/JNJProductProfileUserArea/ProductSKUCode",
        )
    ]


def test_translation_objects_and_idocs(main_result: MappingAnalysisResult) -> None:
    names = {t.name for t in main_result.translation_objects}
    assert {"SAP_ProductCategory_MARC", "SAP_StockStatus_MARC", "SAP_TempZone_MARC", "UOM"} <= names
    zmatma = next(i for i in main_result.idocs if i.basic_type == "ZMATMA05")
    e1maram = next(s for s in zmatma.segments if s.name == "E1MARAM")
    assert "MATNR" in {f.name for f in e1maram.fields}
