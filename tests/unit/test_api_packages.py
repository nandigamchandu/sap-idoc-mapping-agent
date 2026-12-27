from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.llm.provider_factory import OllamaProvider
from app.main import create_app
from tests.conftest import make_settings
from tests.package_builder import DEP_PKG, PKG, build_zip, dependency_package_files, standard_package_files


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    settings = make_settings(work_dir=tmp_path / "var", max_upload_size_mb=1)
    provider = OllamaProvider(settings, chat_model=FakeListChatModel(responses=["OK"]))
    with TestClient(create_app(settings=settings, llm_provider=provider)) as test_client:
        yield test_client


def _upload(client: TestClient, data: bytes, filename: str = "pkg.zip"):  # type: ignore[no-untyped-def]
    return client.post("/api/v1/packages/upload", files={"file": (filename, data, "application/zip")})


def test_upload_returns_processing_id_and_summary(client: TestClient) -> None:
    response = _upload(client, build_zip(standard_package_files()))
    assert response.status_code == 201, response.text
    body = response.json()
    assert len(body["job_id"]) == 32
    assert body["source_archive"] == "pkg.zip"
    assert body["packages"][0]["package_name"] == PKG
    assert body["artifact_count"] == len(standard_package_files())
    assert body["counts_by_kind"]["flow_service"] == 2
    assert body["counts_by_status"]["excluded"] == 2
    assert any("Test_TranslationObjects_v1" in w for w in body["warnings"])


def test_inventory_endpoint_with_filters(client: TestClient) -> None:
    job_id = _upload(client, build_zip(standard_package_files())).json()["job_id"]

    full = client.get(f"/api/v1/packages/{job_id}/inventory")
    assert full.status_code == 200
    assert len(full.json()["artifacts"]) == len(standard_package_files())

    flows = client.get(f"/api/v1/packages/{job_id}/inventory", params={"kind": "flow_service"}).json()
    assert {a["kind"] for a in flows["artifacts"]} == {"flow_service"}
    assert len(flows["artifacts"]) == 2
    assert flows["artifact_count"] == len(standard_package_files())  # summary stays unfiltered

    excluded = client.get(
        f"/api/v1/packages/{job_id}/inventory", params={"support_status": "excluded"}
    ).json()
    assert all(a["relative_path"].endswith(".bak") for a in excluded["artifacts"])


def test_inventory_unknown_job_is_404(client: TestClient) -> None:
    response = client.get(f"/api/v1/packages/{'0' * 32}/inventory")
    assert response.status_code == 404
    assert response.json()["error"] == "job_not_found"


def test_inventory_malformed_job_id_is_422(client: TestClient) -> None:
    assert client.get("/api/v1/packages/not-a-job/inventory").status_code == 422


def test_upload_rejects_wrong_extension(client: TestClient) -> None:
    response = _upload(client, b"data", filename="pkg.rar")
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_upload"


def test_upload_rejects_unsafe_archive(client: TestClient) -> None:
    response = _upload(client, build_zip({"a": "1", "a/b": "2"}))
    assert response.status_code == 400
    assert response.json()["error"] == "unsafe_archive"


def test_upload_rejects_oversized_file(client: TestClient) -> None:
    response = _upload(client, b"x" * (2 * 1024 * 1024))
    assert response.status_code == 413
    assert response.json()["error"] == "upload_too_large"


def test_upload_requires_file_field(client: TestClient) -> None:
    assert client.post("/api/v1/packages/upload").status_code == 400  # no ZIP in files/file


def test_upload_several_zips_as_one_job(client: TestClient) -> None:
    response = client.post(
        "/api/v1/packages/upload",
        files=[
            ("files", ("main.zip", build_zip(standard_package_files()), "application/zip")),
            ("files", ("dep.zip", build_zip(dependency_package_files()), "application/zip")),
        ],
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["source_archive"] == "main.zip"
    assert body["source_archives"] == ["main.zip", "dep.zip"]
    assert {p["package_name"] for p in body["packages"]} == {PKG, DEP_PKG}
