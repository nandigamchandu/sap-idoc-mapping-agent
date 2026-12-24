"""End-to-end through the HTTP API with the synthetic package (always runs; LLM mocked)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.config import Settings
from app.llm.provider_factory import OllamaProvider
from app.main import create_app
from tests.conftest import make_settings

pytestmark = pytest.mark.e2e

ANSWER = '{"description": "Calls other.pkg:enrich.", "referenced_fields": ["other.pkg:enrich"]}'


def _app(settings: Settings) -> FastAPI:
    provider = OllamaProvider(settings, chat_model=FakeListChatModel(responses=[ANSWER]))
    return create_app(settings=settings, llm_provider=provider)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(work_dir=tmp_path / "var", max_upload_size_mb=1)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(_app(settings)) as c:
        yield c


def _wait(client: TestClient, job_id: str, *statuses: str) -> dict[str, Any]:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        body: dict[str, Any] = client.get(
            f"/api/v1/mappings/{job_id}", params={"include_unmapped": True}
        ).json()
        if body["job"]["status"] in statuses:
            return body
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not reach {statuses}")


def _row(body: dict[str, Any], target: str) -> dict[str, Any]:
    return next(r["mapping"] for r in body["mappings"] if r["mapping"]["target_field"] == target)


def test_request_ids_and_error_responses(settings: Settings) -> None:
    app = _app(settings)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/health", headers={"X-Request-ID": "abc-123"}).headers["X-Request-ID"] == "abc-123"
        generated = client.get("/health", headers={"X-Request-ID": "bad id with spaces"}).headers[
            "X-Request-ID"
        ]
        assert generated != "bad id with spaces" and len(generated) == 16
        failure = client.get("/boom", headers={"X-Request-ID": "req-500"})
        assert failure.status_code == 500
        assert failure.json() == {
            "error": "internal_error",
            "message": "Internal server error",
            "details": {"request_id": "req-500"},
        }
        assert "secret" not in failure.text
        assert failure.headers["X-Request-ID"] == "req-500"


def test_oversized_upload_rejected_before_processing(client: TestClient, settings: Settings) -> None:
    payload = b"x" * (3 * 1024 * 1024)
    response = client.post("/api/v1/packages/upload", files={"file": ("big.zip", payload, "application/zip")})
    assert response.status_code == 413 and response.json()["error"] == "upload_too_large"
    jobs = settings.work_dir / "jobs"
    assert not jobs.exists() or not any(jobs.iterdir())


def test_readiness_degraded_without_template(tmp_path: Path) -> None:
    settings = make_settings(work_dir=tmp_path / "var", excel_template_path=tmp_path / "missing.xlsx")
    with TestClient(_app(settings)) as client:
        body = client.get("/health/ready").json()
        assert body["status"] == "degraded"
        assert body["checks"]["excel_template"]["ok"] is False
        assert body["checks"]["work_dir"]["ok"] and body["checks"]["checkpoint_store"]["ok"]


async def _thread_count(app: FastAPI, job_id: str) -> int:
    conn = app.state.mapping_service._conn
    async with conn.execute(
        "SELECT COUNT(DISTINCT thread_id) FROM checkpoints WHERE thread_id LIKE ?", (f"{job_id}:%",)
    ) as cursor:
        row = await cursor.fetchone()
    return int(row[0])
