"""HTTP middleware: request correlation and early rejection of oversized uploads."""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Awaitable, Callable

import structlog
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from app.api.schemas.health import ErrorResponse
from app.core.logging import get_logger

logger = get_logger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MULTIPART_OVERHEAD = 1024 * 1024


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Assigns a request ID (or accepts a safe client-supplied one), binds it to every log line
    and returns it in ``X-Request-ID``. Rejects uploads whose declared size exceeds the limit
    before the body is read (multipart parsing would otherwise spool it to disk first)."""

    def __init__(self, app: ASGIApp, *, max_upload_bytes: int) -> None:
        super().__init__(app)
        self.max_upload_bytes = max_upload_bytes

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        supplied = request.headers.get(REQUEST_ID_HEADER, "")
        request_id = supplied if _VALID_REQUEST_ID.fullmatch(supplied) else uuid.uuid4().hex[:16]
        request.state.request_id = request_id  # shared with error handlers outside this middleware
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)
        started = time.perf_counter()
        try:
            response = self._too_large(request) or await call_next(request)
        finally:
            structlog.contextvars.unbind_contextvars("request_id")
        response.headers[REQUEST_ID_HEADER] = request_id
        logger.info(
            "request_completed",
            request_id=request_id,
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return response

    def _too_large(self, request: Request) -> Response | None:
        if request.method != "POST" or not request.url.path.endswith("/packages/upload"):
            return None
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > self.max_upload_bytes + _MULTIPART_OVERHEAD:
            body = ErrorResponse(error="upload_too_large", message="Upload exceeds the configured size limit")
            return JSONResponse(status_code=413, content=body.model_dump(exclude_none=True))
        return None
