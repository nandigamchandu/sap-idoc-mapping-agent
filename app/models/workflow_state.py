"""Job lifecycle models shared by the API and (from Phase 4) the LangGraph state."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import Field, StrictStr

from app.models.base import DomainModel


class JobStatus(StrEnum):
    UPLOADED = "uploaded"
    EXTRACTING = "extracting"
    ANALYZING = "analyzing"
    AWAITING_REVIEW = "awaiting_review"
    GENERATING_EXCEL = "generating_excel"
    COMPLETED = "completed"
    FAILED = "failed"


class WorkflowStage(StrEnum):
    """Mirrors the LangGraph nodes, in execution order."""

    ZIP_EXTRACTION = "zip_extraction"
    PACKAGE_CLASSIFICATION = "package_classification"
    ARTIFACT_PARSING = "artifact_parsing"
    STRUCTURE_ANALYSIS = "structure_analysis"
    MAPPING_EXTRACTION = "mapping_extraction"
    MAPPING_INTERPRETATION = "mapping_interpretation"
    MAPPING_VALIDATION = "mapping_validation"
    HUMAN_REVIEW = "human_review"
    EXCEL_GENERATION = "excel_generation"


class StageError(DomainModel):
    stage: WorkflowStage
    code: StrictStr
    message: StrictStr
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class JobRecord(DomainModel):
    job_id: StrictStr = Field(pattern=r"^[0-9a-f]{32}$")
    source_archive: StrictStr | None = None
    source_archives: list[StrictStr] = Field(default_factory=list)
    status: JobStatus = JobStatus.UPLOADED
    current_stage: WorkflowStage | None = None
    analysis_run: int = Field(
        default=0, ge=0, description="Incremented per analysis; names the graph thread."
    )
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    errors: list[StageError] = Field(default_factory=list)


class StageEvent(DomainModel):
    stage: WorkflowStage
    status: StrictStr = Field(description="completed | failed | skipped | interrupted")
    started_at: datetime
    finished_at: datetime
    message: StrictStr | None = None
