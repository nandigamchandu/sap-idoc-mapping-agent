"""JSON parsing: JSON Schema → document structure, or structure of a JSON instance.

* JSON Schema: ``properties``, ``required``, ``items``, local ``$ref``
  (``#/definitions/...``, ``#/$defs/...``), ``allOf``, ``maxLength``,
  ``description``. External refs and ``oneOf``/``anyOf`` are reported as
  warnings, not guessed.
* Instances: field paths and the JSON value types actually present. Cardinality
  stays ``unknown`` because a sample cannot show whether a field is mandatory.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import Field, StrictStr

from app.core.exceptions import ArtifactParseError
from app.models.base import DomainModel
from app.models.document import Cardinality, DocumentDefinition, FieldDefinition

DEFAULT_MAX_JSON_BYTES = 50 * 1024 * 1024
_MAX_DEPTH = 64


class JsonParseResult(DomainModel):
    is_schema: bool
    document: DocumentDefinition
    warnings: list[StrictStr] = Field(default_factory=list)


def load_json_file(path: Path, *, source_file: str, max_bytes: int = DEFAULT_MAX_JSON_BYTES) -> Any:
    size = path.stat().st_size
    if size > max_bytes:
        raise ArtifactParseError(
            f"JSON exceeds size limit ({size} > {max_bytes} bytes)", source_file=source_file
        )
    try:
        return json.loads(path.read_bytes().decode("utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise ArtifactParseError("JSON is not valid UTF-8", source_file=source_file) from exc
    except json.JSONDecodeError as exc:
        raise ArtifactParseError(
            f"Malformed JSON: {exc.msg} (line {exc.lineno})", source_file=source_file
        ) from exc
    except RecursionError as exc:
        raise ArtifactParseError("JSON nesting too deep", source_file=source_file) from exc


def is_json_schema(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if "$schema" in data:
        return True
    return isinstance(data.get("properties"), dict) and data.get("type") in ("object", None)


def parse_json_file(
    path: Path, *, source_file: str, max_bytes: int = DEFAULT_MAX_JSON_BYTES
) -> JsonParseResult:
    data = load_json_file(path, source_file=source_file, max_bytes=max_bytes)
    return parse_json_data(data, source_file=source_file, name=path.stem)


def parse_json_data(data: Any, *, source_file: str, name: str) -> JsonParseResult:
    if is_json_schema(data):
        return _SchemaParser(data, source_file).parse(name)
    return JsonParseResult(
        is_schema=False, document=infer_document_from_json(data, source_file=source_file, name=name)
    )


# --- JSON Schema ---------------------------------------------------------------------------------


class _SchemaParser:
    def __init__(self, root: dict[str, Any], source_file: str) -> None:
        self.root = root
        self.source_file = source_file
        self.warnings: list[str] = []

    def _warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def parse(self, default_name: str) -> JsonParseResult:
        name = str(self.root.get("title") or default_name)
        fields = self._object_fields(self.root, path=name, refs=(), depth=0)
        document = DocumentDefinition(
            name=name,
            namespace=self.root.get("$id") if isinstance(self.root.get("$id"), str) else None,
            fields=fields,
            source_file=self.source_file,
        )
        return JsonParseResult(is_schema=True, document=document, warnings=self.warnings)

    def _resolve(
        self, schema: dict[str, Any], refs: tuple[str, ...], path: str
    ) -> tuple[dict[str, Any], tuple[str, ...]]:
        ref = schema.get("$ref")
        if not isinstance(ref, str):
            return schema, refs
        if not ref.startswith("#/"):
            self._warn(f"external $ref '{ref}' at '{path}' is not resolved")
            return {}, refs
        if ref in refs:
            self._warn(f"recursive $ref '{ref}' at '{path}' not expanded")
            return {}, refs
        node: Any = self.root
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or part not in node:
                self._warn(f"$ref '{ref}' at '{path}' could not be resolved")
                return {}, refs
            node = node[part]
        if not isinstance(node, dict):
            return {}, refs
        merged = {**node, **{k: v for k, v in schema.items() if k != "$ref"}}
        return self._resolve(merged, (*refs, ref), path)

    def _object_fields(
        self, schema: dict[str, Any], *, path: str, refs: tuple[str, ...], depth: int
    ) -> list[FieldDefinition]:
        if depth > _MAX_DEPTH:
            self._warn(f"maximum nesting depth reached at '{path}'")
            return []
        schema, refs = self._resolve(schema, refs, path)
        properties: dict[str, Any] = {}
        required: set[str] = set()
        for part in [schema, *[s for s in schema.get("allOf", []) if isinstance(s, dict)]]:
            resolved, _ = self._resolve(part, refs, path) if part is not schema else (part, refs)
            if isinstance(resolved.get("properties"), dict):
                properties.update(resolved["properties"])
            if isinstance(resolved.get("required"), list):
                required.update(r for r in resolved["required"] if isinstance(r, str))
        for keyword in ("oneOf", "anyOf"):
            if keyword in schema:
                self._warn(f"'{keyword}' at '{path}' is not expanded; alternatives need manual review")

        fields = []
        for prop_name, prop_schema in properties.items():
            if not isinstance(prop_schema, dict):
                continue
            fields.append(
                self._property_field(
                    prop_name, prop_schema, required=prop_name in required, path=path, refs=refs, depth=depth
                )
            )
        return fields

    def _property_field(
        self,
        name: str,
        schema: dict[str, Any],
        *,
        required: bool,
        path: str,
        refs: tuple[str, ...],
        depth: int,
    ) -> FieldDefinition:
        field_path = f"{path}/{name}"
        resolved, inner_refs = self._resolve(schema, refs, field_path)
        for keyword in ("oneOf", "anyOf"):
            if keyword in resolved:
                self._warn(f"'{keyword}' at '{field_path}' is not expanded; alternatives need manual review")
        data_type = _type_name(resolved.get("type"))
        is_list = data_type == "array"
        item_schema = resolved
        if is_list:
            items = resolved.get("items")
            item_schema, inner_refs = (
                self._resolve(items, inner_refs, field_path) if isinstance(items, dict) else ({}, inner_refs)
            )
            data_type = _type_name(item_schema.get("type"))
        children = (
            self._object_fields(item_schema, path=field_path, refs=inner_refs, depth=depth + 1)
            if data_type == "object" or "properties" in item_schema
            else []
        )
        max_length = item_schema.get("maxLength")
        description = schema.get("description") or resolved.get("description")
        return FieldDefinition(
            name=name,
            path=field_path,
            description=description if isinstance(description, str) else None,
            data_type=data_type,
            length=max_length if isinstance(max_length, int) and max_length >= 0 else None,
            cardinality=Cardinality.MANDATORY if required else Cardinality.OPTIONAL,
            is_list=is_list,
            source_file=self.source_file,
            children=children,
        )


def _type_name(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        non_null = [v for v in value if isinstance(v, str) and v != "null"]
        return "|".join(non_null) or None
    return None


# --- JSON instance -------------------------------------------------------------------------------


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _merge_types(types: list[str]) -> str | None:
    distinct = sorted(set(types) - {"null"})
    return "|".join(distinct) or ("null" if types else None)


def _instance_fields(
    objects: list[dict[str, Any]], path: str, source_file: str, depth: int
) -> list[FieldDefinition]:
    if depth > _MAX_DEPTH:
        return []
    keys: list[str] = []
    for obj in objects:
        keys.extend(k for k in obj if k not in keys)
    fields = []
    for key in keys:
        values = [obj[key] for obj in objects if key in obj]
        field_path = f"{path}/{key}"
        is_list = any(isinstance(v, list) for v in values)
        flat = [item for v in values for item in (v if isinstance(v, list) else [v])]
        nested = [v for v in flat if isinstance(v, dict)]
        fields.append(
            FieldDefinition(
                name=key,
                path=field_path,
                data_type=_merge_types([_json_type(v) for v in flat]),
                is_list=is_list,
                source_file=source_file,
                children=_instance_fields(nested, field_path, source_file, depth + 1) if nested else [],
            )
        )
    return fields


def infer_document_from_json(data: Any, *, source_file: str, name: str) -> DocumentDefinition:
    objects: list[dict[str, Any]]
    if isinstance(data, dict):
        objects = [data]
    elif isinstance(data, list):
        objects = [item for item in data if isinstance(item, dict)]
    else:
        objects = []
    return DocumentDefinition(
        name=name,
        fields=_instance_fields(objects, name, source_file, 0),
        source_file=source_file,
    )
