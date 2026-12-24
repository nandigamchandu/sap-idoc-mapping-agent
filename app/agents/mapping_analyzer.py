"""Mapping analysis (deterministic): compose end-to-end lineage across document chains.

For a chain A → B via document D, a downstream mapping in B that reads field
``D/x`` is joined with every upstream mapping in A that writes ``D/x``. The
result references both underlying mappings, so evidence stays with them and
nothing new is asserted. Indices are ignored when matching (``ItemMaster[0]``
equals ``ItemMaster``). Rejected mappings are never joined.
"""

from __future__ import annotations

import re
from collections import defaultdict

from app.models.analysis import StructureAnalysis
from app.models.mapping import (
    ChainedFieldMapping,
    FieldMapping,
    MappingAnalysisResult,
    MappingType,
    ReviewStatus,
)

_INDEX = re.compile(r"\[\d*\]")
_SEPARATOR = "; "


def _norm(path: str) -> str:
    return _INDEX.sub("", path)


def _usable(m: FieldMapping) -> bool:
    return (
        m.mapping_id is not None
        and m.mapping_type is not MappingType.UNMAPPED
        and m.review_status is not ReviewStatus.REJECTED
    )


def compose_chains(
    analysis: MappingAnalysisResult, structure: StructureAnalysis
) -> list[ChainedFieldMapping]:
    by_service = {d.name: d for d in analysis.mappings}
    chained: list[ChainedFieldMapping] = []
    seen: set[tuple[str, str, str]] = set()
    for chain in structure.chains:
        upstream = by_service.get(chain.upstream_service)
        downstream = by_service.get(chain.downstream_service)
        if upstream is None or downstream is None:
            continue
        writers: dict[str, list[FieldMapping]] = defaultdict(list)
        for m in upstream.field_mappings:
            if _usable(m) and m.target_document == chain.via_document:
                writers[_norm(m.target_field)].append(m)

        for down in downstream.field_mappings:
            if not _usable(down) or not down.source_field or not down.source_document:
                continue
            if chain.via_document not in down.source_document.split(_SEPARATOR):
                continue
            for via_field in down.source_field.split(_SEPARATOR):
                for up in writers.get(_norm(via_field), []):
                    assert up.mapping_id is not None and down.mapping_id is not None
                    key = (up.mapping_id, down.mapping_id, _norm(via_field))
                    if key in seen:
                        continue
                    seen.add(key)
                    chained.append(
                        ChainedFieldMapping(
                            upstream_service=upstream.name,
                            upstream_mapping_id=up.mapping_id,
                            downstream_service=downstream.name,
                            downstream_mapping_id=down.mapping_id,
                            via_document=chain.via_document,
                            via_field=via_field,
                            source_document=up.source_document,
                            source_field=up.source_field or up.constant_value,
                            target_document=down.target_document or "",
                            target_field=down.target_field,
                        )
                    )
    return chained
