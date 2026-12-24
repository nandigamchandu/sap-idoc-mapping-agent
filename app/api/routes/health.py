"""Health endpoints: process liveness and LLM connectivity."""

from __future__ import annotations

import tempfile

from fastapi import APIRouter, Query, Request, Response, status

from app import __version__
from app.api.dependencies import LLMProviderDep, SettingsDep
from app.api.schemas.health import HealthResponse, LLMHealthResponse, ReadinessCheck, ReadinessResponse

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse)
async def health(settings: SettingsDep) -> HealthResponse:
    """Liveness check. Does not call the LLM, so it stays fast and dependency-free."""
    return HealthResponse(
        status="ok",
        app_name=settings.app_name,
        version=__version__,
        environment=settings.app_env,
        llm_provider=settings.llm_provider,
    )


@router.get(
    "/api/v1/llm/health",
    response_model=LLMHealthResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": LLMHealthResponse}},
)
async def llm_health(
    provider: LLMProviderDep,
    response: Response,
    test_generation: bool = Query(
        default=True, description="Run a tiny generation round-trip in addition to the reachability probe."
    ),
) -> LLMHealthResponse:
    """Verify the configured LLM (Ollama llama3.1 locally) is reachable and can generate."""
    result = await provider.check_health(test_generation=test_generation)
    if result.status != "ok":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return LLMHealthResponse.model_validate(result.model_dump())


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
)
async def readiness(request: Request, settings: SettingsDep, response: Response) -> ReadinessResponse:
    """Can the service do its job? Critical: writable work directory and checkpoint store.
    Non-critical (``degraded``): the Excel template. LLM status: ``/api/v1/llm/health``."""
    checks: dict[str, ReadinessCheck] = {}
    try:
        settings.work_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=settings.work_dir, prefix=".ready-"):
            pass
        checks["work_dir"] = ReadinessCheck(ok=True, critical=True)
    except OSError as exc:
        checks["work_dir"] = ReadinessCheck(
            ok=False, critical=True, detail=f"not writable: {type(exc).__name__}"
        )
    mapping_service = getattr(request.app.state, "mapping_service", None)
    checks["checkpoint_store"] = ReadinessCheck(
        ok=mapping_service is not None and mapping_service.ready, critical=True
    )
    template = settings.excel_template_path
    checks["excel_template"] = ReadinessCheck(
        ok=template.is_file(), critical=False, detail=None if template.is_file() else f"missing: {template}"
    )
    if any(not c.ok and c.critical for c in checks.values()):
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        overall = "not_ready"
    else:
        overall = "ready" if all(c.ok for c in checks.values()) else "degraded"
    return ReadinessResponse(status=overall, checks=checks)
