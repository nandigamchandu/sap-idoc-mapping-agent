from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.llm.provider_factory import OllamaProvider
from app.main import create_app
from tests.conftest import make_settings
from tests.mapping_package import mapping_package_zip

ANSWER = '{"description": "Calls other.pkg:enrich.", "referenced_fields": ["other.pkg:enrich"]}'


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    settings = make_settings(work_dir=tmp_path / "var")
    provider = OllamaProvider(settings, chat_model=FakeListChatModel(responses=[ANSWER]))
    with TestClient(create_app(settings=settings, llm_provider=provider)) as test_client:
        yield test_client


def _upload(client: TestClient) -> str:
    response = client.post(
        "/api/v1/packages/upload", files={"file": ("pkg.zip", mapping_package_zip(), "application/zip")}
    )
    assert response.status_code == 201, response.text
    return str(response.json()["job_id"])


def _wait(client: TestClient, job_id: str, *statuses: str) -> dict[str, Any]:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        body: dict[str, Any] = client.get(f"/api/v1/mappings/{job_id}").json()
        if body["job"]["status"] in statuses:
            return body
        time.sleep(0.05)
    raise AssertionError(f"job did not reach {statuses}")


def test_full_round_trip(client: TestClient) -> None:
    job_id = _upload(client)
    before = client.get(f"/api/v1/mappings/{job_id}").json()
    assert before["job"]["status"] == "uploaded" and before["mappings"] == []

    started = client.post(f"/api/v1/mappings/analyze/{job_id}")
    assert started.status_code == 202
    assert started.json()["analysis_run"] == 1

    body = _wait(client, job_id, "awaiting_review")
    assert body["validation"]["review_required"] is True
    assert body["extraction"]["field_mappings"] > 0
    assert {s["role"] for s in body["services"]} >= {"idoc_inbound", "document_map"}
    assert [t["name"] for t in body["translation_objects"]] == ["SAP_ProductCategory_MARC"]
    assert all(r["mapping"]["mapping_type"] != "unmapped" for r in body["mappings"])

    queue = client.get(f"/api/v1/mappings/{job_id}", params={"review_status": "needs_review"}).json()
    flagged = [r["mapping"] for r in queue["mappings"]]
    assert [m["target_field"] for m in flagged] == ["NOTE2"]
    assert flagged[0]["notes"] and flagged[0]["evidence"]

    review = client.post(
        f"/api/v1/mappings/{job_id}/review",
        json={
            "reviewer": "ana",
            "finalize": True,
            "decisions": [{"mapping_id": flagged[0]["mapping_id"], "action": "approve", "comment": "ok"}],
        },
    )
    assert review.status_code == 202

    final = _wait(client, job_id, "completed")
    assert final["review_rounds"][0]["applied"] == 1
    assert final["excel"]["generated"] is True
    approved = client.get(f"/api/v1/mappings/{job_id}", params={"review_status": "approved"}).json()
    assert approved["mappings"][0]["mapping"]["reviewed_by"] == "ana"


def test_filters_paging_and_chains(client: TestClient) -> None:
    job_id = _upload(client)
    client.post(f"/api/v1/mappings/analyze/{job_id}")
    _wait(client, job_id, "awaiting_review")

    unmapped = client.get(f"/api/v1/mappings/{job_id}", params={"mapping_type": "unmapped"}).json()
    assert [r["mapping"]["target_field"] for r in unmapped["mappings"]] == ["NOTE1"]
    everything = client.get(f"/api/v1/mappings/{job_id}", params={"include_unmapped": True}).json()
    page = client.get(
        f"/api/v1/mappings/{job_id}", params={"include_unmapped": True, "limit": 2, "offset": 1}
    ).json()
    assert page["total"] == everything["total"] and len(page["mappings"]) == 2
    assert page["mappings"][0] == everything["mappings"][1]
    only = client.get(f"/api/v1/mappings/{job_id}", params={"service": "idocToCanon"}).json()
    assert {r["service"].rsplit(":", 1)[1] for r in only["mappings"]} == {"idocToCanon"}
    chains = client.get(f"/api/v1/mappings/{job_id}", params={"include_chains": True}).json()["chains"]
    assert any(
        c["source_field"].endswith("E1MARAM/WRKST") and c["target_field"] == "PROD_CAT" for c in chains
    )


def test_error_responses(client: TestClient) -> None:
    unknown = "0" * 32
    assert client.post(f"/api/v1/mappings/analyze/{unknown}").status_code == 404
    assert client.get(f"/api/v1/mappings/{unknown}").status_code == 404
    assert client.post("/api/v1/mappings/analyze/not-a-job").status_code == 422

    job_id = _upload(client)
    not_waiting = client.post(f"/api/v1/mappings/{job_id}/review", json={"reviewer": "ana"})
    assert not_waiting.status_code == 409 and not_waiting.json()["error"] == "conflict"

    client.post(f"/api/v1/mappings/analyze/{job_id}")
    _wait(client, job_id, "awaiting_review")
    bad_id = client.post(
        f"/api/v1/mappings/{job_id}/review",
        json={"reviewer": "ana", "decisions": [{"mapping_id": "nope", "action": "approve"}]},
    )
    assert bad_id.status_code == 422 and bad_id.json()["details"]["mapping_ids"] == ["nope"]
    bad_shape = client.post(
        f"/api/v1/mappings/{job_id}/review",
        json={"reviewer": "ana", "decisions": [{"mapping_id": "x", "action": "correct"}]},
    )
    assert bad_shape.status_code == 422


def test_export_workbook(client: TestClient) -> None:
    import io

    from openpyxl import load_workbook

    job_id = _upload(client)
    assert client.get(f"/api/v1/mappings/{job_id}/export").status_code == 409  # nothing analysed yet
    client.post(f"/api/v1/mappings/analyze/{job_id}")
    _wait(client, job_id, "awaiting_review")
    early = client.get(f"/api/v1/mappings/{job_id}/export")
    assert early.status_code == 409 and "awaiting_review" in early.json()["message"]

    client.post(f"/api/v1/mappings/{job_id}/review", json={"reviewer": "ana", "finalize": True})
    final = _wait(client, job_id, "completed")
    assert (
        final["excel"]["generated"] is True and final["excel"]["output_file"] == "mapping_specification.xlsx"
    )

    response = client.get(f"/api/v1/mappings/{job_id}/export")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "pkg_mapping_specification.xlsx" in response.headers["content-disposition"]
    wb = load_workbook(io.BytesIO(response.content))
    assert {"Revisions", "Translation objects", "MARC Header", "MARC Trailer"} <= set(wb.sheetnames)
    assert any("Human review" in str(wb["Revisions"][f"D{r}"].value) for r in range(3, 6))

    # A completed job whose workbook is missing is regenerated on demand.
    workdir = client.app.state.settings.work_dir  # type: ignore[attr-defined]
    (workdir / "jobs" / job_id / "mapping_specification.xlsx").unlink()
    again = client.get(f"/api/v1/mappings/{job_id}/export")
    assert again.status_code == 200 and again.content[:2] == b"PK"
