"""'Revisions' sheet: replaced by the generated document's own history.

The template's history belongs to the template, not to the generated document.
The generated history records the extraction run and every human review round.
"""

from __future__ import annotations

from datetime import UTC, datetime

from openpyxl.worksheet.worksheet import Worksheet

from app.excel.mapping_sheet import SheetStats
from app.excel.profile import RevisionLayout
from app.excel.styles import apply_row_style, capture_row_style, clear_rows, col
from app.models.analysis import ReviewRound


def write_revision_sheet(
    ws: Worksheet,
    layout: RevisionLayout,
    *,
    title: str,
    reference: str,
    summary: str,
    generator: str,
    reviews: list[ReviewRound],
) -> SheetStats:
    stats = SheetStats(sheet=ws.title)
    cols = layout.columns
    last = max(col(c) for c in cols.values())
    style = capture_row_style(ws, layout.first_row, last)
    clear_rows(ws, layout.first_row, last)
    ws[layout.title_cell] = title

    entries: list[tuple[datetime, str, str]] = [(datetime.now(UTC), summary, generator)]
    entries += [
        (
            r.submitted_at,
            f"Human review: {r.applied} decision(s) applied"
            + (", finalized" if r.finalized else "")
            + (f"; {len(r.errors)} rejected" if r.errors else ""),
            r.reviewer,
        )
        for r in reviews
    ]
    for i, (when, description, originator) in enumerate(sorted(entries, key=lambda e: e[0])):
        row = layout.first_row + i
        apply_row_style(ws, row, style)
        ws[f"{cols['date']}{row}"] = when.date()
        ws[f"{cols['version']}{row}"] = f"G{i + 1}"
        ws[f"{cols['reference']}{row}"] = reference
        ws[f"{cols['description']}{row}"] = description
        ws[f"{cols['originator']}{row}"] = originator
        stats.rows += 1
    return stats
