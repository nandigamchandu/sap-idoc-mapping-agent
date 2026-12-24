"""A synthetic workbook shaped like the reference template (no customer content).

Sheet names, header text, column letters and prototype rows follow the default
workbook profile, so generation can be tested without the git-ignored reference file.
"""

from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Border, Font, PatternFill, Side

BOLD = Font(bold=True)
HEADER_FILL = PatternFill(fill_type="solid", fgColor="FFC0C0C0")
SECTION_FILL = PatternFill(fill_type="solid", fgColor="FFCCFFCC")
THIN = Border(
    left=Side(style="thin"), right=Side(style="thin"), top=Side(style="thin"), bottom=Side(style="thin")
)

MAPPING_HEADERS = {
    "A": "Data Element",
    "B": "Data Element Description",
    "C": "IDOC Segment",
    "D": "Idoc Field Name",
    "E": "Qualifier",
    "F": "Type/Length",
    "G": "Comments",
    "H": "S/4 API Source Entity",
    "I": "S/4 API Source Field",
    "J": "API Data Type",
    "K": "API Field Length",
    "L": "Mandatory / Optional",
    "M": "Comments",
    "N": "UDM Field",
    "O": "Comments / Valid Values",
    "P": "Field Name",
    "Q": "Position",
    "R": "Field Type",
    "S": "Comments",
}


def _mapping_sheet(wb: Workbook, name: str, title: str) -> None:
    ws = wb.create_sheet(name)
    ws["A1"] = title
    ws["A1"].font = BOLD
    ws.merge_cells("A1:C1")
    for column, text in {"C": "HCS SAP System", "H": "S/4 OTC", "N": "WEBMETHODS", "P": "MARC"}.items():
        ws[f"{column}2"] = text
        ws[f"{column}2"].font = BOLD
    ws.merge_cells("C2:G2")
    for column, text in MAPPING_HEADERS.items():
        cell = ws[f"{column}3"]
        cell.value, cell.font, cell.fill, cell.border = text, BOLD, HEADER_FILL, THIN
        ws.column_dimensions[column].width = 12 + (ord(column) - 65)
    for column in "HIJKLM":
        ws.column_dimensions[column].hidden = True
    ws["A4"] = "Old section"
    ws["A15"], ws["A15"].font, ws["A15"].fill = "SKU", BOLD, SECTION_FILL
    for column in MAPPING_HEADERS:
        ws[f"{column}25"].border = THIN
        ws[f"{column}25"] = "old content"  # template data rows must be replaced, not kept
    ws.freeze_panes = "B5"
    ws.auto_filter.ref = "A3:S30"


def _record_sheet(wb: Workbook, name: str) -> None:
    ws = wb.create_sheet(name)
    ws["A1"], ws["A1"].font = name, BOLD
    ws.merge_cells("A1:D1")
    for column, text in zip("ABCD", ["Field Name", "Position", "Field Type", "Comments"], strict=True):
        ws[f"{column}2"], ws[f"{column}2"].font = text, BOLD
        ws[f"{column}3"].border = THIN
    ws["A3"] = "OLD_FIELD"


def build_template(path: Path) -> Path:
    wb = Workbook()
    revisions = wb.active
    assert revisions is not None
    revisions.title = "Revisions"
    revisions["A1"], revisions["D1"] = "Revision History", "Old title"
    for column, text in zip(
        "ABCDE", ["Date", "Version #", "Reference#", "Description", "Originator"], strict=True
    ):
        revisions[f"{column}2"], revisions[f"{column}2"].font = text, BOLD
        revisions[f"{column}3"].border = THIN
    revisions["D3"] = "Old revision entry"
    _mapping_sheet(wb, "HCS_ItemMaster_to_MARC", "Item Master")
    _mapping_sheet(wb, "HCS_ItemClassification_to_MARC", "Item Classification")
    _record_sheet(wb, "MARC Header")
    _record_sheet(wb, "MARC Trailer")
    xref = wb.create_sheet("Translation objects")
    xref["A1"], xref["A1"].font = "OLD_OBJECT", BOLD
    xref.merge_cells("A1:B1")
    xref["A2"], xref["B2"] = "In Value", "Out Value"
    xref["A3"], xref["B3"] = "X", "Y"
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path
