from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import LLMProviderName, Settings
from tests.conftest import make_settings


def test_defaults_target_local_ollama_llama31(settings: Settings) -> None:
    assert settings.llm_provider is LLMProviderName.OLLAMA
    assert settings.ollama_model == "llama3.1"
    assert settings.ollama_base_url_str == "http://localhost:11434"
    assert settings.llm_temperature == 0.0


def test_reads_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_MODEL", "llama3.1:8b")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.internal:11434/")
    s = make_settings()
    assert s.ollama_model == "llama3.1:8b"
    assert s.ollama_base_url_str == "http://ollama.internal:11434"


def test_azure_requires_all_settings() -> None:
    with pytest.raises(ValidationError) as exc:
        make_settings(llm_provider="azure_openai", azure_openai_deployment="gpt-4o")
    msg = str(exc.value)
    assert "AZURE_OPENAI_ENDPOINT" in msg
    assert "AZURE_OPENAI_API_KEY" in msg
    assert "AZURE_OPENAI_DEPLOYMENT" not in msg.split("requires:")[1]


def test_blank_env_values_are_treated_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "  ")
    s = make_settings()
    assert s.azure_openai_endpoint is None
    assert s.azure_openai_api_key is None


def test_api_key_is_never_exposed_in_repr_or_dump(azure_settings: Settings) -> None:
    assert "test-secret-key" not in repr(azure_settings)
    assert "test-secret-key" not in azure_settings.model_dump_json()
    assert azure_settings.azure_openai_api_key is not None
    assert azure_settings.azure_openai_api_key.get_secret_value() == "test-secret-key"


def test_unknown_provider_rejected() -> None:
    with pytest.raises(ValidationError):
        make_settings(llm_provider="openai_public")


def test_max_upload_bytes(settings: Settings) -> None:
    assert settings.max_upload_size_bytes == 100 * 1024 * 1024
