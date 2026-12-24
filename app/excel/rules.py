"""Deterministic text for workbook cells (rule descriptions, IDoc locations, evidence)."""

from __future__ import annotations

import re

from app.models.mapping import AIAnnotationStatus, FieldMapping, MappingType, ReviewStatus
from app.parsers.flow_path import parse_path
from app.parsers.sap_idoc_parser import IDOC_RECORD, is_segment_name

REQUIRES_REVIEW = "REQUIRES REVIEW"
NO_MAPPING = "No Mapping"


def rule_text(m: FieldMapping, *, include_ai: bool = True) -> str:
    """How the value is produced, in the workbook's vocabulary ('Hard Code to', 'Use translation object')."""
    t = m.mapping_type
    if t is MappingType.UNMAPPED:
        return NO_MAPPING
    if m.constant_value is not None and t in (MappingType.CONSTANT, MappingType.CONDITIONAL):
        core = f'Hard Code to "{m.constant_value}"'
    elif t is MappingType.TRANSLATION:
        core = f'Use translation object "{m.translation_object}"'
        if m.source_field:
            core += f" on {m.source_field}"
    elif t in (MappingType.DIRECT, MappingType.CONDITIONAL):
        core = f"Direct from {m.source_field}" if m.source_field else "Direct"
    elif t is MappingType.LOOKUP:
        core = f"Lookup: {m.expression}"
    else:
        core = f"Transformation: {m.expression}"
    text = f"If {m.condition}: {core}" if m.condition else core
    if (
        include_ai
        and m.ai_description is not None
        and m.ai_description.status is not AIAnnotationStatus.REJECTED
    ):
        label = "AI description" + (
            " (unreviewed)" if m.ai_description.status is AIAnnotationStatus.UNREVIEWED else ""
        )
        text += f"\n{label}: {m.ai_description.description}"
    return text


def idoc_location(source_field: str | None) -> tuple[str, str] | None:
    """('E1MARAM', 'MATNR') for '.../ZMATMA05/IDOC/E1MARAM/MATNR'; None for non-IDoc sources."""
    if not source_field or ";" in source_field:
        return None
    names = [s.name for s in parse_path(source_field).segments]
    if IDOC_RECORD not in names:
        return None
    tail = names[names.index(IDOC_RECORD) + 1 :]
    segments = [n for n in tail if is_segment_name(n)]
    if not segments or is_segment_name(tail[-1]):
        return None
    return segments[-1], tail[-1]


_PATH_TOKEN = re.compile(r"[\w.:\-\[\]]+(?:/[\w.:\-\[\]*@]+)+")


def idoc_location_in_condition(condition: str | None) -> tuple[str, str] | None:
    """IDoc segment/field referenced by a condition (e.g. a constant chosen by testing E1MARAM/XCHPF)."""
    if not condition:
        return None
    for token in _PATH_TOKEN.findall(condition):
        location = idoc_location(token)
        if location:
            return location
    return None


def review_label(m: FieldMapping) -> str:
    if m.review_status in (ReviewStatus.NEEDS_REVIEW, ReviewStatus.PENDING):
        return REQUIRES_REVIEW
    return m.review_status.value.replace("_", " ")


def evidence_text(m: FieldMapping, limit: int = 3) -> str:
    parts = []
    for e in m.evidence[:limit]:
        line = (e.location or "").split(":", 1)[0]
        parts.append(f"{e.source_file} ({line})" if line else e.source_file)
    if len(m.evidence) > limit:
        parts.append(f"+{len(m.evidence) - limit} more")
    return "\n".join(parts)
