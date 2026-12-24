from __future__ import annotations

from pathlib import Path

from app.models.mapping import MappingType
from app.parsers.inventory import build_inventory
from app.parsers.webmethods_parser import extract_mappings, parse_package
from tests.mapping_package import write_mapping_package
from tests.package_builder import PKG

MB = 1024 * 1024


def test_parse_and_extract_package(tmp_path: Path) -> None:
    root = write_mapping_package(tmp_path / "x")
    inventory = build_inventory(root, job_id="a" * 32, source_archive="p.zip", max_parse_bytes=MB)
    parsed = parse_package(root, inventory, max_bytes=MB)

    assert [d.namespace for d in parsed.document_types] == [f"{PKG}.docs:MARC"]
    namespaces = sorted(s.namespace for s in parsed.flow_services)
    assert namespaces == [f"{PKG}.maps:idocToCanon", f"{PKG}.maps:toMarc"]
    to_marc = next(s for s in parsed.flow_services if s.namespace.endswith("toMarc"))
    assert to_marc.description == "Maps Item to MARC"
    assert parsed.service_outputs[f"{PKG}.maps:toMarc"] == ["marc"]
    # The broken flow is reported, not fatal.
    assert [f.source_file for f in parsed.failures] == [f"ns/{PKG}/maps/broken/flow.xml"]
    assert [i.basic_type for i in parsed.idocs] == ["ZMATMA05"]

    result = extract_mappings(parsed)
    definition = next(d for d in result.mappings if d.name.endswith("toMarc"))
    by_target = {m.target_field: m for m in definition.field_mappings}
    assert by_target["SKU"].mapping_type is MappingType.DIRECT
    assert by_target["PROD_CAT"].translation_object == "SAP_ProductCategory_MARC"
    assert by_target["NOTE2"].confidence == 0.7  # unknown service output: inferred
    assert by_target["NOTE1"].mapping_type is MappingType.UNMAPPED
    assert [t.name for t in result.translation_objects] == ["SAP_ProductCategory_MARC"]
    assert result.issues[0].code == "artifact_parse_failed"
    assert result.review_required_count == len(result.all_field_mappings)  # nothing auto-approved yet
