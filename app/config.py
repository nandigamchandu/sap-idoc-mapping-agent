"""Application configuration.

All settings are read from environment variables (optionally via a ``.env`` file).
Credentials are held as :class:`pydantic.SecretStr` so they never appear in
``repr()``, logs or serialized settings.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Self

from pydantic import Field, HttpUrl, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class LLMProviderName(StrEnum):
    OLLAMA = "ollama"
    AZURE_OPENAI = "azure_openai"


class AppEnvironment(StrEnum):
    LOCAL = "local"
    DEV = "dev"
    TEST = "test"
    PROD = "prod"


class LogFormat(StrEnum):
    CONSOLE = "console"
    JSON = "json"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8-sig",  # also accepts files saved by Windows Notepad with a BOM
        extra="ignore",
        case_sensitive=False,
    )

    # --- Application -------------------------------------------------------
    app_name: str = "SAP IDoc Mapping Agent"
    app_env: AppEnvironment = AppEnvironment.LOCAL
    log_level: str = Field(default="INFO", pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$")
    log_format: LogFormat = LogFormat.CONSOLE

    # --- Storage -----------------------------------------------------------
    work_dir: Path = Path("./var")
    max_upload_size_mb: int = Field(default=100, gt=0, le=2048)
    job_retention_hours: int = Field(default=24, gt=0)
    cleanup_interval_minutes: int = Field(default=60, gt=0)

    # --- Archive safety limits (zip-bomb / resource-exhaustion guards) -----
    max_extracted_size_mb: int = Field(default=500, gt=0)
    max_archive_entries: int = Field(default=20_000, gt=0)
    max_compression_ratio: int = Field(default=200, gt=1)
    max_parse_file_size_mb: int = Field(default=50, gt=0)

    # --- LLM (shared) ------------------------------------------------------
    llm_provider: LLMProviderName = LLMProviderName.OLLAMA
    llm_temperature: float | None = Field(
        default=0.0, ge=0.0, le=2.0, description="Blank: not sent (some reasoning models reject it)."
    )
    llm_timeout_seconds: float = Field(default=120.0, gt=0)

    # --- Mapping agent -----------------------------------------------------
    mapping_rules_path: Path | None = Field(
        default=None,
        description="JSON MappingRules (translation/lookup/passthrough services); default built in.",
    )
    llm_allow_package_data: bool = Field(
        default=False, description="Set true once sending package content to the LLM is approved."
    )
    agent_template_path: Path = Path("templates/mapping_spec_template.xlsx")
    agent_max_steps: int | None = Field(default=None, gt=0, description="Default: scales with the rows.")
    agent_max_tokens: int = Field(default=1_500_000, gt=0)
    agent_max_minutes: int = Field(default=60, gt=0, description="A run stops after this long.")
    tmf_values_path: Path | None = Field(
        default=None, description='JSON of TMF settings, e.g. {"IDOCType": "WMMBID01"}.'
    )
    api_token: SecretStr | None = Field(
        default=None, description="When set, the job API needs it in the X-API-Key header."
    )

    # --- Ollama ------------------------------------------------------------
    ollama_model: str = "llama3.1"
    ollama_base_url: HttpUrl = HttpUrl("http://localhost:11434")
    ollama_num_ctx: int | None = Field(
        default=None,
        ge=2048,
        description="Context window in tokens; empty = Ollama's default (often 4096). Longer prompts "
        "are cut from the start without an error, so raise it for agent runs.",
    )

    # --- Azure OpenAI ------------------------------------------------------
    azure_openai_endpoint: HttpUrl | None = None
    azure_openai_api_version: str | None = None
    azure_openai_deployment: str | None = None
    azure_openai_api_key: SecretStr | None = None

    @model_validator(mode="before")
    @classmethod
    def _empty_strings_to_none(cls, data: object) -> object:
        """Treat blank env values (``AZURE_OPENAI_ENDPOINT=``) as unset."""
        if isinstance(data, dict):
            return {k: (None if isinstance(v, str) and not v.strip() else v) for k, v in data.items()}
        return data

    @model_validator(mode="after")
    def _validate_provider_requirements(self) -> Self:
        if self.llm_provider is LLMProviderName.AZURE_OPENAI:
            missing = [
                env_name
                for env_name, value in (
                    ("AZURE_OPENAI_ENDPOINT", self.azure_openai_endpoint),
                    ("AZURE_OPENAI_API_VERSION", self.azure_openai_api_version),
                    ("AZURE_OPENAI_DEPLOYMENT", self.azure_openai_deployment),
                    ("AZURE_OPENAI_API_KEY", self.azure_openai_api_key),
                )
                if value is None
            ]
            if missing:
                raise ValueError("LLM_PROVIDER=azure_openai requires: " + ", ".join(missing))
        return self

    @property
    def max_upload_size_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024

    @property
    def max_extracted_size_bytes(self) -> int:
        return self.max_extracted_size_mb * 1024 * 1024

    @property
    def max_parse_file_size_bytes(self) -> int:
        return self.max_parse_file_size_mb * 1024 * 1024

    @property
    def ollama_base_url_str(self) -> str:
        return str(self.ollama_base_url).rstrip("/")


@lru_cache
def get_settings() -> Settings:
    """Process-wide settings singleton (overridable in tests via FastAPI DI)."""
    return Settings()
