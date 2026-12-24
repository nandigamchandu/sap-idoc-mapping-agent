"""Workbook profile: how extracted data is placed into the reference template.

The template's layout (header rows, column letters, prototype rows) and the
binding of template sheets to webMethods services are project conventions, so
they live in configuration (``app/templates/workbook_profile.json``), not code.
Column letters are checked against the template's header text when the workbook
is generated, so a changed template fails loudly instead of producing a misaligned
document.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, StrictStr

from app.models.base import DomainModel

DEFAULT_PROFILE = Path(__file__).resolve().parent.parent / "templates" / "workbook_profile.json"


class MappingColumns(DomainModel):
    """Column letters of the mapping sheet, with the header text expected in the header row."""

    data_element: StrictStr = "A"
    description: StrictStr = "B"
    idoc_segment: StrictStr = "C"
    idoc_field: StrictStr = "D"
    qualifier: StrictStr = "E"
    idoc_type_length: StrictStr = "F"
    sap_comments: StrictStr = "G"
    canonical_field: StrictStr = "N"
    canonical_comments: StrictStr = "O"
    target_field: StrictStr = "P"
    target_position: StrictStr = "Q"
    target_type: StrictStr = "R"
    target_comments: StrictStr = "S"
    expected_headers: dict[StrictStr, StrictStr] = Field(default_factory=dict)


class MappingLayout(DomainModel):
    header_rows: int = Field(
        default=3, ge=1, description="Rows kept from the template (title, groups, headers)."
    )
    group_row: int = 2
    section_style_row: int = Field(description="Template row whose styles are used for section rows.")
    data_style_row: int = Field(description="Template row whose styles are used for field rows.")
    columns: MappingColumns = Field(default_factory=MappingColumns)


class ControlSection(DomainModel):
    """Upstream (source → canonical) rows shown before the data, e.g. 'UDM Control'."""

    title: StrictStr
    target_marker: StrictStr = Field(description="Canonical target paths containing this text are listed.")


class MappingSheetBinding(DomainModel):
    sheet: StrictStr
    service: StrictStr = Field(description="Service namespace or its suffix, e.g. 'targetMARC.maps:mapX'.")
    upstream_services: list[StrictStr] = Field(
        default_factory=list, description="Services feeding the canonical (suffixes). Empty = all chained."
    )
    control_section: ControlSection | None = None
    data_section_title: StrictStr | None = None


class RecordSheetBinding(DomainModel):
    """Header/trailer-style sheets: fields of a named record built in a service."""

    sheet: StrictStr
    service: StrictStr
    record_name: StrictStr = Field(description="Record whose fields are documented, e.g. 'TRNH'.")
    header_rows: int = 2
    data_style_row: int = 3
    columns: dict[StrictStr, StrictStr] = Field(
        default_factory=lambda: {"field": "A", "position": "B", "type": "C", "comments": "D"}
    )


class TranslationLayout(DomainModel):
    sheet: StrictStr
    block_width: int = Field(default=3, description="Columns per object: in, out, spacer.")
    name_row: int = 1
    header_row: int = 2
    first_value_row: int = 3


class RevisionLayout(DomainModel):
    sheet: StrictStr
    title_cell: StrictStr = "D1"
    first_row: int = 3
    columns: dict[StrictStr, StrictStr] = Field(
        default_factory=lambda: {
            "date": "A",
            "version": "B",
            "reference": "C",
            "description": "D",
            "originator": "E",
        }
    )


class WorkbookProfile(DomainModel):
    mapping_layout: MappingLayout
    mapping_template_sheet: StrictStr = Field(description="Sheet cloned for services without a binding.")
    mapping_sheets: list[MappingSheetBinding] = Field(default_factory=list)
    record_sheets: list[RecordSheetBinding] = Field(default_factory=list)
    translation: TranslationLayout | None = None
    revisions: RevisionLayout | None = None
    generator_name: StrictStr = "SAP IDoc Mapping Agent"


def load_profile(path: Path | None = None) -> WorkbookProfile:
    return WorkbookProfile.model_validate_json((path or DEFAULT_PROFILE).read_text(encoding="utf-8"))


def service_matches(namespace: str, pattern: str) -> bool:
    """Exact namespace, or a suffix starting at a namespace boundary ('.' or start)."""
    return namespace == pattern or namespace.endswith("." + pattern) or namespace.endswith(":" + pattern)
