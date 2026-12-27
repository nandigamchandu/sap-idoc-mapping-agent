"""Mapping models: the core of the generated documentation.

Business rules enforced here (not left to callers):

1. Every mapping except ``unmapped`` carries at least one :class:`Evidence` item
   pointing to the artifact it came from.
2. Each mapping type has the attributes that make it meaningful
   (``direct`` needs a source field, ``constant`` needs a value, ...).
3. Confidence is bounded to [0, 1].
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Self

from pydantic import Field, StrictStr, model_validator

from app.models.base import DomainModel
from app.models.document import IDocDefinition, TranslationObject

_MAX_SNIPPET_CHARS = 500


class MappingType(StrEnum):
    DIRECT = "direct"
    TRANSFORMATION = "transformation"
    CONSTANT = "constant"
    CONDITIONAL = "conditional"
    LOOKUP = "lookup"
    TRANSLATION = "translation"
    UNMAPPED = "unmapped"


class Evidence(DomainModel):
    """Pointer to the exact place in the package that justifies a mapping."""

    source_file: StrictStr = Field(min_length=1)
    location: StrictStr | None = Field(
        default=None, description="XPath, line number, or flow step path within the file."
    )
    snippet: StrictStr | None = Field(default=None, description="Short verbatim excerpt (truncated).")
    extractor: StrictStr = Field(min_length=1, description="Parser or agent that produced this evidence.")

    @model_validator(mode="after")
    def _truncate_snippet(self) -> Self:
        if self.snippet is not None and len(self.snippet) > _MAX_SNIPPET_CHARS:
            # bypass validate_assignment recursion by writing to __dict__
            self.__dict__["snippet"] = self.snippet[:_MAX_SNIPPET_CHARS] + "…"
        return self


class TransformationDefinition(DomainModel):
    """A transformation applied in a mapping (e.g. a pub.string:* call or custom service)."""

    service: StrictStr | None = Field(
        default=None, description="Invoked service, e.g. 'pub.string:substring'."
    )
    expression: StrictStr | None = None
    inputs: dict[StrictStr, StrictStr] = Field(default_factory=dict)
    description: StrictStr | None = Field(default=None, description="Human-readable explanation.")

    @model_validator(mode="after")
    def _has_content(self) -> Self:
        if not (self.service or self.expression):
            raise ValueError("transformation requires a service or an expression")
        return self


class FieldMapping(DomainModel):
    """One source→target field relationship with full traceability."""

    mapping_id: StrictStr | None = Field(default=None, description="Stable identifier .")
    source_field: StrictStr | None = None
    target_field: StrictStr = Field(min_length=1)
    source_document: StrictStr | None = None
    target_document: StrictStr | None = None
    mapping_type: MappingType
    expression: StrictStr | None = None
    constant_value: StrictStr | None = None
    condition: StrictStr | None = None
    logic: StrictStr | None = Field(default=None, description="The rule in plain English (deterministic).")
    transformation: TransformationDefinition | None = None
    translation_object: StrictStr | None = Field(default=None, description="Name of a TranslationObject.")
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[Evidence] = Field(default_factory=list)
    source_file: StrictStr | None = None
    context: list[StrictStr] = Field(
        default_factory=list, description="Enclosing loops / flow steps, e.g. 'for each .../ItemMaster'."
    )
    notes: list[StrictStr] = Field(
        default_factory=list, description="Why confidence is reduced, unresolved origins, etc."
    )

    @model_validator(mode="after")
    def _validate_business_rules(self) -> Self:
        self._check_type_requirements()
        self._check_evidence()
        return self

    def _check_type_requirements(self) -> None:
        t = self.mapping_type
        if t is MappingType.DIRECT and not self.source_field:
            raise ValueError("direct mapping requires source_field")
        if t is MappingType.CONSTANT and self.constant_value is None:
            raise ValueError("constant mapping requires constant_value")
        if t is MappingType.TRANSFORMATION and not (self.expression or self.transformation):
            raise ValueError("transformation mapping requires expression or transformation")
        if t is MappingType.CONDITIONAL and not self.condition:
            raise ValueError("conditional mapping requires condition")
        if t is MappingType.TRANSLATION and not self.translation_object:
            raise ValueError("translation mapping requires translation_object")
        if t is MappingType.LOOKUP and not (self.expression or self.transformation):
            raise ValueError("lookup mapping requires expression or transformation describing the lookup")

    def _check_evidence(self) -> None:
        if self.mapping_type is not MappingType.UNMAPPED and not self.evidence:
            raise ValueError("every mapping except 'unmapped' requires at least one evidence item")
        if self.source_file is None and self.evidence:
            self.__dict__["source_file"] = self.evidence[0].source_file


class MappingDefinition(DomainModel):
    """All field mappings produced by one webMethods map / flow service."""

    name: StrictStr = Field(min_length=1)
    flow_service: StrictStr | None = Field(default=None, description="Namespace of the owning flow service.")
    source_document: StrictStr | None = None
    target_document: StrictStr | None = None
    field_mappings: list[FieldMapping] = Field(default_factory=list)
    source_file: StrictStr


class ValidationSeverity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class ValidationIssue(DomainModel):
    severity: ValidationSeverity
    code: StrictStr
    message: StrictStr
    target_field: StrictStr | None = None
    source_file: StrictStr | None = None


class MappingAnalysisResult(DomainModel):
    job_id: StrictStr
    package_name: StrictStr | None = None
    mappings: list[MappingDefinition] = Field(default_factory=list)
    translation_objects: list[TranslationObject] = Field(default_factory=list)
    idocs: list[IDocDefinition] = Field(default_factory=list)
    issues: list[ValidationIssue] = Field(default_factory=list)
    unsupported_files: list[StrictStr] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
