from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from app.config import Settings
from tests.workbook_template import build_template

_ENV_PREFIXES = (
    "LLM_",
    "OLLAMA_",
    "AZURE_OPENAI_",
    "APP_",
    "LOG_",
    "WORK_DIR",
    "MAX_UPLOAD",
    "JOB_RETENTION",
    "EXCEL_",
)


@pytest.fixture(autouse=True)
def _isolated_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """Tests must not depend on the developer's env/.env, nor write into the project (./var)."""
    import os

    for key in list(os.environ):
        if key.startswith(_ENV_PREFIXES):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WORK_DIR", str(tmp_path_factory.mktemp("work")))
    # Never depend on the (git-ignored) customer reference workbook: use a synthetic template.
    template = tmp_path_factory.mktemp("template") / "template.xlsx"
    build_template(template)
    monkeypatch.setenv("EXCEL_TEMPLATE_PATH", str(template))
    yield


def make_settings(**overrides: Any) -> Settings:
    """Settings that ignore any local .env file."""
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def azure_settings() -> Settings:
    return make_settings(
        llm_provider="azure_openai",
        azure_openai_endpoint="https://example-resource.openai.azure.com",
        azure_openai_api_version="2024-10-21",
        azure_openai_deployment="gpt-4o-mini",
        azure_openai_api_key="test-secret-key",
    )


from tests.analysed_package import analysed  # noqa: E402  (shared fixture)

__all__ = ["analysed"]
