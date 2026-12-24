"""Compare a generated workbook's layout with its template.

Checks, for every template sheet: the sheet still exists (same name), header-row
values and styles (font, fill, border, alignment) are unchanged, column widths and
hidden flags of template columns are unchanged, header-row merges are kept, and
freeze panes are kept. Returns human-readable differences (empty = faithful).
"""

from __future__ import annotations

from pathlib import Path

from openpyxl import load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.utils import column_index_from_string


def _style_key(cell: Cell) -> tuple[object, ...]:
    return (
        cell.font.b,
        cell.font.i,
        cell.font.sz,
        cell.font.name,
        cell.fill.fill_type,
        str(cell.fill.fgColor.rgb) if cell.fill.fgColor is not None else None,
        cell.border.left.style,
        cell.border.right.style,
        cell.border.top.style,
        cell.border.bottom.style,
        cell.alignment.horizontal,
        cell.alignment.wrap_text,
    )


def compare_layout(
    template: Path, output: Path, header_rows: dict[str, int], *, regenerated: set[str] | None = None
) -> list[str]:
    """``header_rows``: sheet -> preserved header rows. ``regenerated``: sheets whose layout is
    rebuilt from data (e.g. translation blocks), checked for existence only."""
    tpl = load_workbook(template)
    out = load_workbook(output)
    issues: list[str] = []
    for ws in tpl.worksheets:
        if ws.title not in out.sheetnames:
            issues.append(f"sheet '{ws.title}' missing")
            continue
        gen = out[ws.title]
        if regenerated and ws.title in regenerated:
            continue
        rows = header_rows.get(ws.title, 0)
        last_col = max(
            (
                c.column
                for r in ws.iter_rows(min_row=1, max_row=max(rows, 1))
                for c in r
                if c.value not in (None, "")
            ),
            default=ws.max_column,
        )
        for r in range(1, rows + 1):
            for c in range(1, last_col + 1):
                a, b = ws.cell(row=r, column=c), gen.cell(row=r, column=c)
                if a.value != b.value and rows:
                    issues.append(f"{ws.title}!{a.coordinate}: value {a.value!r} -> {b.value!r}")
                if _style_key(a) != _style_key(b):
                    issues.append(f"{ws.title}!{a.coordinate}: style changed")
        for key, dim in ws.column_dimensions.items():
            if rows and column_index_from_string(key) > last_col:
                continue  # beyond the template's columns: generated columns may be appended there
            new = gen.column_dimensions[key]
            if dim.width and abs((new.width or 0) - dim.width) > 0.01:
                issues.append(f"{ws.title}: column {key} width {dim.width} -> {new.width}")
            if bool(dim.hidden) != bool(new.hidden):
                issues.append(f"{ws.title}: column {key} hidden {dim.hidden} -> {new.hidden}")
        tpl_merges = {str(m) for m in ws.merged_cells.ranges if m.max_row <= rows}
        gen_merges = {str(m) for m in gen.merged_cells.ranges}
        for missing in sorted(tpl_merges - gen_merges):
            issues.append(f"{ws.title}: header merge {missing} lost")
        if ws.freeze_panes != gen.freeze_panes:
            issues.append(f"{ws.title}: freeze panes {ws.freeze_panes} -> {gen.freeze_panes}")
    return issues
