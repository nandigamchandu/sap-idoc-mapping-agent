"""Header / trailer sheets: fields of a named record (e.g. 'TRNH') built inside a service.

The fields and the values assigned to them are traced from the flow (they are
usually inputs to a record-building service rather than declared outputs).
Positions and field types are defined by a flat file schema, which is often in
another package. When they are not available they are left empty and the row is
marked for review.
"""

from __future__ import annotations

from openpyxl.styles import Alignment
from openpyxl.worksheet.worksheet import Worksheet

from app.excel.mapping_sheet import REVIEW_FILL, SheetStats
from app.excel.profile import RecordSheetBinding
from app.excel.rules import REQUIRES_REVIEW, evidence_text, rule_text
from app.excel.styles import apply_row_style, capture_row_style, clear_rows, col, letter
from app.models.flow import FlowService
from app.models.mapping import FieldMapping, MappingType
from app.parsers.flow_lineage import trace_flow
from app.parsers.flow_parser import iter_map_operations
from app.parsers.flow_path import parse_path
from app.parsers.mapping_extractor import MappingExtractor
from app.parsers.mapping_rules import MappingRules

TRACE_HEADERS = ["Review Status", "Notes", "Evidence"]


def record_field_mappings(service: FlowService, record_name: str, rules: MappingRules) -> list[FieldMapping]:
    """Mappings that write ``<...>/<record_name>/<field>`` anywhere in the service."""
    roots = set()
    for op in iter_map_operations(service.steps):
        for attr in ("to_path", "field"):
            raw = getattr(op, attr, None)
            if isinstance(raw, str):
                path = parse_path(raw)
                if record_name in [s.name for s in path.segments[:-1]]:
                    roots.add(path.root)
    if not roots:
        return []
    trace = trace_flow(
        service,
        service_outputs=rules.declared_outputs(),
        passthrough={r.service: r for r in rules.passthrough_services},
        extra_targets=roots,
    )
    definition = MappingExtractor(rules).extract(service, trace, {})
    return [m for m in definition.field_mappings if f"{record_name}/" in m.target_field]


def _field_name(m: FieldMapping, record_name: str) -> str:
    return m.target_field.split(f"{record_name}/", 1)[1].split("/")[0]


def _comment(m: FieldMapping) -> str:
    if m.mapping_type is MappingType.CONSTANT and m.constant_value is not None and not m.condition:
        return f'"{m.constant_value}"'  # the reference writes constants as "TRNH"
    return rule_text(m)


def write_record_sheet(
    ws: Worksheet, binding: RecordSheetBinding, service: FlowService | None, rules: MappingRules
) -> SheetStats:
    stats = SheetStats(sheet=ws.title)
    cols = binding.columns
    last_template_col = max(col(c) for c in cols.values())
    trace_start = last_template_col + 1
    header_style = capture_row_style(ws, binding.header_rows, last_template_col)[last_template_col]
    data_style = capture_row_style(ws, binding.data_style_row, last_template_col)
    clear_rows(ws, binding.header_rows + 1, max(ws.max_column, trace_start + len(TRACE_HEADERS)))
    for i, title in enumerate(TRACE_HEADERS):
        cell = ws.cell(row=binding.header_rows, column=trace_start + i, value=title)
        cell._style = header_style
        ws.column_dimensions[letter(trace_start + i)].width = [16, 60, 50][i]

    row = binding.header_rows + 1
    mappings = record_field_mappings(service, binding.record_name, rules) if service is not None else []
    if service is None:
        stats.warnings.append(f"{ws.title}: service '{binding.service}' not found")
    elif not mappings:
        stats.warnings.append(f"{ws.title}: record '{binding.record_name}' not built in {service.namespace}")

    grouped: dict[str, list[FieldMapping]] = {}
    for m in mappings:
        grouped.setdefault(_field_name(m, binding.record_name), []).append(m)
    note = (
        "Position and field type are defined by the flat file schema, which is not in this upload"
        if service is not None
        else f"Service '{binding.service}' not found in the package"
    )
    if not grouped:
        grouped = {"": []}
    for name, rows in grouped.items():
        apply_row_style(ws, row, data_style)
        if name:
            ws[f"{cols['field']}{row}"] = name
            ws[f"{cols['comments']}{row}"] = "\n".join(dict.fromkeys(_comment(m) for m in rows))
        notes = [note, *dict.fromkeys(n for m in rows for n in m.notes)]
        trace = [REQUIRES_REVIEW, "\n".join(notes), "\n".join(evidence_text(m, 1) for m in rows[:3])]
        for i, value in enumerate(trace):
            cell = ws.cell(row=row, column=trace_start + i, value=value or None)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws.cell(row=row, column=trace_start).fill = REVIEW_FILL
        stats.rows += 1
        stats.review_rows += 1
        row += 1
    return stats
