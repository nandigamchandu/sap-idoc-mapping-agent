"""Workbook generation against a synthetic template (same shape as the reference)."""

from __future__ import annotations

from typing import Any

from openpyxl.worksheet.worksheet import Worksheet

from app.excel.profile import (
    service_matches,
)
from app.excel.rules import idoc_location, idoc_location_in_condition, rule_text
from app.models.mapping import Evidence, FieldMapping, MappingType


def _rows(ws: Worksheet) -> list[dict[str, Any]]:
    return [
        {c: ws[f"{c}{r}"].value for c in "ACDGNOPQTUVWXY"}
        for r in range(4, ws.max_row + 1)
        if any(ws[f"{c}{r}"].value is not None for c in "ACDNOPU")
    ]


def _field(rows: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(r for r in rows if r["P"] == name)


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


def test_ambiguous_profile_service_is_reported() -> None:
    from app.models.flow import FlowService
    from app.services.excel_service import _find_service

    def svc(ns: str) -> FlowService:
        return FlowService(namespace=ns, flow_file="flow.xml")

    services = {ns: svc(ns) for ns in ("B_v1.targetMARC.maps:mapX", "A_v1.targetMARC.maps:mapX", "C:other")}
    warnings: list[str] = []
    found = _find_service(services, "targetMARC.maps:mapX", warnings)
    assert found is not None and found.namespace == "A_v1.targetMARC.maps:mapX"
    _find_service(services, "targetMARC.maps:mapX", warnings)
    assert len(warnings) == 1 and "matches 2 services" in warnings[0]  # reported once
    assert _find_service(services, "B_v1.targetMARC.maps:mapX", warnings).namespace.startswith("B_v1")
    assert _find_service(services, "missing", warnings) is None
    assert len(warnings) == 1
