from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.core.exceptions import ArtifactParseError
from app.models.document import Cardinality, FieldDefinition
from app.parsers.json_parser import is_json_schema, load_json_file, parse_json_data, parse_json_file

SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "urn:test:product",
    "title": "Product",
    "type": "object",
    "required": ["productId", "descriptions"],
    "properties": {
        "productId": {"type": "string", "maxLength": 40, "description": "S/4 product number"},
        "weight": {"type": ["number", "null"]},
        "descriptions": {"type": "array", "items": {"$ref": "#/$defs/Description"}},
        "plant": {"$ref": "#/definitions/Plant"},
        "external": {"$ref": "https://example.com/schemas/other.json"},
        "variant": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
        "tree": {"$ref": "#/$defs/Node"},
    },
    "allOf": [{"properties": {"createdBy": {"type": "string"}}, "required": ["createdBy"]}],
    "$defs": {
        "Description": {
            "type": "object",
            "required": ["language"],
            "properties": {"language": {"type": "string", "maxLength": 2}, "text": {"type": "string"}},
        },
        "Node": {"type": "object", "properties": {"child": {"$ref": "#/$defs/Node"}}},
    },
    "definitions": {"Plant": {"type": "object", "properties": {"code": {"type": "string"}}}},
}


def _by_name(fields: list[FieldDefinition]) -> dict[str, FieldDefinition]:
    return {f.name: f for f in fields}


def test_detects_json_schema() -> None:
    assert is_json_schema(SCHEMA)
    assert is_json_schema({"type": "object", "properties": {}})
    assert not is_json_schema({"productId": "1"})
    assert not is_json_schema([1, 2])


def test_schema_properties_required_and_facets() -> None:
    result = parse_json_data(SCHEMA, source_file="p.json", name="fallback")
    assert result.is_schema
    doc = result.document
    assert doc.name == "Product"
    assert doc.namespace == "urn:test:product"
    fields = _by_name(doc.fields)
    pid = fields["productId"]
    assert (pid.data_type, pid.length, pid.cardinality) == ("string", 40, Cardinality.MANDATORY)
    assert pid.description == "S/4 product number"
    assert pid.path == "Product/productId"
    assert fields["weight"].data_type == "number"
    assert fields["weight"].cardinality is Cardinality.OPTIONAL
    assert fields["createdBy"].cardinality is Cardinality.MANDATORY  # from allOf


def test_schema_arrays_and_refs() -> None:
    fields = _by_name(parse_json_data(SCHEMA, source_file="p.json", name="x").document.fields)
    desc = fields["descriptions"]
    assert desc.is_list and desc.data_type == "object"
    children = _by_name(desc.children)
    assert children["language"].cardinality is Cardinality.MANDATORY
    assert children["language"].length == 2
    assert children["language"].path == "Product/descriptions/language"
    assert [c.name for c in fields["plant"].children] == ["code"]


def test_schema_unresolvable_constructs_become_warnings() -> None:
    result = parse_json_data(SCHEMA, source_file="p.json", name="x")
    warnings = " | ".join(result.warnings)
    assert "external $ref 'https://example.com/schemas/other.json'" in warnings
    assert "'oneOf' at 'Product/variant'" in warnings
    assert "recursive $ref '#/$defs/Node'" in warnings
    fields = _by_name(result.document.fields)
    assert fields["external"].data_type is None  # not guessed


def test_instance_structure_inference() -> None:
    data = {"item": {"id": "1", "qty": 2, "tags": ["a"], "lines": [{"no": 1}, {"no": 2, "note": None}]}}
    result = parse_json_data(data, source_file="s.json", name="sample")
    assert not result.is_schema
    item = result.document.fields[0]
    fields = _by_name(item.children)
    assert fields["id"].data_type == "string"
    assert fields["qty"].data_type == "integer"
    assert fields["tags"].is_list and fields["tags"].data_type == "string"
    lines = fields["lines"]
    assert lines.is_list
    assert [c.name for c in lines.children] == ["no", "note"]
    assert _by_name(lines.children)["note"].data_type == "null"
    assert all(f.cardinality is Cardinality.UNKNOWN for f in item.children)


def test_top_level_array_instance() -> None:
    doc = parse_json_data([{"a": 1}, {"b": "x"}], source_file="s.json", name="rows").document
    assert [f.name for f in doc.fields] == ["a", "b"]


def test_malformed_json(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text('{"a": ')
    with pytest.raises(ArtifactParseError, match="Malformed JSON"):
        load_json_file(path, source_file="bad.json")


def test_size_limit(tmp_path: Path) -> None:
    path = tmp_path / "big.json"
    path.write_text(json.dumps({"a": "x" * 100}))
    with pytest.raises(ArtifactParseError, match="size limit"):
        load_json_file(path, source_file="big.json", max_bytes=10)


def test_parse_file_uses_stem_as_default_name(tmp_path: Path) -> None:
    path = tmp_path / "orders.json"
    path.write_text('{"id": 1}')
    assert parse_json_file(path, source_file="orders.json").document.name == "orders"
