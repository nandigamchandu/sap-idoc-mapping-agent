"""The web API from upload to download, with the synthetic package and no LLM."""

from __future__ import annotations

import io
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.config import Settings
from app.llm.provider_factory import OllamaProvider
from app.main import create_app
from tests.agent_package import write_upload
from tests.conftest import make_settings

pytestmark = pytest.mark.e2e
JOBS = "/api/v1/jobs"
TEMPLATE = Path(__file__).parents[2] / "templates" / "mapping_spec_template.xlsx"


def _app(settings: Settings) -> FastAPI:
    provider = OllamaProvider(settings, chat_model=FakeListChatModel(responses=["OK"]))
    return create_app(settings=settings, llm_provider=provider)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(work_dir=tmp_path / "var", max_upload_size_mb=1, agent_template_path=TEMPLATE)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(_app(settings)) as c:
        yield c


def _upload(client: TestClient, tmp_path: Path) -> dict[str, Any]:
    files = [("files", (p.name, p.read_bytes())) for p in write_upload(tmp_path)]
    response = client.post(JOBS, files=files)
    assert response.status_code == 201, response.text
    return dict(response.json())


def _wait(client: TestClient, url: str) -> dict[str, Any]:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        run: dict[str, Any] = client.get(url).json()
        if run["status"] not in ("queued", "running"):
            return run
        time.sleep(0.05)
    raise AssertionError("the run did not end")


def test_upload_map_review_download_delete(client: TestClient, tmp_path: Path) -> None:
    job = _upload(client, tmp_path)
    assert [i["number"] for i in job["integrations"]] == [1, 2]
    url = f"{JOBS}/{job['job_id']}/integrations/1"
    assert client.get(url).status_code == 404

    started = client.post(f"{url}/map", json={"use_llm": False})
    assert (started.status_code, started.json()["status"]) == (202, "queued")
    assert _wait(client, url)["status"] == "finished"
    assert [r["integration"] for r in client.get(f"{JOBS}/{job['job_id']}").json()["runs"]] == [1]

    found = client.get(f"{url}/rows", params={"outcome": "missing_dependency"}).json()
    assert found["total"] == 1 and found["rows"][0]["missing_services"] == ["Warehouse.api:getStock"]
    page = client.get(f"{url}/rows", params={"limit": 2, "offset": 1}).json()
    assert page["total"] > 2 and len(page["rows"]) == 2

    body = {"reviewer": "jane.doe", "decisions": [{"row": found["rows"][0]["row"], "action": "approve"}]}
    assert client.post(f"{url}/review", json=body).json()["reviewed"] == 1
    body["decisions"][0]["row"] = "r999"  # type: ignore[index]
    refused = client.post(f"{url}/review", json=body)
    assert refused.status_code == 422 and refused.json()["details"]["rows"] == {"r999": "unknown row"}

    download = client.get(f"{url}/workbook")
    assert "Mapping_integration_1.xlsx" in download.headers["content-disposition"]
    assert "Review" in openpyxl.load_workbook(io.BytesIO(download.content)).sheetnames

    assert client.delete(f"{JOBS}/{job['job_id']}").status_code == 204
    assert client.get(f"{JOBS}/{job['job_id']}").json()["error"] == "job_not_found"


def test_mapping_with_the_llm_is_refused_until_it_is_approved(client: TestClient, tmp_path: Path) -> None:
    job = _upload(client, tmp_path)
    response = client.post(f"{JOBS}/{job['job_id']}/integrations/1/map")
    assert response.status_code == 403 and response.json()["error"] == "llm_approval_needed"


def test_upload_errors(client: TestClient, settings: Settings) -> None:
    def post(name: str, data: bytes) -> Any:
        return client.post(JOBS, files=[("files", (name, data))])

    assert post("a.rar", b"x").json()["error"] == "invalid_upload"
    big = post("big.zip", b"x" * (3 * 1024 * 1024))
    assert big.status_code == 413 and big.json()["error"] == "upload_too_large"
    assert client.post(JOBS).status_code == 422
    assert client.get(f"{JOBS}/not-a-job").status_code == 422
    assert list((settings.work_dir / "jobs").glob("*")) == []


def test_request_ids_and_error_responses(settings: Settings) -> None:
    app = _app(settings)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/health", headers={"X-Request-ID": "abc-123"}).headers["X-Request-ID"] == "abc-123"
        generated = client.get("/health", headers={"X-Request-ID": "bad id with spaces"}).headers
        assert len(generated["X-Request-ID"]) == 16
        failure = client.get("/boom", headers={"X-Request-ID": "req-500"})
        assert failure.status_code == 500 and failure.headers["X-Request-ID"] == "req-500"
        assert failure.json() == {
            "error": "internal_error",
            "message": "Internal server error",
            "details": {"request_id": "req-500"},
        }


def test_readiness(client: TestClient, tmp_path: Path) -> None:
    assert client.get("/health/ready").json()["status"] == "ready"
    broken = make_settings(work_dir=tmp_path / "var2", agent_template_path=tmp_path / "missing.xlsx")
    with TestClient(_app(broken)) as other:
        response = other.get("/health/ready")
        assert response.status_code == 503 and not response.json()["checks"]["excel_template"]["ok"]


def test_the_docs_page_offers_a_file_picker(client: TestClient) -> None:
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    body = next(s for name, s in schemas.items() if name.startswith("Body_upload"))
    assert body["properties"]["files"]["items"] == {"type": "string", "format": "binary"}
