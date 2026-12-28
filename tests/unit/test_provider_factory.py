from __future__ import annotations

import httpx
import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.config import LLMProviderName, Settings
from app.core.exceptions import LLMConfigurationError
from app.llm.provider_factory import (
    AzureOpenAIProvider,
    OllamaProvider,
    _ollama_model_installed,
    create_llm_provider,
)
from tests.conftest import make_settings


def _tags_transport(models: list[str], status_code: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/tags"
        return httpx.Response(status_code, json={"models": [{"name": m} for m in models]})

    return httpx.MockTransport(handler)


def _unreachable_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    return httpx.MockTransport(handler)


class _FailingChatModel(FakeListChatModel):
    async def ainvoke(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def, override]
        raise RuntimeError("boom")


# --- factory --------------------------------------------------------------------------------


def test_factory_returns_ollama_by_default(settings: Settings) -> None:
    provider = create_llm_provider(settings)
    assert isinstance(provider, OllamaProvider)
    assert provider.name is LLMProviderName.OLLAMA
    assert provider.model_name == "llama3.1"


def test_factory_returns_azure_when_configured(azure_settings: Settings) -> None:
    provider = create_llm_provider(azure_settings)
    assert isinstance(provider, AzureOpenAIProvider)
    assert provider.model_name == "gpt-4o-mini"


def test_azure_provider_rejects_incomplete_config(settings: Settings) -> None:
    with pytest.raises(LLMConfigurationError):
        AzureOpenAIProvider(settings)


def test_ollama_chat_model_is_configured_from_settings() -> None:
    from langchain_ollama import ChatOllama

    s = make_settings(ollama_model="llama3.1", ollama_base_url="http://host:1234", llm_temperature=0.0)
    model = OllamaProvider(s).get_chat_model()
    assert isinstance(model, ChatOllama)
    assert model.model == "llama3.1"
    assert model.base_url == "http://host:1234"
    assert model.temperature == 0.0


def test_chat_model_is_cached(settings: Settings) -> None:
    provider = OllamaProvider(settings)
    assert provider.get_chat_model() is provider.get_chat_model()


def test_azure_chat_model_built_without_network(azure_settings: Settings) -> None:
    from langchain_openai import AzureChatOpenAI

    model = AzureOpenAIProvider(azure_settings).get_chat_model()
    assert isinstance(model, AzureChatOpenAI)
    assert model.deployment_name == "gpt-4o-mini"


@pytest.mark.parametrize(
    ("configured", "installed", "expected"),
    [
        ("llama3.1", {"llama3.1:latest"}, True),
        ("llama3.1", {"llama3:latest"}, False),  # llama3 is NOT llama3.1
        ("llama3.1:8b", {"llama3.1:8b"}, True),
        ("llama3.1:8b", {"llama3.1:latest"}, False),
    ],
)
def test_ollama_model_name_matching(configured: str, installed: set[str], expected: bool) -> None:
    assert _ollama_model_installed(configured, installed) is expected


# --- health checks --------------------------------------------------------------------------


async def test_ollama_health_ok_with_generation(settings: Settings) -> None:
    provider = OllamaProvider(
        settings,
        http_transport=_tags_transport(["llama3.1:latest"]),
        chat_model=FakeListChatModel(responses=["OK"]),
    )
    result = await provider.check_health()
    assert result.status == "ok"
    assert result.reachable and result.model_available and result.generation_ok
    assert result.latency_ms is not None


async def test_ollama_health_probe_only(settings: Settings) -> None:
    provider = OllamaProvider(settings, http_transport=_tags_transport(["llama3.1:latest"]))
    result = await provider.check_health(test_generation=False)
    assert result.status == "ok"
    assert result.generation_ok is None


async def test_ollama_health_model_missing(settings: Settings) -> None:
    provider = OllamaProvider(settings, http_transport=_tags_transport(["llama3:latest"]))
    result = await provider.check_health()
    assert result.status == "unavailable"
    assert result.reachable is True
    assert result.model_available is False
    assert result.detail is not None and "ollama pull llama3.1" in result.detail


async def test_ollama_health_unreachable(settings: Settings) -> None:
    provider = OllamaProvider(settings, http_transport=_unreachable_transport())
    result = await provider.check_health()
    assert result.status == "unavailable"
    assert result.reachable is False


async def test_ollama_health_server_error(settings: Settings) -> None:
    provider = OllamaProvider(settings, http_transport=_tags_transport([], status_code=500))
    result = await provider.check_health()
    assert result.status == "unavailable"


async def test_generation_failure_reports_degraded(settings: Settings) -> None:
    provider = OllamaProvider(
        settings,
        http_transport=_tags_transport(["llama3.1:latest"]),
        chat_model=_FailingChatModel(responses=["unused"]),
    )
    result = await provider.check_health()
    assert result.status == "degraded"
    assert result.generation_ok is False
    assert result.detail == "Generation failed: RuntimeError"


async def test_empty_generation_reports_degraded(settings: Settings) -> None:
    provider = OllamaProvider(
        settings,
        http_transport=_tags_transport(["llama3.1:latest"]),
        chat_model=FakeListChatModel(responses=["   "]),
    )
    result = await provider.check_health()
    assert result.status == "degraded"
    assert result.generation_ok is False


async def test_azure_health_does_not_leak_key(azure_settings: Settings) -> None:
    provider = AzureOpenAIProvider(azure_settings, chat_model=FakeListChatModel(responses=["OK"]))
    result = await provider.check_health()
    assert result.status == "ok"
    assert "test-secret-key" not in result.model_dump_json()


def test_ollama_context_window_is_passed_only_when_set() -> None:
    assert OllamaProvider(make_settings()).get_chat_model().num_ctx is None  # type: ignore[attr-defined]
    model = OllamaProvider(make_settings(ollama_num_ctx=12288)).get_chat_model()
    assert model.num_ctx == 12288  # type: ignore[attr-defined]
