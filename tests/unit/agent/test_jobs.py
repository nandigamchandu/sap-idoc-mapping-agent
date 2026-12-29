"""Uploads, runs and reviews behind the web API."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, BaseMessage

from app.agent.jobs import Job, JobService, RowView, Run, RunStatus, safe_file_name
from app.agent.model import ApprovalNeededError, DecisionModel, RulesModel
from app.agent.review import Review
from app.config import Settings
from app.core.exceptions import (
    AppError,
    ConflictError,
    InvalidUploadError,
    JobNotFoundError,
    NotFoundError,
    UnsafeArchiveError,
    UploadTooLargeError,
    ValidationFailedError,
)
from app.main import create_app
from tests.agent_package import write_upload
from tests.conftest import make_settings
from tests.package_builder import build_zip

TEMPLATE = Path(__file__).parents[3] / "templates" / "mapping_spec_template.xlsx"


class FakeUpload:
    def __init__(self, data: bytes, filename: str | None = "pkg.zip") -> None:
        self.filename = filename
        self._data = data

    async def read(self, size: int = -1) -> bytes:
        end = len(self._data) if size < 0 else size
        chunk, self._data = self._data[:end], self._data[end:]
        return chunk


def test_the_job_api_needs_the_token_when_one_is_set(tmp_path: Path) -> None:
    settings = make_settings(work_dir=tmp_path / "var", api_token="right")
    with TestClient(create_app(settings)) as client:
        url = f"/api/v1/jobs/{'0' * 32}"
        assert client.get(url).status_code == 401
        assert client.get(url, headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get(url, headers={"X-API-Key": "right"}).status_code == 404
        assert client.get("/health").status_code != 401


@pytest.fixture
def service_settings(tmp_path: Path) -> Settings:
    return make_settings(work_dir=tmp_path / "var", max_upload_size_mb=1, agent_template_path=TEMPLATE)


@pytest.fixture
def service(service_settings: Settings) -> JobService:
    return JobService(service_settings)


async def _job(service: JobService, tmp_path: Path) -> Job:
    return await service.upload([FakeUpload(p.read_bytes(), p.name) for p in write_upload(tmp_path)])


async def _mapped(service: JobService, tmp_path: Path) -> tuple[str, Run]:
    job = await _job(service, tmp_path)
    await service.map(job.job_id, 1, use_llm=False)
    await service.wait(job.job_id, 1)
    return job.job_id, service.run(job.job_id, 1)


def _row(service: JobService, job_id: str, name: str) -> RowView:
    return next(r for r in service.rows(job_id, 1) if r.target.endswith(f"/{name}") or r.target == name)


def _review(*decisions: dict[str, object]) -> Review:
    return Review.model_validate({"reviewer": "jane.doe", "decisions": list(decisions)})


def _folders(service: JobService) -> list[str]:
    return sorted(p.name for p in service.jobs_dir.iterdir()) if service.jobs_dir.exists() else []


# --- upload ---------------------------------------------------------------------------------------


async def test_upload_lists_the_integrations(service: JobService, tmp_path: Path) -> None:
    job = await _job(service, tmp_path)
    assert job.files == ["upload.zip", "item.xsd"]
    assert [i.subscriber for i in job.integrations] == ["Shop.tgt:processItem", "Shop.tgt:processPrice"]
    assert service.job(job.job_id) == job and service.runs(job.job_id) == []


@pytest.mark.parametrize(
    ("data", "name", "error"),
    [
        (b"PK", "pkg.rar", InvalidUploadError),
        (b"PK", None, InvalidUploadError),
        (b"", "pkg.zip", InvalidUploadError),
        (b"not a zip", "pkg.zip", InvalidUploadError),
        (b"x" * (2 * 1024 * 1024), "pkg.zip", UploadTooLargeError),
        (build_zip({"a.txt": "1", "A.TXT": "2"}), "pkg.zip", UnsafeArchiveError),
        (build_zip({"a.txt": "1"}), "pkg.zip", AppError),  # no flow services in it
    ],
)
async def test_a_refused_upload_leaves_nothing_behind(
    service: JobService, data: bytes, name: str | None, error: type[AppError]
) -> None:
    with pytest.raises(error):
        await service.upload([FakeUpload(data, name)])
    assert _folders(service) == []


async def test_the_size_limit_counts_all_files_together(service: JobService) -> None:
    part = b"x" * (700 * 1024)
    with pytest.raises(UploadTooLargeError):
        await service.upload([FakeUpload(part, "a.xsd"), FakeUpload(part, "b.xsd")])


async def test_two_files_with_one_name_are_refused(service: JobService) -> None:
    with pytest.raises(InvalidUploadError, match="Two files"):
        await service.upload([FakeUpload(b"x", "a.xsd"), FakeUpload(b"x", "A.xsd")])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("pkg.zip", "pkg.zip"),
        ("C:\\Users\\me\\pkg.zip", "pkg.zip"),
        ("../../etc/pkg.zip", "pkg.zip"),
        ("bad\x00\nna:me.zip", "badna_me.zip"),
        ("..", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_safe_file_name(raw: str | None, expected: str) -> None:
    assert safe_file_name(raw) == expected


def test_unknown_or_malformed_ids(service: JobService) -> None:
    for bad in ("f" * 32, "../../etc", "ABC", "f" * 31):
        with pytest.raises(JobNotFoundError):
            service.job(bad)


# --- runs -----------------------------------------------------------------------------------------


async def test_a_run_maps_the_picked_integration(service: JobService, tmp_path: Path) -> None:
    job_id, run = await _mapped(service, tmp_path)
    assert run.status is RunStatus.FINISHED and run.finished_at is not None
    assert run.rows == sum(run.outcomes.values()) == len(service.rows(job_id, 1))
    assert run.to_review == run.outcomes["missing_dependency"] + run.outcomes.get("needs_review", 0) > 0
    assert _row(service, job_id, "SKU").rule == "Direct copy"
    assert "Mapping" in service.workbook(job_id, 1).name
    with pytest.raises(NotFoundError, match="not been mapped"):
        service.run(job_id, 2)
    with pytest.raises(NotFoundError, match="no integration 9"):
        service.run(job_id, 9)


async def test_the_llm_needs_approval(service: JobService, tmp_path: Path) -> None:
    job = await _job(service, tmp_path)
    with pytest.raises(ApprovalNeededError):
        await service.map(job.job_id, 1)
    assert service.runs(job.job_id) == []


class _Slow(RulesModel):
    async def next(self, system: str, messages: list[BaseMessage]) -> AIMessage:
        await asyncio.sleep(0.05)
        return await super().next(system, messages)


async def test_a_working_run_blocks_what_would_disturb_it(service_settings: Settings, tmp_path: Path) -> None:
    service = JobService(service_settings, model_factory=lambda *_: _Slow())
    job = await _job(service, tmp_path)
    await service.map(job.job_id, 1, use_llm=False)
    late = datetime.now(UTC) + timedelta(days=30)
    assert service.purge_expired(late) == []
    for blocked in (
        service.map(job.job_id, 1, use_llm=False),
        service.delete(job.job_id),
        service.review(job.job_id, 1, _review({"row": "r1", "action": "approve"})),
    ):
        with pytest.raises(ConflictError):
            await blocked
    with pytest.raises(ConflictError):
        service.workbook(job.job_id, 1)
    await service.wait(job.job_id, 1)
    await asyncio.sleep(0)
    await service.delete(job.job_id)
    assert _folders(service) == []


async def test_a_crash_ends_the_run_with_a_status(service_settings: Settings, tmp_path: Path) -> None:
    def broken(*_: object) -> DecisionModel:
        raise RuntimeError("secret detail")

    service = JobService(service_settings, model_factory=broken)
    _, run = await _mapped(service, tmp_path)
    assert run.status is RunStatus.FAILED and run.message == "Unexpected error: RuntimeError"


async def test_a_stop_of_the_server_is_visible(service_settings: Settings, tmp_path: Path) -> None:
    service = JobService(service_settings, model_factory=lambda *_: _Slow())
    job = await _job(service, tmp_path)
    await service.map(job.job_id, 1, use_llm=False)
    # A second service sees what a restart after a power cut would see: a run nobody works on.
    assert JobService(service_settings).run(job.job_id, 1).status is RunStatus.INTERRUPTED
    await service.close()
    assert service.run(job.job_id, 1).status is RunStatus.INTERRUPTED


# --- review ---------------------------------------------------------------------------------------


async def test_review_changes_the_workbook_and_survives_a_restart(
    service_settings: Settings, tmp_path: Path
) -> None:
    job_id, before = await _mapped(JobService(service_settings), tmp_path)
    service = JobService(service_settings)  # nothing in memory, as after a restart
    stock, color, sku = (_row(service, job_id, n) for n in ("STOCK", "COLOR", "SKU"))
    run = await service.review(
        job_id,
        1,
        _review(
            {"row": stock.row, "action": "approve", "comment": "service checked"},
            {"row": color.row, "action": "correct", "logic": "Constant 'RED'", "sources": ["E1MARAM/FARBE"]},
            {"row": sku.row, "action": "reject", "comment": "must be padded"},
        ),
    )
    assert run.reviewed == 3 and run.to_review == before.to_review  # one closed, one opened
    wb = openpyxl.load_workbook(service.workbook(job_id, 1))
    ws = wb.worksheets[1]
    cells = {ws.cell(r, 10).value: [ws.cell(r, c).value for c in (2, 8)] for r in range(6, ws.max_row + 1)}
    assert cells["COLOR"] == ["FARBE", "Constant 'RED'"]
    assert "Not in the upload" not in str(cells["STOCK"][1])
    assert cells["SKU"][1] == "Direct copy\nTo review: must be padded"
    decided = {r[1].value: r[4].value for r in wb["Review"].iter_rows(min_row=2)}
    assert decided[stock.target] == "person: jane.doe"
    assert (service.jobs_dir / job_id / "runs" / "1" / "reviews.json").is_file()


async def test_a_new_run_keeps_what_people_decided(service: JobService, tmp_path: Path) -> None:
    job_id, _ = await _mapped(service, tmp_path)
    row = _row(service, job_id, "COLOR").row
    await service.review(job_id, 1, _review({"row": row, "action": "correct", "logic": "Constant 'RED'"}))
    await service.map(job_id, 1, use_llm=False)
    await service.wait(job_id, 1)
    after = _row(service, job_id, "COLOR")
    assert (after.rule, after.decided_by) == ("Constant 'RED'", "person: jane.doe")
    assert service.run(job_id, 1).reviewed == 1


async def test_a_wrong_review_saves_nothing(service: JobService, tmp_path: Path) -> None:
    job_id, before = await _mapped(service, tmp_path)
    good = _row(service, job_id, "SKU").row
    color = _row(service, job_id, "COLOR").row
    with pytest.raises(ValidationFailedError) as caught:
        await service.review(
            job_id,
            1,
            _review(
                {"row": good, "action": "approve"},
                {"row": color, "action": "correct"},
                {"row": "r999", "action": "approve"},
            ),
        )
    assert set(caught.value.details["rows"]) == {color, "r999"}
    assert service.run(job_id, 1) == before


@pytest.mark.parametrize(
    ("decision", "problem"),
    [
        ({"action": "reject"}, "comment"),
        ({"action": "approve", "logic": "x"}, "belong to the action"),
    ],
)
async def test_incomplete_decisions(
    service: JobService, tmp_path: Path, decision: dict[str, object], problem: str
) -> None:
    job_id, _ = await _mapped(service, tmp_path)
    row = _row(service, job_id, "SKU").row
    with pytest.raises(ValidationFailedError) as caught:
        await service.review(job_id, 1, _review({"row": row, **decision}))
    assert problem in caught.value.details["rows"][row]


# --- cleanup --------------------------------------------------------------------------------------


async def test_only_expired_jobs_are_removed(service: JobService, tmp_path: Path) -> None:
    keep = await _job(service, tmp_path)
    old = await _job(service, tmp_path)
    old.created_at = datetime.now(UTC) - timedelta(hours=25)
    (service.jobs_dir / old.job_id / "job.json").write_text(old.model_dump_json(), encoding="utf-8")
    orphan = service.jobs_dir / ("e" * 32)  # no readable record: its age counts
    orphan.mkdir()
    long_ago = (datetime.now(UTC) - timedelta(days=30)).timestamp()
    os.utime(orphan, (long_ago, long_ago))
    (service.jobs_dir / "not-a-job").mkdir()
    assert sorted(service.purge_expired()) == sorted([old.job_id, orphan.name])
    assert _folders(service) == sorted([keep.job_id, "not-a-job"])
