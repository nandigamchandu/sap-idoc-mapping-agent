"""Request and response bodies of the web API that are not agent models."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agent.jobs import Job, RowView, Run
from app.config import AppEnvironment, LLMProviderName


class HealthResponse(BaseModel):
    status: Literal["ok"]
    app_name: str
    version: str
    environment: AppEnvironment
    llm_provider: LLMProviderName


class ErrorResponse(BaseModel):
    error: str
    message: str
    details: dict[str, object] | None = None


class ReadinessCheck(BaseModel):
    ok: bool
    detail: str | None = None


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: dict[str, ReadinessCheck]


class IntegrationInfo(BaseModel):
    number: int
    name: str
    style: str
    notes: list[str]


class JobResponse(BaseModel):
    job_id: str
    files: list[str]
    warnings: list[str]
    integrations: list[IntegrationInfo]
    runs: list[Run]

    @classmethod
    def build(cls, job: Job, runs: list[Run]) -> JobResponse:
        return cls(
            job_id=job.job_id,
            files=job.files,
            warnings=job.warnings,
            integrations=[
                IntegrationInfo(number=n, name=i.name, style=i.style, notes=i.notes)
                for n, i in enumerate(job.integrations, 1)
            ],
            runs=runs,
        )


class MapRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    use_llm: bool = Field(default=True, description="False: fixed rules instead of an LLM (baseline).")
    review_all: bool = Field(default=False, description="Send rows that code can confirm to the LLM too.")
    resume: bool = Field(default=False, description="Keep the model's decisions of the earlier run.")


class RowsResponse(BaseModel):
    total: int = Field(description="Rows matching the filter, before paging.")
    rows: list[RowView]
