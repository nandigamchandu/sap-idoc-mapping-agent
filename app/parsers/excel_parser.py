"""Read-only Excel workbook summary (sheet names, dimensions, detected header row).

Used by the inventory to describe spreadsheets found inside packages (e.g.
cross-reference tables). It does not interpret sheet semantics.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

from openpyxl import load_workbook
from pydantic import Field, StrictStr

from app.core.exceptions import ArtifactParseError
from app.models.base import DomainModel

_HEADER_SCAN_ROWS = 10
OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # legacy .xls


class SheetSummary(DomainModel):
    name: StrictStr
    max_row: int | None = None
    max_column: int | None = None
    header_row: int | None = Field(default=None, description="1-based index of the first row with ≥2 values.")
    headers: list[StrictStr] = Field(default_factory=list)


class WorkbookSummary(DomainModel):
    sheets: list[SheetSummary] = Field(default_factory=list)


def summarize_workbook(path: Path, *, source_file: str, max_bytes: int) -> WorkbookSummary:
    size = path.stat().st_size
    if size > max_bytes:
        raise ArtifactParseError(
            f"Workbook exceeds size limit ({size} > {max_bytes} bytes)", source_file=source_file
        )
    with path.open("rb") as fh:
        if fh.read(8) == OLE2_MAGIC:
            raise ArtifactParseError(
                "Legacy .xls (OLE2) workbooks are not supported", source_file=source_file
            )
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError) as exc:
        raise ArtifactParseError(
            f"Unreadable workbook: {type(exc).__name__}", source_file=source_file
        ) from exc

    try:
        sheets = []
        for ws in workbook.worksheets:
            header_row: int | None = None
            headers: list[str] = []
            for index, row in enumerate(ws.iter_rows(max_row=_HEADER_SCAN_ROWS, values_only=True), start=1):
                values = [str(v).strip() for v in row if v is not None and str(v).strip()]
                if len(values) >= 2:
                    header_row, headers = index, values
                    break
            sheets.append(
                SheetSummary(
                    name=ws.title,
                    max_row=ws.max_row,
                    max_column=ws.max_column,
                    header_row=header_row,
                    headers=headers,
                )
            )
    finally:
        workbook.close()
    return WorkbookSummary(sheets=sheets)
