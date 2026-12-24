"""'Translation objects' sheet: one block per object (name row, In/Out header, values).

Block styling is copied from the template's first block. Objects whose values are
not in the upload get an explicit "requires review" cell instead of invented entries.
"""

from __future__ import annotations

from openpyxl.worksheet.worksheet import Worksheet

from app.excel.mapping_sheet import REVIEW_FILL, SheetStats
from app.excel.profile import TranslationLayout
from app.excel.rules import REQUIRES_REVIEW
from app.excel.styles import clear_rows, letter
from app.models.document import TranslationObject


def write_translation_sheet(
    ws: Worksheet, layout: TranslationLayout, objects: list[TranslationObject]
) -> SheetStats:
    stats = SheetStats(sheet=ws.title)
    width = layout.block_width
    name_style = [ws.cell(row=layout.name_row, column=c)._style for c in (1, 2)]
    header_style = [ws.cell(row=layout.header_row, column=c)._style for c in (1, 2)]
    value_style = [ws.cell(row=layout.first_value_row, column=c)._style for c in (1, 2)]
    widths = [ws.column_dimensions[letter(c)].width for c in range(1, width + 1)]
    header_text = [ws.cell(row=layout.header_row, column=c).value or "" for c in (1, 2)]

    clear_rows(ws, 1, max(ws.max_column, width * max(len(objects), 1)))
    for i, obj in enumerate(objects):
        first = 1 + i * width
        for offset in range(width):
            ws.column_dimensions[letter(first + offset)].width = widths[offset]
        ws.cell(row=layout.name_row, column=first, value=obj.name)
        ws.merge_cells(
            start_row=layout.name_row, start_column=first, end_row=layout.name_row, end_column=first + 1
        )
        for k in range(2):
            ws.cell(row=layout.name_row, column=first + k)._style = name_style[k]
            header = ws.cell(row=layout.header_row, column=first + k, value=header_text[k])
            header._style = header_style[k]
        row = layout.first_value_row
        if not obj.entries:
            cell = ws.cell(row=row, column=first, value=f"{REQUIRES_REVIEW}: values not in upload")
            cell._style = value_style[0]
            cell.fill = REVIEW_FILL
            stats.review_rows += 1
            stats.rows += 1
            continue
        for entry in obj.entries:
            for k, value in enumerate((entry.in_value, entry.out_value)):
                cell = ws.cell(row=row, column=first + k, value=value)
                cell._style = value_style[k]
            row += 1
            stats.rows += 1
    if not objects:
        ws.cell(row=layout.name_row, column=1, value="No translation objects referenced by the package")
    return stats
