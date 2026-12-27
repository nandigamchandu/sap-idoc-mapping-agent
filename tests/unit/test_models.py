from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from app.models.document import (
    Cardinality,
    FieldDefinition,
    IDocSegment,
)
from app.models.mapping import (
    Evidence,
    FieldMapping,
    MappingType,
    TransformationDefinition,
)
from app.models.package import (
    ArtifactKind,
    ArtifactMetadata,
    FileFormat,
    PackageInventory,
    PackageMetadata,
    SupportStatus,
)

SHA = "a" * 64


def _evidence(**kw: Any) -> Evidence:
    return Evidence(
        source_file="ns/pkg/map/flow.xml", location="/FLOW/MAP[1]/MAPCOPY[3]", extractor="test", **kw
    )


def _mapping(**kw: Any) -> FieldMapping:
    base: dict[str, Any] = {
        "source_field": "E1MARAM/MATNR",
        "target_field": "SyncItemMaster/ItemMaster/ItemID",
        "mapping_type": MappingType.DIRECT,
        "confidence": 1.0,
        "evidence": [_evidence()],
    }
    base.update(kw)
    return FieldMapping(**base)


# --- package ------------------------------------------------------------------------------


def test_artifact_rejects_path_traversal() -> None:
    for bad in ("../etc/passwd", "/abs/path.xml", "a/../../b.xml", "ns\\flow.xml"):
        with pytest.raises(ValidationError):
            ArtifactMetadata(relative_path=bad, size_bytes=1, sha256=SHA)


def test_artifact_rejects_unknown_attributes() -> None:
    with pytest.raises(ValidationError):
        ArtifactMetadata(relative_path="a.xml", size_bytes=1, sha256=SHA, invented="x")  # type: ignore[call-arg]


def test_inventory_counts() -> None:
    inventory = PackageInventory(
        job_id="a" * 32,
        source_archive="pkg.zip",
        artifacts=[
            ArtifactMetadata(
                relative_path="ns/pkg/node.idf",
                size_bytes=10,
                sha256=SHA,
                file_format=FileFormat.IS_VALUES,
                kind=ArtifactKind.NAMESPACE_FOLDER,
                support_status=SupportStatus.SUPPORTED,
            ),
            ArtifactMetadata(
                relative_path="code/classes/X.class",
                size_bytes=10,
                sha256=SHA,
                file_format=FileFormat.BINARY,
                kind=ArtifactKind.COMPILED_CODE,
            ),
        ],
    )
    assert inventory.count_by_kind() == {"compiled_code": 1, "namespace_folder": 1}
    assert inventory.count_by_status() == {"supported": 1, "unsupported": 1}


def test_strict_str_does_not_coerce_numbers() -> None:
    with pytest.raises(ValidationError):
        PackageMetadata(package_name=123, root_path=".")  # type: ignore[arg-type]


# --- documents ------------------------------------------------------------------------------


def test_field_names_preserved_exactly() -> None:
    # Real IS doc types contain 'SKU ' (record) and 'SKU' (field) side by side.
    f = FieldDefinition(name="SKU ", path="itemMaster_MARC/SKU ")
    assert f.name == "SKU "
    assert f.cardinality is Cardinality.UNKNOWN


def test_idoc_segment_occurs_validation() -> None:
    with pytest.raises(ValidationError):
        IDocSegment(name="E1MARAM", min_occurs=2, max_occurs=1)


# --- mappings: business rules ---------------------------------------------------------------


def test_valid_direct_mapping_inherits_source_file_from_evidence() -> None:
    m = _mapping()
    assert m.source_file == "ns/pkg/map/flow.xml"


def test_mapping_requires_evidence() -> None:
    with pytest.raises(ValidationError, match="evidence"):
        _mapping(evidence=[])


def test_unmapped_target_allowed_without_evidence() -> None:
    m = FieldMapping(
        target_field="SyncItemMaster/ItemMaster/HazmatType", mapping_type=MappingType.UNMAPPED, confidence=0.0
    )
    assert m.source_field is None


@pytest.mark.parametrize(
    ("mapping_type", "extra", "error"),
    [
        (MappingType.DIRECT, {"source_field": None}, "source_field"),
        (MappingType.CONSTANT, {}, "constant_value"),
        (MappingType.TRANSFORMATION, {}, "expression or transformation"),
        (MappingType.CONDITIONAL, {}, "condition"),
        (MappingType.TRANSLATION, {}, "translation_object"),
        (MappingType.LOOKUP, {}, "lookup"),
    ],
)
def test_mapping_type_requirements(mapping_type: MappingType, extra: dict[str, Any], error: str) -> None:
    with pytest.raises(ValidationError, match=error):
        _mapping(mapping_type=mapping_type, **extra)


def test_valid_non_direct_mappings() -> None:
    _mapping(mapping_type=MappingType.CONSTANT, source_field=None, constant_value="SAP")
    _mapping(mapping_type=MappingType.CONDITIONAL, condition="%E1MARAM/MTART% == 'FERT'")
    _mapping(mapping_type=MappingType.TRANSLATION, translation_object="SAP_StockStatus_MARC")
    _mapping(
        mapping_type=MappingType.TRANSFORMATION,
        transformation=TransformationDefinition(
            service="pub.string:substring", inputs={"beginIndex": "0", "endIndex": "10"}
        ),
    )


def test_transformation_needs_service_or_expression() -> None:
    with pytest.raises(ValidationError):
        TransformationDefinition(description="trims the value")


def test_confidence_bounds() -> None:
    for bad in (-0.1, 1.01):
        with pytest.raises(ValidationError):
            _mapping(confidence=bad)


def test_mapping_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        _mapping(invented_rule="x")


def test_evidence_snippet_truncated() -> None:
    e = _evidence(snippet="x" * 2000)
    assert e.snippet is not None and len(e.snippet) == 501


def test_mapping_json_round_trip() -> None:
    m = _mapping(mapping_type=MappingType.CONSTANT, source_field=None, constant_value="SAP")
    assert FieldMapping.model_validate_json(m.model_dump_json()) == m
