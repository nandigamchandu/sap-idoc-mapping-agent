"""IS document types and service signatures → :class:`DocumentDefinition` / :class:`ServiceSignature`.

Document type ``node.ndf`` files hold a ``record`` whose ``rec_fields`` array lists
fields with ``field_name``, ``field_type`` (string / record / recref / object),
``field_dim`` (0 scalar, 1 list, 2 table), ``rec_ref`` (for recref), ``field_opt``
and ``node_comment``. Service signatures (``svc_sig/sig_in``, ``sig_out``) use the
same record shape.

Cardinality is reported only as declared: ``field_opt="true"`` → optional,
``"false"`` → mandatory, absent → unknown.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.exceptions import ArtifactParseError
from app.models.document import Cardinality, DocumentDefinition, FieldDefinition
from app.models.flow import ServiceSignature
from app.parsers.is_values_parser import parse_values_file

# Resolves a document-type namespace to its record (None when not in the uploaded packages).
RecordResolver = Callable[[str], dict[str, Any] | None]

_MAX_DEPTH = 40


def _cardinality(raw: Any) -> Cardinality:
    if raw == "true":
        return Cardinality.OPTIONAL
    if raw == "false":
        return Cardinality.MANDATORY
    return Cardinality.UNKNOWN


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def record_fields(
    record: dict[str, Any],
    *,
    parent_path: str,
    source_file: str,
    resolver: RecordResolver | None = None,
    _stack: tuple[str, ...] = (),
) -> list[FieldDefinition]:
    """Convert a record's ``rec_fields`` into FieldDefinitions, expanding resolvable recrefs."""
    fields: list[FieldDefinition] = []
    for raw in record.get("rec_fields") or []:
        if not isinstance(raw, dict):
            continue
        name = raw.get("field_name")
        if not isinstance(name, str) or name == "":
            continue
        path = f"{parent_path}/{name}" if parent_path else name
        field_type = _text(raw.get("field_type"))
        ref = _text(raw.get("rec_ref"))
        dim = raw.get("field_dim")
        children: list[FieldDefinition] = []
        if field_type == "record":
            children = record_fields(
                raw, parent_path=path, source_file=source_file, resolver=resolver, _stack=_stack
            )
        elif (
            field_type == "recref"
            and ref
            and resolver is not None
            and ref not in _stack
            and len(_stack) < _MAX_DEPTH
        ):
            target = resolver(ref)
            if target is not None:
                children = record_fields(
                    target,
                    parent_path=path,
                    source_file=source_file,
                    resolver=resolver,
                    _stack=(*_stack, ref),
                )
        fields.append(
            FieldDefinition(
                name=name,
                path=path,
                description=_text(raw.get("node_comment")),
                data_type=field_type,
                cardinality=_cardinality(raw.get("field_opt")),
                is_list=str(dim) in ("1", "2"),
                reference=ref,
                source_file=source_file,
                children=children,
            )
        )
    return fields


def document_record(data: dict[str, Any]) -> dict[str, Any] | None:
    """The ``record`` of a document-type node, or None if the node is not a document type."""
    record = data.get("record")
    if isinstance(record, dict) and record.get("node_type") == "record":
        return record
    return None


def parse_document_type(
    path: Path,
    *,
    source_file: str,
    namespace: str,
    max_bytes: int,
    resolver: RecordResolver | None = None,
) -> DocumentDefinition:
    data = parse_values_file(path, source_file=source_file, max_bytes=max_bytes)
    record = document_record(data)
    if record is None:
        raise ArtifactParseError(
            "node.ndf is not a document type (no 'record' root)", source_file=source_file
        )
    return document_from_record(record, namespace=namespace, source_file=source_file, resolver=resolver)


def document_from_record(
    record: dict[str, Any], *, namespace: str, source_file: str, resolver: RecordResolver | None = None
) -> DocumentDefinition:
    name = namespace.rsplit(":", 1)[-1]
    fields = record_fields(
        record, parent_path="", source_file=source_file, resolver=resolver, _stack=(namespace,)
    )
    refs = sorted({f.reference for f in _walk(fields) if f.reference})
    return DocumentDefinition(
        name=name,
        namespace=namespace,
        fields=fields,
        referenced_documents=refs,
        source_file=source_file,
    )


def parse_signature(
    data: dict[str, Any], *, source_file: str, resolver: RecordResolver | None = None
) -> ServiceSignature:
    """Service inputs/outputs from a service node's ``svc_sig``."""
    sig = data.get("svc_sig")
    if not isinstance(sig, dict):
        return ServiceSignature()

    def side(key: str) -> list[FieldDefinition]:
        record = sig.get(key)
        if not isinstance(record, dict):
            return []
        return record_fields(record, parent_path="", source_file=source_file, resolver=resolver)

    return ServiceSignature(inputs=side("sig_in"), outputs=side("sig_out"))


def _walk(fields: list[FieldDefinition]) -> list[FieldDefinition]:
    result: list[FieldDefinition] = []
    stack = list(fields)
    while stack:
        f = stack.pop()
        result.append(f)
        stack.extend(f.children)
    return result


def iter_fields(fields: list[FieldDefinition]) -> list[FieldDefinition]:
    """All fields depth-first in declaration order."""
    result: list[FieldDefinition] = []
    for f in fields:
        result.append(f)
        result.extend(iter_fields(f.children))
    return result
