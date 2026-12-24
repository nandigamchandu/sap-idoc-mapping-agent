"""Structural models: document types, IDoc definitions and translation objects.

Field attributes mirror the columns of the reference mapping workbook
(Data Element, Description, IDOC Segment, Idoc Field Name, Qualifier,
Type/Length, Mandatory/Optional, Position, Field Type).
"""

from __future__ import annotations

from collections import Counter
from enum import StrEnum

from pydantic import Field, StrictStr, model_validator

from app.models.base import DomainModel


class DocumentRole(StrEnum):
    SOURCE = "source"
    TARGET = "target"
    INTERMEDIATE = "intermediate"  # e.g. canonical / UDM document
    UNKNOWN = "unknown"


class Cardinality(StrEnum):
    MANDATORY = "mandatory"
    OPTIONAL = "optional"
    UNKNOWN = "unknown"


class FieldDefinition(DomainModel):
    """A field in a document type, IDoc segment, API entity or flat-file record."""

    name: StrictStr = Field(min_length=1)
    path: StrictStr = Field(min_length=1, description="Fully qualified path, e.g. 'E1MARAM/MATNR'.")
    description: StrictStr | None = None
    data_type: StrictStr | None = Field(
        default=None, description="As declared by the source, e.g. 'CHAR', 'string'."
    )
    length: int | None = Field(default=None, ge=0)
    decimals: int | None = Field(default=None, ge=0)
    cardinality: Cardinality = Cardinality.UNKNOWN
    is_list: bool = False
    qualifier: StrictStr | None = None
    reference: StrictStr | None = Field(
        default=None, description="Referenced document type (IS 'recref'), e.g. 'pkg.docs:Item'."
    )
    position: int | None = Field(
        default=None, ge=0, description="Ordinal position in fixed/delimited records."
    )
    source_file: StrictStr | None = None
    children: list[FieldDefinition] = Field(default_factory=list)

    @property
    def type_length(self) -> str | None:
        """Render as the workbook's 'Type/Length' column (e.g. 'CHAR(18)')."""
        if self.data_type is None:
            return None
        if self.length is None:
            return self.data_type
        if self.decimals:
            return f"{self.data_type}({self.length},{self.decimals})"
        return f"{self.data_type}({self.length})"


class DocumentDefinition(DomainModel):
    """A webMethods document type (IS document, XSD-derived, JSON-derived, etc.)."""

    name: StrictStr = Field(min_length=1)
    namespace: StrictStr | None = None
    role: DocumentRole = DocumentRole.UNKNOWN
    fields: list[FieldDefinition] = Field(default_factory=list)
    referenced_documents: list[StrictStr] = Field(default_factory=list)
    source_file: StrictStr


class IDocSegment(DomainModel):
    name: StrictStr = Field(min_length=1, description="Segment type, e.g. 'E1MARAM'.")
    description: StrictStr | None = None
    parent: StrictStr | None = None
    min_occurs: int | None = Field(default=None, ge=0)
    max_occurs: int | None = Field(default=None, ge=0)
    fields: list[FieldDefinition] = Field(default_factory=list)

    @model_validator(mode="after")
    def _occurs_order(self) -> IDocSegment:
        if self.min_occurs is not None and self.max_occurs is not None and self.min_occurs > self.max_occurs:
            raise ValueError("min_occurs cannot exceed max_occurs")
        return self


class IDocCompleteness(StrEnum):
    FULL_DEFINITION = "full_definition"  # taken from a document type / schema defining the IDoc
    OBSERVED_USAGE = "observed_usage"  # only segments/fields referenced by mappings (partial)


class IDocDefinition(DomainModel):
    basic_type: StrictStr = Field(min_length=1, description="e.g. 'MATMAS05'.")
    message_type: StrictStr | None = Field(default=None, description="e.g. 'MATMAS'.")
    extension: StrictStr | None = None
    segments: list[IDocSegment] = Field(default_factory=list)
    completeness: IDocCompleteness = IDocCompleteness.FULL_DEFINITION
    source_file: StrictStr
    notes: list[StrictStr] = Field(default_factory=list)


class TranslationEntry(DomainModel):
    in_value: StrictStr
    out_value: StrictStr | None = Field(
        default=None, description="None when the source table leaves it blank."
    )


class TranslationObject(DomainModel):
    """A value cross-reference table (workbook 'Translation objects' sheet)."""

    name: StrictStr = Field(min_length=1)
    description: StrictStr | None = None
    entries: list[TranslationEntry] = Field(default_factory=list)
    default_value: StrictStr | None = None
    source_file: StrictStr

    @property
    def duplicate_in_values(self) -> list[str]:
        """Duplicate keys are a data-quality finding for review, not a reason to reject source data."""
        counts = Counter(e.in_value for e in self.entries)
        return sorted(value for value, n in counts.items() if n > 1)
