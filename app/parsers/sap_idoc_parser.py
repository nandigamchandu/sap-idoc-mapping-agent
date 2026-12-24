"""SAP IDoc structure detection.

Two sources:

* :func:`idocs_from_document` — an IS document type (or XSD/XML-derived document)
  that contains an ``IDOC`` record whose children are SAP segments. Completeness:
  ``full_definition``.
* :func:`idocs_from_paths` — pipeline paths used by flow mappings, e.g.
  ``IDOC_Canonical/ZMATMA05/IDOC/E1MARAM/E1MAKTM/MAKTX``. Only the segments and
  fields actually referenced are known, so completeness is ``observed_usage``.
  This is the usual case when the IDoc document types live in a package that was
  not uploaded.

Segments are recognised by SAP naming conventions: the control record
``EDI_DC40`` / status record ``EDI_DS40``, SAP segment types ``E1*``/``E2*``/``E3*``
and customer segments ``Z1*``/``Z2*``/``Y1*``. Field types and lengths are
never guessed; they stay empty unless a definition provides them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from app.models.document import (
    DocumentDefinition,
    FieldDefinition,
    IDocCompleteness,
    IDocDefinition,
    IDocSegment,
)
from app.parsers.flow_path import PipelinePath

_SEGMENT = re.compile(r"^(EDI_DC40|EDI_DS40|E[123][A-Z0-9_]+|[ZY][123][A-Z0-9_]+)$")
IDOC_RECORD = "IDOC"


def is_segment_name(name: str) -> bool:
    return bool(_SEGMENT.match(name.strip()))


# --- from document definitions ------------------------------------------------------------------


def idocs_from_document(doc: DocumentDefinition) -> list[IDocDefinition]:
    found: list[IDocDefinition] = []

    def visit(fields: list[FieldDefinition], parent_name: str) -> None:
        for f in fields:
            if f.name == IDOC_RECORD and any(is_segment_name(c.name) for c in f.children):
                segments: list[IDocSegment] = []
                _collect_segments(f.children, parent=None, out=segments)
                found.append(
                    IDocDefinition(
                        basic_type=parent_name,
                        segments=segments,
                        completeness=IDocCompleteness.FULL_DEFINITION,
                        source_file=doc.source_file,
                    )
                )
            else:
                visit(f.children, f.name)

    visit(doc.fields, doc.name)
    return found


def _collect_segments(fields: list[FieldDefinition], parent: str | None, out: list[IDocSegment]) -> None:
    for f in fields:
        if not is_segment_name(f.name):
            continue
        leaves = [c for c in f.children if not is_segment_name(c.name)]
        out.append(
            IDocSegment(
                name=f.name,
                description=f.description,
                parent=parent,
                max_occurs=None if f.is_list else 1,
                fields=leaves,
            )
        )
        _collect_segments(f.children, parent=f.name, out=out)


# --- from observed usage ------------------------------------------------------------------------


def idoc_type_of_path(path: PipelinePath) -> str | None:
    """Basic type of an IDoc path (``.../ZMATMA05/IDOC/<segment>...`` -> ``ZMATMA05``), else None."""
    names = [s.name for s in path.segments]
    for i in range(1, len(names) - 1):
        if names[i] == IDOC_RECORD and is_segment_name(names[i + 1]):
            return names[i - 1]
    return None


def idocs_from_paths(paths: Iterable[tuple[PipelinePath, str]]) -> list[IDocDefinition]:
    """Build partial IDoc structures from referenced paths. ``paths`` yields (path, source_file)."""
    by_type: dict[str, dict[str, tuple[str | None, dict[str, FieldDefinition]]]] = {}
    files: dict[str, list[str]] = {}

    for path, source_file in paths:
        names = [s.name for s in path.segments]
        try:
            idoc_at = names.index(IDOC_RECORD, 1)
        except ValueError:
            continue
        basic_type = names[idoc_at - 1]
        chain = names[idoc_at + 1 :]
        if not chain or not is_segment_name(chain[0]):
            continue
        segments = by_type.setdefault(basic_type, {})
        files.setdefault(basic_type, [])
        if source_file not in files[basic_type]:
            files[basic_type].append(source_file)
        parent: str | None = None
        for i, name in enumerate(chain):
            if is_segment_name(name):
                segments.setdefault(name, (parent, {}))
                parent = name
                continue
            if parent is not None and i == len(chain) - 1:
                fields = segments[parent][1]
                fields.setdefault(
                    name, FieldDefinition(name=name, path=f"{parent}/{name}", source_file=source_file)
                )
            break  # a non-segment name ends the segment chain

    result = []
    for basic_type, segments in by_type.items():
        result.append(
            IDocDefinition(
                basic_type=basic_type,
                segments=[
                    IDocSegment(name=name, parent=parent, fields=list(fields.values()))
                    for name, (parent, fields) in segments.items()
                ],
                completeness=IDocCompleteness.OBSERVED_USAGE,
                source_file=files[basic_type][0],
                notes=[
                    "Partial: only segments/fields referenced by mappings are listed; field types and "
                    "lengths require the IDoc definition",
                    f"Observed in: {', '.join(files[basic_type])}",
                ],
            )
        )
    return result
