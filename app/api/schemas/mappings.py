"""Request/response schemas for mapping analysis endpoints."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.analysis import (
    ExcelStatus,
    ExtractionSummary,
    InterpretationSummary,
    PackageClassification,
    ParseSummary,
    ReviewRound,
    ServiceProfile,
    ValidationReport,
)
from app.models.document import TranslationObject
from app.models.mapping import ChainedFieldMapping, FieldMapping
from app.models.workflow_state import JobRecord, JobStatus, StageError, StageEvent, WorkflowStage


class AnalysisStatusResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str
    status: JobStatus
    current_stage: WorkflowStage | None
    analysis_run: int
    updated_at: datetime
    errors: list[StageError]

    @classmethod
    def from_record(cls, record: JobRecord) -> AnalysisStatusResponse:
        return cls(
            job_id=record.job_id,
            status=record.status,
            current_stage=record.current_stage,
            analysis_run=record.analysis_run,
            updated_at=record.updated_at,
            errors=record.errors,
        )


class MappingRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service: str
    mapping: FieldMapping


class MappingResultsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job: AnalysisStatusResponse
    classification: PackageClassification | None = None
    parse_summary: ParseSummary | None = None
    services: list[ServiceProfile] = Field(default_factory=list)
    extraction: ExtractionSummary | None = None
    interpretation: InterpretationSummary | None = None
    validation: ValidationReport | None = None
    review_rounds: list[ReviewRound] = Field(default_factory=list)
    excel: ExcelStatus | None = None
    history: list[StageEvent] = Field(default_factory=list)
    total: int = Field(default=0, description="Rows matching the filters (before paging).")
    offset: int = 0
    limit: int = 0
    mappings: list[MappingRow] = Field(default_factory=list)
    chains: list[ChainedFieldMapping] | None = None
    translation_objects: list[TranslationObject] = Field(default_factory=list)
