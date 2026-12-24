"""End-to-end through the HTTP API with the synthetic package (always runs; LLM mocked)."""

from __future__ import annotations

import io
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from openpyxl import load_workbook

from app.config import Settings
from app.llm.provider_factory import OllamaProvider
from app.main import create_app
from app.services.maintenance import purge_expired_jobs
from tests.conftest import make_settings
from tests.mapping_package import mapping_package_zip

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


def _upload(client: TestClient) -> str:
    r = client.post(
        "/api/v1/packages/upload", files={"file": ("pkg.zip", mapping_package_zip(), "application/zip")}
    )
    assert r.status_code == 201, r.text
    return str(r.json()["job_id"])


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


def test_complete_lifecycle(client: TestClient) -> None:
    assert client.get("/health").json()["status"] == "ok"
    ready = client.get("/health/ready").json()
    assert ready["status"] == "ready", ready

    job_id = _upload(client)
    inventory = client.get(f"/api/v1/packages/{job_id}/inventory").json()
    assert inventory["counts_by_kind"]["flow_service"] == 3  # incl. the deliberately broken one

    assert client.post(f"/api/v1/mappings/analyze/{job_id}").status_code == 202
    body = _wait(client, job_id, "awaiting_review")
    stages = [h["stage"] for h in body["history"]]
    assert stages[-1] == "mapping_validation" and len(stages) == 7
    note1, note2 = _row(body, "NOTE1"), _row(body, "NOTE2")
    assert note1["mapping_type"] == "unmapped" and note2["review_status"] == "needs_review"
    assert note2["ai_description"]["status"] == "unreviewed"

    decisions = [
        {
            "mapping_id": note2["mapping_id"],
            "action": "approve",
            "ai_description": "accept",
            "comment": "checked",
        },
        {
            "mapping_id": note1["mapping_id"],
            "action": "correct",
            "comment": "per functional spec",
            "correction": {"mapping_type": "constant", "constant_value": "X"},
        },
    ]
    review = client.post(
        f"/api/v1/mappings/{job_id}/review",
        json={"reviewer": "ana", "decisions": decisions, "finalize": True},
    )
    assert review.status_code == 202
    final = _wait(client, job_id, "completed")
    corrected = _row(final, "NOTE1")
    assert corrected["origin"] == "human" and corrected["constant_value"] == "X"
    assert corrected["evidence"][-1]["source_file"] == "(human review)"
    assert _row(final, "NOTE2")["ai_description"]["status"] == "accepted"
    assert final["excel"]["generated"] is True

    export = client.get(f"/api/v1/mappings/{job_id}/export")
    assert export.status_code == 200
    wb = load_workbook(io.BytesIO(export.content))
    assert any(
        "Human review: 2 decision(s) applied" in str(wb["Revisions"][f"D{r}"].value) for r in range(3, 6)
    )

    assert client.delete(f"/api/v1/packages/{job_id}").status_code == 204
    assert client.get(f"/api/v1/mappings/{job_id}").status_code == 404
    assert client.get(f"/api/v1/packages/{job_id}/inventory").status_code == 404


def test_delete_is_refused_while_running(client: TestClient) -> None:
    job_id = _upload(client)
    client.post(f"/api/v1/mappings/analyze/{job_id}")
    response = client.delete(f"/api/v1/packages/{job_id}")
    if response.status_code == 409:  # still analysing
        assert response.json()["error"] == "conflict"
    _wait(client, job_id, "awaiting_review", "completed")
    assert client.delete(f"/api/v1/packages/{job_id}").status_code in (204, 404)


def test_review_survives_application_restart(settings: Settings) -> None:
    with TestClient(_app(settings)) as first:
        job_id = _upload(first)
        first.post(f"/api/v1/mappings/analyze/{job_id}")
        _wait(first, job_id, "awaiting_review")
    with TestClient(_app(settings)) as second:  # new process: only files + SQLite checkpoints remain
        assert second.get(f"/api/v1/mappings/{job_id}").json()["job"]["status"] == "awaiting_review"
        second.post(f"/api/v1/mappings/{job_id}/review", json={"reviewer": "ana", "finalize": True})
        assert _wait(second, job_id, "completed")["excel"]["generated"] is True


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


def test_cleanup_purges_files_and_checkpoints(settings: Settings) -> None:
    app = _app(settings)
    with TestClient(app) as client:
        job_id = _upload(client)
        client.post(f"/api/v1/mappings/analyze/{job_id}")
        _wait(client, job_id, "awaiting_review")
        assert client.portal.call(_thread_count, app, job_id) == 1  # type: ignore[union-attr]

        storage = app.state.package_service.storage
        storage.update_record(
            job_id, created_at=datetime.now(UTC) - timedelta(hours=settings.job_retention_hours + 1)
        )
        removed = client.portal.call(
            purge_expired_jobs,
            app.state.package_service,  # type: ignore[union-attr]
            app.state.mapping_service,
        )
        assert removed == [job_id]
        assert client.portal.call(_thread_count, app, job_id) == 0  # type: ignore[union-attr]
        assert client.get(f"/api/v1/mappings/{job_id}").status_code == 404
