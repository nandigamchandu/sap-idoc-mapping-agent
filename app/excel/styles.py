"""Low-level worksheet helpers: style capture/apply and clearing generated areas."""

from __future__ import annotations

from copy import copy

from openpyxl.cell.cell import Cell
from openpyxl.styles.cell_style import StyleArray
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

RowStyle = dict[int, object]  # column index -> openpyxl StyleArray


def capture_row_style(ws: Worksheet, row: int, last_col: int) -> RowStyle:
    return {c: copy(ws.cell(row=row, column=c)._style) for c in range(1, last_col + 1)}


def apply_row_style(ws: Worksheet, row: int, style: RowStyle) -> None:
    for col, value in style.items():
        ws.cell(row=row, column=col)._style = copy(value)


def copy_cell_style(src: Cell, dst: Cell) -> None:
    dst._style = copy(src._style)


def clear_rows(ws: Worksheet, first_row: int, last_col: int | None = None) -> None:
    """Remove values, styles, merges, heights and hidden flags from ``first_row`` downwards."""
    last_col = last_col or ws.max_column
    for merged in list(ws.merged_cells.ranges):
        if merged.max_row >= first_row:
            ws.unmerge_cells(str(merged))
    for row in ws.iter_rows(min_row=first_row, max_row=ws.max_row, max_col=last_col):
        for cell in row:
            cell.value = None
            cell._style = StyleArray()  # default style
            cell.hyperlink = None
            cell.comment = None
    for index in [r for r in ws.row_dimensions if r >= first_row]:
        del ws.row_dimensions[index]


def col(letter: str) -> int:
    return int(column_index_from_string(letter))


def letter(index: int) -> str:
    return str(get_column_letter(index))


def last_used_column(ws: Worksheet, rows: range) -> int:
    last = 1
    for r in rows:
        for c in range(1, ws.max_column + 1):
            if ws.cell(row=r, column=c).value not in (None, ""):
                last = max(last, c)
    return last
