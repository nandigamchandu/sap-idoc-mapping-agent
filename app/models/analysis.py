"""Models produced by the analysis workflow stages (kept small: they live in graph state)."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import Field, StrictStr, model_validator

from app.models.base import DomainModel
from app.models.mapping import MappingType, ValidationIssue

# --- package classification -----------------------------------------------------------------------


class PackageSummary(DomainModel):
    name: StrictStr
    version: StrictStr | None = None
    build: StrictStr | None = None
    dependencies: list[StrictStr] = Field(default_factory=list)
    missing_dependencies: list[StrictStr] = Field(default_factory=list)


class PackageClassification(DomainModel):
    packages: list[PackageSummary] = Field(default_factory=list)
    artifact_counts: dict[StrictStr, int] = Field(default_factory=dict)
    status_counts: dict[StrictStr, int] = Field(default_factory=dict)
    flow_service_count: int = 0
    document_type_count: int = 0
    warnings: list[StrictStr] = Field(default_factory=list)


class ParseSummary(DomainModel):
    document_types: int = 0
    flow_services: int = 0
    idocs: int = 0
    failures: list[StrictStr] = Field(default_factory=list)


# --- structure ------------------------------------------------------------------------------------


class ServiceRole(StrEnum):
    IDOC_INBOUND = "idoc_inbound"  # reads an IDoc, writes documents (e.g. IDoc -> canonical)
    IDOC_OUTBOUND = "idoc_outbound"  # writes an IDoc (e.g. canonical -> IDoc)
    DOCUMENT_MAP = "document_map"  # document in, document out
    PROCESS = "process"  # orchestrates other services of the package
    UTILITY = "utility"  # outputs only simple values
    NO_OUTPUTS = "no_outputs"


class ServiceProfile(DomainModel):
    namespace: StrictStr
    role: ServiceRole
    source_documents: list[StrictStr] = Field(default_factory=list, description="Document-typed inputs.")
    target_documents: list[StrictStr] = Field(default_factory=list, description="Document-typed outputs.")
    idoc_types_read: list[StrictStr] = Field(default_factory=list)
    idoc_types_written: list[StrictStr] = Field(default_factory=list)
    invokes: list[StrictStr] = Field(default_factory=list)
    invoked_by: list[StrictStr] = Field(default_factory=list)


class DocumentChain(DomainModel):
    upstream_service: StrictStr
    downstream_service: StrictStr
    via_document: StrictStr = Field(description="Pipeline document written upstream and read downstream.")


class StructureAnalysis(DomainModel):
    services: list[ServiceProfile] = Field(default_factory=list)
    chains: list[DocumentChain] = Field(default_factory=list)

    def profile(self, namespace: str) -> ServiceProfile | None:
        return next((s for s in self.services if s.namespace == namespace), None)


class ExtractionSummary(DomainModel):
    services_with_mappings: int = 0
    field_mappings: int = 0
    unmapped_fields: int = 0
    chained_mappings: int = 0
    translation_objects: int = 0


# --- interpretation (LLM) -------------------------------------------------------------------------


class InterpretationSummary(DomainModel):
    enabled: bool
    provider: StrictStr | None = None
    model: StrictStr | None = None
    candidate_expressions: int = 0
    generated: int = 0
    from_cache: int = 0
    rejected: int = Field(default=0, description="LLM output mentioned fields absent from the evidence.")
    failed: int = 0
    skipped_over_limit: int = 0
    annotated_mappings: int = 0
    warnings: list[StrictStr] = Field(default_factory=list)


# --- validation -----------------------------------------------------------------------------------


class ValidationReport(DomainModel):
    status_counts: dict[StrictStr, int] = Field(default_factory=dict)
    mapped_needing_review: int = 0
    unmapped_fields: int = 0
    issues: list[ValidationIssue] = Field(default_factory=list)
    review_required: bool = False
    blocking_reasons: list[StrictStr] = Field(default_factory=list)


# --- human review ---------------------------------------------------------------------------------


class MappingCorrection(DomainModel):
    """Fields a reviewer may correct. Omitted fields are left unchanged."""

    source_field: StrictStr | None = None
    source_document: StrictStr | None = None
    mapping_type: MappingType | None = None
    expression: StrictStr | None = None
    constant_value: StrictStr | None = None
    condition: StrictStr | None = None
    translation_object: StrictStr | None = None


class ReviewDecision(DomainModel):
    mapping_id: StrictStr = Field(min_length=1)
    action: Literal["approve", "reject", "correct"]
    correction: MappingCorrection | None = None
    ai_description: Literal["accept", "reject"] | None = Field(
        default=None, description="Verdict on the AI-written explanation, if any."
    )
    comment: StrictStr | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _correction_matches_action(self) -> ReviewDecision:
        if self.action == "correct" and self.correction is None:
            raise ValueError("action 'correct' requires a correction")
        if self.action != "correct" and self.correction is not None:
            raise ValueError("a correction is only allowed with action 'correct'")
        return self


class ReviewSubmission(DomainModel):
    reviewer: StrictStr = Field(min_length=1, max_length=200)
    decisions: list[ReviewDecision] = Field(default_factory=list)
    finalize: bool = Field(
        default=False,
        description="Proceed to Excel generation even if some mappings still need review "
        "(they are marked as requiring review in the output).",
    )


class ReviewRound(DomainModel):
    reviewer: StrictStr
    submitted_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    applied: int = 0
    errors: list[StrictStr] = Field(default_factory=list)
    pending_after: int = 0
    finalized: bool = False


class ExcelStatus(DomainModel):
    generated: bool = False
    output_file: StrictStr | None = None
    message: StrictStr | None = None
