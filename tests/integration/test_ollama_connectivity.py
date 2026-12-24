"""Live check against the local Ollama server.

Skipped automatically when Ollama is not reachable, so CI without a GPU/LLM stays green.
Run explicitly:  uv run pytest -m ollama
"""

from __future__ import annotations

import httpx
import pytest

from app.llm.provider_factory import OllamaProvider
from tests.conftest import make_settings

pytestmark = [pytest.mark.integration, pytest.mark.ollama]


def _ollama_reachable(base_url: str) -> bool:
    try:
        return httpx.get(f"{base_url}/api/tags", timeout=2.0).status_code == 200
    except httpx.HTTPError:
        return False


async def test_live_llama31_generation() -> None:
    settings = make_settings()
    if not _ollama_reachable(settings.ollama_base_url_str):
        pytest.skip(f"Ollama not reachable at {settings.ollama_base_url_str}")

    result = await OllamaProvider(settings).check_health(test_generation=True)

    assert result.reachable, result.detail
    assert result.model_available, result.detail
    assert result.generation_ok, result.detail
    assert result.status == "ok"
