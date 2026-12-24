"""Request/response schemas for health endpoints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.config import AppEnvironment, LLMProviderName
from app.llm.provider_factory import LLMHealthStatus


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"]
    app_name: str
    version: str
    environment: AppEnvironment
    llm_provider: LLMProviderName


class LLMHealthResponse(LLMHealthStatus):
    """Alias kept separate so the API contract can evolve independently of the provider model."""


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error: str
    message: str
    details: dict[str, object] | None = None


class ReadinessCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    critical: bool
    detail: str | None = None


class ReadinessResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ready", "degraded", "not_ready"]
    checks: dict[str, ReadinessCheck]
