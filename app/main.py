"""FastAPI application factory and entrypoint.

Run locally:  uv run uvicorn app.main:app --reload
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import __version__
from app.agent.jobs import JobService
from app.api.middleware import REQUEST_ID_HEADER, RequestContextMiddleware
from app.api.routes import health
from app.api.routes import jobs as job_routes
from app.api.schemas import ErrorResponse
from app.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.logging import configure_logging, get_logger
from app.llm.provider_factory import LLMProvider, create_llm_provider

logger = get_logger(__name__)


def create_app(settings: Settings | None = None, llm_provider: LLMProvider | None = None) -> FastAPI:
    """Build the app. Arguments allow tests to inject settings and a fake provider."""
    settings = settings or get_settings()
    configure_logging(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings
        app.state.llm_provider = llm_provider or create_llm_provider(settings)
        jobs = JobService(settings)
        await jobs.start()
        app.state.jobs = jobs
        logger.info(
            "app_started",
            environment=settings.app_env.value,
            llm_provider=settings.llm_provider.value,
        )
        yield
        await jobs.close()
        logger.info("app_stopped")

    app = FastAPI(
        title=settings.app_name,
        description="An agent that maps webMethods integrations and writes the mapping specification.",
        version=__version__,
        lifespan=lifespan,
    )

    app.add_middleware(RequestContextMiddleware, max_upload_bytes=settings.max_upload_size_bytes)

    @app.exception_handler(Exception)
    async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        # Details stay in the log (correlated by request id); the client gets no internals.
        request_id = getattr(request.state, "request_id", None)
        logger.error("unhandled_error", request_id=request_id, error_type=type(exc).__name__, exc_info=exc)
        body = ErrorResponse(
            error="internal_error",
            message="Internal server error",
            details={"request_id": request_id} if request_id else None,
        )
        headers = {REQUEST_ID_HEADER: request_id} if request_id else None
        return JSONResponse(status_code=500, content=body.model_dump(exclude_none=True), headers=headers)

    @app.exception_handler(AppError)
    async def _app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
        logger.warning("app_error", code=exc.code, error_message=exc.message)
        body = ErrorResponse(error=exc.code, message=exc.message, details=exc.details or None)
        return JSONResponse(status_code=exc.status_code, content=body.model_dump(exclude_none=True))

    app.include_router(health.router)
    app.include_router(job_routes.router)
    return app


app = create_app()
