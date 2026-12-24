"""The LangGraph workflow end to end: real graph, real SQLite checkpointer, mocked LLM."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.config import Settings
from app.core.exceptions import ConflictError, ValidationFailedError
from app.graph.nodes import WorkflowDeps, build_nodes
from app.graph.workflow import build_workflow
from app.llm.provider_factory import OllamaProvider
from app.models.analysis import ExcelStatus, ReviewDecision, ReviewSubmission
from app.models.mapping import MappingAnalysisResult, MappingType, ReviewStatus
from app.models.workflow_state import JobStatus, WorkflowStage
from app.services.artifact_store import ArtifactStore
from app.services.mapping_service import MappingWorkflowService
from app.services.package_service import PackageService
from tests.conftest import make_settings
from tests.mapping_package import mapping_package_zip

LLM_ANSWER = json.dumps({"description": "Calls other.pkg:enrich.", "referenced_fields": ["other.pkg:enrich"]})


class Upload:
    def __init__(self, data: bytes) -> None:
        self.filename = "pkg.zip"
        self._data = data

    async def read(self, size: int = -1) -> bytes:
        data, self._data = self._data, b""
        return data


class Env:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.packages = PackageService(settings)
        self.artifacts = ArtifactStore(
            self.packages.storage, max_parse_bytes=settings.max_parse_file_size_bytes
        )
        self.excel_calls: list[str] = []

    def excel(
        self, job_id: str, analysis: MappingAnalysisResult, structure: object, reviews: list[object]
    ) -> ExcelStatus:
        self.excel_calls.append(job_id)
        return ExcelStatus(generated=False, message="stub")

    def service(self, answers: list[str] | None = None) -> MappingWorkflowService:
        provider = OllamaProvider(
            self.settings, chat_model=FakeListChatModel(responses=answers or [LLM_ANSWER])
        )
        return MappingWorkflowService(
            self.settings, self.packages.storage, self.artifacts, provider, excel=self.excel
        )

    async def upload(self, **kwargs: bool) -> str:
        return (await self.packages.ingest_upload(Upload(mapping_package_zip(**kwargs)))).job_id

    def status(self, job_id: str) -> JobStatus:
        return self.packages.storage.load_record(job_id).status


def _env(tmp_path: Path, **overrides: Any) -> Env:
    return Env(make_settings(work_dir=tmp_path / "work", **overrides))


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[tuple[Env, MappingWorkflowService]]:
    e = _env(tmp_path)
    service = e.service()
    await service.start()
    yield e, service
    await service.close()


async def test_pauses_for_review_then_finalizes(env: tuple[Env, MappingWorkflowService]) -> None:
    e, service = env
    job = await e.upload()
    await service.analyze(job)
    await service.wait(job)

    assert e.status(job) is JobStatus.AWAITING_REVIEW
    state = await service.workflow_state(job)
    stages = [ev.stage for ev in state["history"]]
    assert stages == [
        WorkflowStage.ZIP_EXTRACTION,
        WorkflowStage.PACKAGE_CLASSIFICATION,
        WorkflowStage.ARTIFACT_PARSING,
        WorkflowStage.STRUCTURE_ANALYSIS,
        WorkflowStage.MAPPING_EXTRACTION,
        WorkflowStage.MAPPING_INTERPRETATION,
        WorkflowStage.MAPPING_VALIDATION,
    ]
    assert state["extraction"].chained_mappings >= 3
    assert state["interpretation"].generated == 1 and state["interpretation"].annotated_mappings == 1
    assert state["validation"].review_required

    analysis = service.mappings(job)
    assert analysis is not None
    note2 = next(m for m in analysis.all_field_mappings if m.target_field == "NOTE2")
    assert note2.review_status is ReviewStatus.NEEDS_REVIEW
    assert note2.ai_description is not None  # AI text present, mapping still needs a human

    await service.submit_review(
        job,
        ReviewSubmission(
            reviewer="ana",
            finalize=True,
            decisions=[
                ReviewDecision(mapping_id=note2.mapping_id or "", action="approve", ai_description="accept")
            ],
        ),
    )
    await service.wait(job)
    assert e.status(job) is JobStatus.COMPLETED
    state = await service.workflow_state(job)
    assert state["review_rounds"][0].applied == 1
    assert state["history"][-1].stage is WorkflowStage.EXCEL_GENERATION
    assert e.excel_calls == [job]
    final = service.mappings(job)
    assert final is not None
    approved = final.find(note2.mapping_id or "")
    assert approved is not None and approved[1].review_status is ReviewStatus.APPROVED


async def test_non_final_review_loops_back_for_another_round(env: tuple[Env, MappingWorkflowService]) -> None:
    e, service = env
    job = await e.upload()
    await service.analyze(job)
    await service.wait(job)
    await service.submit_review(job, ReviewSubmission(reviewer="ana"))  # nothing decided, not final
    await service.wait(job)
    assert e.status(job) is JobStatus.AWAITING_REVIEW
    state = await service.workflow_state(job)
    assert len(state["review_rounds"]) == 1 and state["review_rounds"][0].pending_after == 1
    assert e.excel_calls == []


async def test_review_resumes_after_restart(tmp_path: Path) -> None:
    e = _env(tmp_path)
    first = e.service()
    await first.start()
    job = await e.upload()
    await first.analyze(job)
    await first.wait(job)
    await first.close()

    second = e.service()  # new process: only the SQLite checkpoint and job files remain
    await second.start()
    try:
        assert e.status(job) is JobStatus.AWAITING_REVIEW
        await second.submit_review(job, ReviewSubmission(reviewer="ana", finalize=True))
        await second.wait(job)
        assert e.status(job) is JobStatus.COMPLETED
    finally:
        await second.close()


async def test_no_review_needed_goes_straight_to_excel(tmp_path: Path) -> None:
    e = _env(tmp_path, require_human_review=False)
    service = e.service()
    await service.start()
    try:
        job = await e.upload()
        await service.analyze(job)
        await service.wait(job)
        assert e.status(job) is JobStatus.COMPLETED
        state = await service.workflow_state(job)
        assert WorkflowStage.HUMAN_REVIEW not in [ev.stage for ev in state["history"]]
        analysis = service.mappings(job)
        assert analysis is not None
        # flagged rows stay flagged; they will be marked "requires review" in the output
        assert any(
            m.review_status is ReviewStatus.NEEDS_REVIEW
            for m in analysis.all_field_mappings
            if m.mapping_type is not MappingType.UNMAPPED
        )
    finally:
        await service.close()


async def test_llm_disabled_and_llm_outage_do_not_fail_the_workflow(tmp_path: Path) -> None:
    e = _env(tmp_path, llm_interpretation_enabled=False, require_human_review=False)
    service = e.service()
    await service.start()
    try:
        job = await e.upload()
        await service.analyze(job)
        await service.wait(job)
        state = await service.workflow_state(job)
        assert state["interpretation"].enabled is False
        assert e.status(job) is JobStatus.COMPLETED
    finally:
        await service.close()

    e2 = _env(tmp_path / "2", require_human_review=False)
    broken = e2.service(answers=["not json", "still not json"])
    await broken.start()
    try:
        job = await e2.upload()
        await broken.analyze(job)
        await broken.wait(job)
        state = await broken.workflow_state(job)
        assert state["interpretation"].failed == 1
        assert e2.status(job) is JobStatus.COMPLETED
    finally:
        await broken.close()


async def test_missing_package_files_fail_the_run_cleanly(env: tuple[Env, MappingWorkflowService]) -> None:
    e, service = env
    job = await e.upload()
    await service.analyze(job)
    await service.wait(job)
    import shutil

    shutil.rmtree(e.packages.storage.extracted_dir(job))
    e.packages.storage.update_record(job, status=JobStatus.UPLOADED)
    with pytest.raises(Exception, match="no extracted package"):
        await service.analyze(job)


async def test_stage_failure_routes_to_end(tmp_path: Path) -> None:
    e = _env(tmp_path)
    job = await e.upload()
    e.packages.storage.inventory_path(job).unlink()
    deps = WorkflowDeps(settings=e.settings, storage=e.packages.storage, artifacts=e.artifacts)
    result = await build_workflow(deps).ainvoke({"job_id": job})
    assert result["failed"] is True
    assert result["errors"][0].stage is WorkflowStage.ZIP_EXTRACTION
    assert [ev.status for ev in result["history"]] == ["failed"]


async def test_conflicts_and_unknown_review_ids(env: tuple[Env, MappingWorkflowService]) -> None:
    e, service = env
    job = await e.upload()
    with pytest.raises(ConflictError, match="not awaiting review"):
        await service.submit_review(job, ReviewSubmission(reviewer="ana"))
    await service.analyze(job)
    with pytest.raises(ConflictError, match="already being processed"):
        await service.analyze(job)
    await service.wait(job)
    with pytest.raises(ValidationFailedError, match="Unknown mapping"):
        await service.submit_review(
            job,
            ReviewSubmission(
                reviewer="ana", decisions=[ReviewDecision(mapping_id="does-not-exist", action="approve")]
            ),
        )
    assert e.status(job) is JobStatus.AWAITING_REVIEW


async def test_reanalysis_starts_a_fresh_run(env: tuple[Env, MappingWorkflowService]) -> None:
    e, service = env
    job = await e.upload()
    await service.analyze(job)
    await service.wait(job)
    record = await service.analyze(job)
    assert record.analysis_run == 2
    await service.wait(job)
    state = await service.workflow_state(job)
    assert len(state["history"]) == 7  # history belongs to the new run only


def test_every_stage_has_a_node() -> None:
    deps = WorkflowDeps(settings=make_settings(), storage=None, artifacts=None)  # type: ignore[arg-type]
    assert set(build_nodes(deps)) == set(WorkflowStage)
