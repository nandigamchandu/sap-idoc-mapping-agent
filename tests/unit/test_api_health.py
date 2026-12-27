from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app import __version__
from app.config import Settings
from app.llm.provider_factory import OllamaProvider
from app.main import create_app


def _client(settings: Settings, models: list[str] | None) -> Iterator[TestClient]:
    def handler(request: httpx.Request) -> httpx.Response:
        if models is None:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"models": [{"name": m} for m in models]})

    provider = OllamaProvider(
        settings,
        http_transport=httpx.MockTransport(handler),
        chat_model=FakeListChatModel(responses=["OK"]),
    )
    with TestClient(create_app(settings=settings, llm_provider=provider)) as client:
        yield client


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    yield from _client(settings, ["llama3.1:latest"])


@pytest.fixture
def client_without_model(settings: Settings) -> Iterator[TestClient]:
    yield from _client(settings, ["llama3:latest"])


@pytest.fixture
def client_ollama_down(settings: Settings) -> Iterator[TestClient]:
    yield from _client(settings, None)


def test_health(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["llm_provider"] == "ollama"
    assert body["version"] == __version__


def test_llm_health_ok(client: TestClient) -> None:
    response = client.get("/api/v1/llm/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["model"] == "llama3.1"
    assert body["generation_ok"] is True


def test_llm_health_probe_only(client: TestClient) -> None:
    response = client.get("/api/v1/llm/health", params={"test_generation": "false"})
    assert response.status_code == 200
    assert response.json()["generation_ok"] is None


def test_llm_health_model_missing_returns_503(client_without_model: TestClient) -> None:
    response = client_without_model.get("/api/v1/llm/health")
    assert response.status_code == 503
    assert response.json()["model_available"] is False


def test_llm_health_ollama_down_returns_503(client_ollama_down: TestClient) -> None:
    response = client_ollama_down.get("/api/v1/llm/health")
    assert response.status_code == 503
    assert response.json()["reachable"] is False


def test_openapi_schema_available(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert "/health" in paths
    assert "/api/v1/llm/health" in paths
