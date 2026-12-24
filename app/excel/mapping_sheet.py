"""Mapping sheets (e.g. 'HCS_ItemMaster_to_MARC'): one row per target field, in record order.

Layout (from the reference workbook):

* header rows (title, column groups, column headings) are kept from the template;
* an optional control section lists upstream source → canonical rows (e.g. 'UDM Control');
* a section row per target record (e.g. 'SKU', 'SKUA'), then one row per field with
  the target field name and its position. Fields fed by several sources or conditions
  get extra rows without a field name, as in the reference;
* the IDoc segment/field and canonical (UDM) field come from end-to-end lineage;
* traceability columns are appended after the template's last column.

Nothing is invented. Values that the package does not contain (business data-element
names, field types and lengths) are left empty, and every row carries its review status.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

from openpyxl.styles import Alignment, PatternFill
from openpyxl.worksheet.worksheet import Worksheet

from app.core.exceptions import AppError
from app.excel.profile import ControlSection, MappingLayout, service_matches
from app.excel.rules import (
    NO_MAPPING,
    REQUIRES_REVIEW,
    evidence_text,
    idoc_location,
    idoc_location_in_condition,
    review_label,
    rule_text,
)
from app.excel.styles import apply_row_style, capture_row_style, clear_rows, col, letter
from app.models.document import DocumentDefinition, FieldDefinition
from app.models.flow import FlowService
from app.models.mapping import (
    ChainedFieldMapping,
    FieldMapping,
    MappingAnalysisResult,
    MappingDefinition,
    MappingType,
    ReviewStatus,
)

TRACE_HEADERS = ["Mapping Type", "Review Status", "Confidence", "Notes", "Evidence", "Mapping ID"]
TRACE_WIDTHS = [14, 16, 11, 48, 40, 22]
TRACE_GROUP = "TRACEABILITY (generated)"
REVIEW_FILL = PatternFill(fill_type="solid", fgColor="FFFFEB9C")
# IS flat-file bookkeeping fields: never part of the transmitted record (record-id is, at position 0).
FF_SYSTEM_FIELDS = {"@segment-id", "@area", "@position", "@record-count", "unDefData", "segmentCount"}
RECORD_ID = "@record-id"
_INDEX = re.compile(r"\[\d*\]")


class TemplateMismatchError(AppError):
    code = "template_mismatch"
    status_code = 500


def _norm(path: str) -> str:
    return _INDEX.sub("", path)


@dataclass
class SheetStats:
    sheet: str
    rows: int = 0
    review_rows: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class MappingSheetInput:
    analysis: MappingAnalysisResult
    service: FlowService | None
    definition: MappingDefinition | None
    target_documents: dict[str, DocumentDefinition]
    upstream_patterns: list[str] = field(default_factory=list)
    control: ControlSection | None = None
    data_section_title: str | None = None
    missing_service: str | None = None


class MappingSheetWriter:
    def __init__(self, ws: Worksheet, layout: MappingLayout) -> None:
        self.ws = ws
        self.layout = layout
        self.c = layout.columns
        self._validate_template()
        hr = layout.header_rows
        self.last_template_col = max(
            (cell.column for cell in ws[hr] if cell.value not in (None, "")),
            default=col(self.c.target_comments),
        )
        self.trace_start = self.last_template_col + 1
        self.trace_end = self.trace_start + len(TRACE_HEADERS) - 1
        self.section_style = capture_row_style(ws, layout.section_style_row, self.trace_end)
        self.data_style = capture_row_style(ws, layout.data_style_row, self.trace_end)
        self.header_style = capture_row_style(ws, hr, self.last_template_col)[self.last_template_col]
        self.group_style = capture_row_style(ws, layout.group_row, col(self.c.target_field))[
            col(self.c.target_field)
        ]
        self.row = hr + 1
        self.stats = SheetStats(sheet=ws.title)

    def _validate_template(self) -> None:
        hr = self.layout.header_rows
        for column, expected in self.c.expected_headers.items():
            actual = self.ws[f"{column}{hr}"].value
            if str(actual or "").strip() != expected:
                raise TemplateMismatchError(
                    f"Template sheet '{self.ws.title}' cell {column}{hr} is {actual!r}, expected {expected!r}"
                )

    # --- rendering primitives -----------------------------------------------------------------

    def _prepare(self) -> None:
        ws, hr = self.ws, self.layout.header_rows
        clear_rows(ws, hr + 1, max(ws.max_column, self.trace_end))
        for i, (title, width) in enumerate(zip(TRACE_HEADERS, TRACE_WIDTHS, strict=True)):
            column = self.trace_start + i
            cell = ws.cell(row=hr, column=column, value=title)
            cell._style = self.header_style
            ws.column_dimensions[letter(column)].width = width
            ws.column_dimensions[letter(column)].hidden = False
        group = ws.cell(row=self.layout.group_row, column=self.trace_start, value=TRACE_GROUP)
        group._style = self.group_style

    def _section(self, title: str) -> None:
        apply_row_style(self.ws, self.row, self.section_style)
        self.ws[f"{self.c.data_element}{self.row}"] = title
        self.row += 1

    def _data(
        self,
        values: dict[str, object],
        mapping: FieldMapping | None,
        upstream: FieldMapping | None = None,
        notes: list[str] | None = None,
        force_review: bool = False,
    ) -> None:
        ws, r = self.ws, self.row
        apply_row_style(ws, r, self.data_style)
        for column, value in values.items():
            if value not in (None, ""):
                ws[f"{column}{r}"] = value
        all_notes = list(notes or [])
        status = ""
        if mapping is not None:
            all_notes = [*mapping.notes, *all_notes]
            requires = (
                mapping.requires_review or force_review or (upstream is not None and upstream.requires_review)
            )
            status = REQUIRES_REVIEW if requires else review_label(mapping)
            if upstream is not None and upstream.requires_review:
                all_notes.append("Upstream (source → canonical) mapping requires review")
            ids = mapping.mapping_id or ""
            if upstream is not None:
                ids += f" ← {upstream.mapping_id}"
            evidence = evidence_text(mapping) + (
                f"\n{evidence_text(upstream, 1)}" if upstream is not None else ""
            )
            trace = [
                mapping.mapping_type.value,
                status,
                mapping.confidence,
                "\n".join(dict.fromkeys(all_notes)),
                evidence,
                ids,
            ]
        else:
            status = REQUIRES_REVIEW
            trace = ["", status, "", "\n".join(all_notes), "", ""]
        for i, value in enumerate(trace):
            cell = ws.cell(row=r, column=self.trace_start + i, value=value if value != "" else None)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        if status == REQUIRES_REVIEW:
            ws.cell(row=r, column=self.trace_start + 1).fill = REVIEW_FILL
            self.stats.review_rows += 1
        self.stats.rows += 1
        self.row += 1

    def _finish(self) -> None:
        last_row = max(self.row - 1, self.layout.header_rows)
        self.ws.auto_filter.ref = f"A{self.layout.header_rows}:{letter(self.trace_end)}{last_row}"

    # --- content --------------------------------------------------------------------------------

    def write(self, data: MappingSheetInput) -> SheetStats:
        self._prepare()
        if data.missing_service is not None:
            self._section(f"Service '{data.missing_service}' not found in the package")
            self._data({}, None, notes=["Bound service is not part of this upload"])
            self.stats.warnings.append(f"{self.ws.title}: service '{data.missing_service}' not found")
            self._finish()
            return self.stats
        assert data.definition is not None and data.service is not None
        upstream_defs = [
            d
            for d in data.analysis.mappings
            if data.upstream_patterns and any(service_matches(d.name, p) for p in data.upstream_patterns)
        ]
        chains = self._chains(data)
        if data.control is not None:
            self._control_section(data.control, upstream_defs)
        if data.data_section_title:
            self._section(data.data_section_title)

        usable = [m for m in data.definition.field_mappings if m.review_status is not ReviewStatus.REJECTED]
        by_target: dict[str, list[FieldMapping]] = defaultdict(list)
        for m in usable:
            by_target[(m.target_document or "") + "|" + _norm(m.target_field)].append(m)
        placed: set[str] = set()

        for output in data.service.signature.outputs:
            doc = data.target_documents.get(output.reference or "")
            if doc is None:
                continue
            top_position = 0
            for top in doc.fields:
                if top.children:
                    self._section(top.name.strip())
                    self._record_fields(output.name, top, by_target, chains, placed, data.analysis)
                elif top.name not in FF_SYSTEM_FIELDS:
                    self._field_rows(output.name, top, top_position, by_target, chains, placed, data.analysis)
                    top_position += 1

        leftovers = [m for key, rows in by_target.items() if key not in placed for m in rows]
        if leftovers:
            self._section("Other target fields")
            for m in leftovers:
                self._mapping_rows(
                    m, chains, data.analysis, first_values={self.c.target_field: m.target_field}
                )
        self._finish()
        return self.stats

    def _chains(self, data: MappingSheetInput) -> dict[str, list[ChainedFieldMapping]]:
        index: dict[str, list[ChainedFieldMapping]] = defaultdict(list)
        for chain in data.analysis.chains:
            if data.upstream_patterns and not any(
                service_matches(chain.upstream_service, p) for p in data.upstream_patterns
            ):
                continue
            index[chain.downstream_mapping_id].append(chain)
        return index

    def _control_section(self, control: ControlSection, upstream_defs: list[MappingDefinition]) -> None:
        self._section(control.title)
        for definition in upstream_defs:
            for m in definition.field_mappings:
                if (
                    m.mapping_type is MappingType.UNMAPPED
                    or m.review_status is ReviewStatus.REJECTED
                    or control.target_marker not in m.target_field
                ):
                    continue
                location = idoc_location(m.source_field)
                values: dict[str, object] = {
                    self.c.canonical_field: m.target_field,
                    self.c.canonical_comments: rule_text(m),
                }
                if location:
                    values[self.c.idoc_segment], values[self.c.idoc_field] = location
                self._data(values, m)

    def _record_fields(
        self,
        root: str,
        record: FieldDefinition,
        by_target: dict[str, list[FieldMapping]],
        chains: dict[str, list[ChainedFieldMapping]],
        placed: set[str],
        analysis: MappingAnalysisResult,
    ) -> None:
        position = 0
        names = {c.name.strip() for c in record.children}
        # Positions come from document-type field order. A record with both the flat-file
        # record identifier and an explicit RECORD_ID field is ambiguous without the schema.
        position_note = (
            "Position derived from document-type field order; this record has both @record-id and "
            "RECORD_ID, so positions may be offset by one: verify against the flat file schema"
            if RECORD_ID in names and "RECORD_ID" in names
            else None
        )
        for leaf in record.children:
            if leaf.children:
                self._section(f"{record.name.strip()}/{leaf.name.strip()}")
                self._record_fields(root, leaf, by_target, chains, placed, analysis)
                continue
            if leaf.name in FF_SYSTEM_FIELDS:
                continue
            self._field_rows(root, leaf, position, by_target, chains, placed, analysis, position_note)
            position += 1

    def _field_rows(
        self,
        root: str,
        leaf: FieldDefinition,
        position: int | None,
        by_target: dict[str, list[FieldMapping]],
        chains: dict[str, list[ChainedFieldMapping]],
        placed: set[str],
        analysis: MappingAnalysisResult,
        position_note: str | None = None,
    ) -> None:
        key = f"{root}|{_norm(leaf.path)}"
        extra = [position_note] if position_note else []
        force = position_note is not None
        placed.add(key)
        name = leaf.name.strip().lstrip("@") if leaf.name == RECORD_ID else leaf.name.strip()
        first: dict[str, object] = {self.c.target_field: name}
        if position is not None:
            first[self.c.target_position] = position
        mappings = by_target.get(key, [])
        if not mappings and leaf.name == RECORD_ID:
            first[self.c.canonical_comments] = "Record identifier, set by the flat file schema"
            self._data(
                first, None, notes=["Value is defined in the flat file schema, not in the flow", *extra]
            )
            return
        if not mappings:
            first[self.c.canonical_comments] = NO_MAPPING
            self._data(first, None, notes=["No flow step writes this field", *extra])
            return
        for i, m in enumerate(mappings):
            self._mapping_rows(
                m, chains, analysis, first_values=first if i == 0 else {}, notes=extra, force_review=force
            )

    def _mapping_rows(
        self,
        m: FieldMapping,
        chains: dict[str, list[ChainedFieldMapping]],
        analysis: MappingAnalysisResult,
        first_values: dict[str, object],
        notes: list[str] | None = None,
        force_review: bool = False,
    ) -> None:
        links = chains.get(m.mapping_id or "", [])
        upstreams: list[tuple[ChainedFieldMapping | None, FieldMapping | None]] = []
        seen: set[str] = set()
        for link in links:
            if link.upstream_mapping_id in seen:
                continue
            seen.add(link.upstream_mapping_id)
            found = analysis.find(link.upstream_mapping_id)
            upstreams.append((link, found[1] if found else None))
        if not upstreams:
            upstreams = [(None, None)]

        for i, (chain, upstream) in enumerate(upstreams):
            values: dict[str, object] = dict(first_values) if i == 0 else {}
            values[self.c.canonical_comments] = rule_text(m)
            if chain is not None:
                values[self.c.canonical_field] = chain.via_field
            elif m.source_document and m.source_field:
                values[self.c.canonical_field] = m.source_field
            row_notes = list(notes or [])
            if upstream is not None:
                location = idoc_location(upstream.source_field)
                if location is None:
                    location = idoc_location_in_condition(upstream.condition)
                    if location:
                        row_notes.append("IDoc field is referenced by the condition that chooses the value")
                if location:
                    values[self.c.idoc_segment], values[self.c.idoc_field] = location
                if (
                    idoc_location(upstream.source_field) is None
                    or upstream.mapping_type is not MappingType.DIRECT
                ):
                    values[self.c.sap_comments] = rule_text(upstream, include_ai=False)
            self._data(values, m, upstream, notes=row_notes, force_review=force_review)
