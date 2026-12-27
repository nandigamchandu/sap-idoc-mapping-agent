"""Flat file schemas: records, field positions or lengths, fixed values and the record identifier."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from pydantic import Field, StrictStr

from app.core.exceptions import ArtifactParseError
from app.models.base import DomainModel
from app.models.package import ArtifactKind, PackageInventory
from app.parsers.idata_decoder import decode_idata
from app.parsers.is_values_parser import parse_values_file

_MAX_NESTING = 32


class FlatField(DomainModel):
    name: StrictStr
    position: int | None = Field(default=None, description="Field number in a delimited record, from 0.")
    offset: int | None = Field(default=None, description="Start in a fixed-length record, from 0.")
    length: int | None = None
    mandatory: bool = False
    fixed_value: StrictStr | None = None


class FlatRecord(DomainModel):
    name: StrictStr = Field(description="Exactly as stored: 'SKU ' ends in a space.")
    path: StrictStr
    mandatory: bool = False
    repeats: bool = False
    fields: list[FlatField] = Field(default_factory=list)


class FlatFileSchema(DomainModel):
    namespace: StrictStr
    source_file: StrictStr
    field_delimiter: StrictStr | None = None
    identifier_position: int | None = None
    identifier_offset: int | None = None
    records: list[FlatRecord] = Field(default_factory=list)

    def record(self, path: str) -> FlatRecord | None:
        return next((r for r in self.records if r.path == path), None)

    def is_identifier(self, field: FlatField) -> bool:
        if self.identifier_position is not None:
            return field.position == self.identifier_position
        return self.identifier_offset is not None and field.offset == self.identifier_offset


def read_flat_file_schemas(
    root: Path, inventory: PackageInventory, *, max_bytes: int
) -> tuple[list[FlatFileSchema], list[str]]:
    schemas: list[FlatFileSchema] = []
    warnings: list[str] = []
    for artifact in inventory.artifacts:
        if artifact.kind is not ArtifactKind.FLAT_FILE_SCHEMA or not artifact.namespace:
            continue
        path = artifact.relative_path
        try:
            data = parse_values_file(root / path, source_file=path, max_bytes=max_bytes)
            encoded = data.get("IDataEncoded")
            if not isinstance(encoded, str):
                raise ArtifactParseError("The schema has no encoded definition", source_file=path)
            schemas.append(
                build_schema(decode_idata(encoded, source_file=path), artifact.namespace, source_file=path)
            )
        except ArtifactParseError as exc:
            warnings.append(f"Flat file schema {artifact.namespace} could not be read: {exc.message}")
    return schemas, warnings


def build_schema(value: Any, namespace: str, *, source_file: str) -> FlatFileSchema:
    if not isinstance(value, dict) or not _list(_doc(value.get("DocumentStructure")).get("Nodes")):
        raise ArtifactParseError("The decoded schema has no records", source_file=source_file)
    identifier = _doc(value.get("RecordIdentifier"))
    delimiter = next(
        (
            d.get("Fixed")
            for d in map(_doc, _list(_doc(value.get("Delimiters")).get("Extractors")))
            if d.get("TypeKey") == "2"
        ),
        None,
    )
    return FlatFileSchema(
        namespace=namespace,
        source_file=source_file,
        field_delimiter=delimiter if isinstance(delimiter, str) else None,
        identifier_position=_int(identifier.get("FieldPosition")),
        identifier_offset=_int(identifier.get("OFFSET")),
        records=list(_records(value["DocumentStructure"], "", 0)),
    )


def _records(container: Any, parent: str, depth: int) -> Iterator[FlatRecord]:
    if depth > _MAX_NESTING:
        return
    for node in map(_doc, _list(_doc(container).get("Nodes"))):
        usage = _doc(node.get("NodeUsage"))
        name = _name(usage)
        path = f"{parent}/{name.strip()}".strip("/")
        occurs = _int(usage.get("MaxOccur"))
        yield FlatRecord(
            name=name,
            path=path,
            mandatory=usage.get("Manditory") == "true",  # spelled this way in the stored schema
            repeats=occurs is not None and (occurs < 0 or occurs > 1),
            fields=[_field(_doc(u)) for u in _list(_doc(usage.get("NodeDefinition")).get("NodeUsages"))],
        )
        yield from _records(node.get("SubNodes"), path, depth + 1)


def _field(usage: dict[str, Any]) -> FlatField:
    extractor = _doc(usage.get("NodeExtractor"))
    fixed = extractor.get("FixedValue")
    place = _doc(extractor.get("BaseExtractor")) or extractor
    return FlatField(
        name=_name(usage),
        position=_int(place.get("FieldNum")),
        offset=_int(place.get("Offset")),
        length=_int(place.get("Length")),
        mandatory=usage.get("Manditory") == "true",
        fixed_value=fixed if isinstance(fixed, str) else None,
    )


def _name(usage: dict[str, Any]) -> str:
    return str(usage.get("Name") or usage.get("ReferencedDefinition") or "?")


def _doc(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _int(value: Any) -> int | None:
    try:
        return int(str(value))
    except ValueError:
        return None
