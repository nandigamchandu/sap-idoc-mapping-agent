"""Real sample packages end to end through the HTTP API (skipped when samples are absent).

Uses the real reference workbook as the template; the LLM is mocked so the run is
deterministic and fast.
"""

from __future__ import annotations

import io
import re
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from openpyxl import load_workbook

from app.llm.provider_factory import OllamaProvider
from app.main import create_app
from tests.conftest import make_settings

pytestmark = [pytest.mark.integration, pytest.mark.e2e]

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "samples" / "sample_packages"
TEMPLATE = ROOT / "samples" / "reference_mapping.xlsx"
MAIN = SAMPLES / "MU007_USREGION_ItemMaster_v1.zip"
MLC = SAMPLES / "MU007_USREGION_ItemMaster_MT2OTC_MLC_v1.zip"
ANSWER = '{"description": "Computes a value.", "referenced_fields": []}'


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    if not (TEMPLATE.is_file() and MAIN.is_file() and MLC.is_file()):
        pytest.skip("sample packages / reference workbook not present")
    settings = make_settings(
        work_dir=tmp_path / "var", excel_template_path=TEMPLATE, llm_max_interpretations=3
    )
    provider = OllamaProvider(settings, chat_model=FakeListChatModel(responses=[ANSWER]))
    with TestClient(create_app(settings=settings, llm_provider=provider)) as c:
        yield c


def _upload(client: TestClient, name: str, data: bytes) -> str:
    r = client.post("/api/v1/packages/upload", files={"file": (name, data, "application/zip")})
    assert r.status_code == 201, r.text
    return str(r.json()["job_id"])


def _wait(client: TestClient, job_id: str, *statuses: str) -> dict[str, Any]:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        body: dict[str, Any] = client.get(f"/api/v1/mappings/{job_id}", params={"limit": 1}).json()
        if body["job"]["status"] in statuses:
            return body
        time.sleep(0.2)
    raise AssertionError(f"job did not reach {statuses}")


def _run(client: TestClient, name: str, data: bytes) -> tuple[str, dict[str, Any]]:
    job_id = _upload(client, name, data)
    client.post(f"/api/v1/mappings/analyze/{job_id}")
    body = _wait(client, job_id, "awaiting_review", "completed", "failed")
    assert body["job"]["status"] != "failed", body["job"]["errors"]
    if body["job"]["status"] == "awaiting_review":
        client.post(f"/api/v1/mappings/{job_id}/review", json={"reviewer": "e2e", "finalize": True})
        body = _wait(client, job_id, "completed", "failed")
    assert body["job"]["status"] == "completed", body["job"]["errors"]
    return job_id, body


def test_main_package_end_to_end(client: TestClient) -> None:
    job_id, body = _run(client, MAIN.name, MAIN.read_bytes())
    assert body["extraction"]["chained_mappings"] > 200
    assert body["validation"]["mapped_needing_review"] > 0  # flagged rows went through review
    assert body["excel"]["generated"] and "Layout differs" not in body["excel"]["message"]
    export = client.get(f"/api/v1/mappings/{job_id}/export")
    assert export.status_code == 200
    wb = load_workbook(io.BytesIO(export.content))
    ws = wb["HCS_ItemMaster_to_MARC"]
    fields = {
        ws[f"P{r}"].value: (ws[f"C{r}"].value, ws[f"D{r}"].value)
        for r in range(4, ws.max_row + 1)
        if ws[f"P{r}"].value
    }
    assert fields["HAZ_MAT_CLASS"] == ("Z1MARAM", "ZHAZMAT_CODE")


def test_mlc_package_completes_without_review(client: TestClient) -> None:
    """The smaller package has nothing to review: it runs straight through to the workbook."""
    job_id, body = _run(client, MLC.name, MLC.read_bytes())
    assert "human_review" not in [h["stage"] for h in body["history"]]
    assert body["validation"]["review_required"] is False
    assert client.get(f"/api/v1/mappings/{job_id}/export").status_code == 200


def test_one_upload_with_both_packages(client: TestClient) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as combined:
        for package in (MAIN, MLC):
            with zipfile.ZipFile(package) as source:
                for info in source.infolist():
                    if not info.is_dir():
                        combined.writestr(f"{package.stem}/{info.filename}", source.read(info))
    job_id = _upload(client, "combined.zip", buffer.getvalue())
    inventory = client.get(f"/api/v1/packages/{job_id}/inventory", params={"kind": "package_manifest"}).json()
    assert sorted(p["package_name"] for p in inventory["packages"]) == sorted([MAIN.stem, MLC.stem])
    client.post(f"/api/v1/mappings/analyze/{job_id}")
    body = _wait(client, job_id, "awaiting_review", "completed", "failed")
    assert body["job"]["status"] != "failed", body["job"]["errors"]
    services = {re.split(r"[.:]", s["namespace"], maxsplit=1)[0] for s in body["services"]}
    assert services == {MAIN.stem, MLC.stem}
