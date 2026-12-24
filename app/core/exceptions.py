"""Application exception hierarchy.

Every exception carries a stable machine-readable ``code`` and an HTTP status,
so API handlers can translate them uniformly without leaking internals.
"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """Base class for all expected application errors."""

    code: str = "app_error"
    status_code: int = 500

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ConfigurationError(AppError):
    code = "configuration_error"
    status_code = 500


class LLMProviderError(AppError):
    code = "llm_provider_error"
    status_code = 502


class LLMConfigurationError(LLMProviderError):
    code = "llm_configuration_error"
    status_code = 500


class LLMConnectivityError(LLMProviderError):
    code = "llm_connectivity_error"
    status_code = 503


class ValidationFailedError(AppError):
    code = "validation_failed"
    status_code = 422


class NotFoundError(AppError):
    code = "not_found"
    status_code = 404


class JobNotFoundError(NotFoundError):
    code = "job_not_found"


class InvalidUploadError(AppError):
    """The upload is not an acceptable package (wrong type, empty, not a ZIP)."""

    code = "invalid_upload"
    status_code = 400


class UploadTooLargeError(AppError):
    code = "upload_too_large"
    status_code = 413


class UnsafeArchiveError(AppError):
    """The ZIP violates a safety rule (path traversal, symlink, zip bomb, encryption...)."""

    code = "unsafe_archive"
    status_code = 400


class ArtifactParseError(AppError):
    """A single artifact could not be parsed. Usually recorded in the inventory, not raised to clients."""

    code = "artifact_parse_error"
    status_code = 422

    def __init__(self, message: str, *, source_file: str | None = None) -> None:
        super().__init__(message, details={"source_file": source_file} if source_file else None)
        self.source_file = source_file


class ConflictError(AppError):
    """The request conflicts with the job's current state (e.g. analysis already running)."""

    code = "conflict"
    status_code = 409
