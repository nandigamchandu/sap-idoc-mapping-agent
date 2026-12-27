"""Health endpoints: process, readiness and LLM connectivity."""

from __future__ import annotations

import tempfile

from fastapi import APIRouter, Query, Request, Response, status

from app import __version__
from app.api.schemas import HealthResponse, ReadinessCheck, ReadinessResponse
from app.config import Settings
from app.llm.provider_factory import LLMHealthStatus, LLMProvider

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    """Is the process alive? Does not call the LLM."""
    settings: Settings = request.app.state.settings
    return HealthResponse(
        status="ok",
        app_name=settings.app_name,
        version=__version__,
        environment=settings.app_env,
        llm_provider=settings.llm_provider,
    )


@router.get("/health/ready", response_model=ReadinessResponse)
def readiness(request: Request, response: Response) -> ReadinessResponse:
    """Can the service do its job: is the work folder writable and the Excel template there?"""
    settings: Settings = request.app.state.settings
    try:
        settings.work_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=settings.work_dir, prefix=".ready-"):
            pass
        work_dir = ReadinessCheck(ok=True)
    except OSError as exc:
        work_dir = ReadinessCheck(ok=False, detail=f"not writable: {type(exc).__name__}")
    found = settings.agent_template_path.is_file()
    template = ReadinessCheck(ok=found, detail=None if found else f"missing: {settings.agent_template_path}")
    ready = work_dir.ok and template.ok
    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(
        status="ready" if ready else "not_ready", checks={"work_dir": work_dir, "excel_template": template}
    )


@router.get("/api/v1/llm/health", response_model=LLMHealthStatus)
async def llm_health(
    request: Request,
    response: Response,
    test_generation: bool = Query(default=True, description="Also ask the model for a short answer."),
) -> LLMHealthStatus:
    """Is the configured LLM reachable, and does it answer? Sends no package data."""
    provider: LLMProvider = request.app.state.llm_provider
    result = await provider.check_health(test_generation=test_generation)
    if result.status != "ok":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return result
