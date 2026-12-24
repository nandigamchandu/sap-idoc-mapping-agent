"""Runs the analysis workflow for jobs and exposes its state and results.

* ``analyze`` starts a new run (graph thread ``<job_id>:<run>``) in the background.
* The graph pauses at human review (``interrupt``). The job becomes ``awaiting_review``
  and its paused state is persisted in SQLite, so it survives restarts.
* ``submit_review`` validates the decisions, then resumes the paused graph.
* One active run per job. Concurrent requests get a 409 conflict.
"""

from __future__ import annotations

import asyncio
from typing import Any

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from app.config import Settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationFailedError
from app.core.logging import get_logger
from app.graph.nodes import ExcelGenerator, WorkflowDeps, no_excel_generator
from app.graph.state import WorkflowState, make_serializer
from app.graph.workflow import build_workflow
from app.llm.provider_factory import LLMProvider
from app.models.analysis import ReviewSubmission
from app.models.mapping import MappingAnalysisResult
from app.models.workflow_state import JobRecord, JobStatus, StageError, WorkflowStage
from app.parsers.mapping_rules import MappingRules, default_mapping_rules
from app.services.artifact_store import ArtifactStore
from app.services.package_service import JobStorage

logger = get_logger(__name__)

_BUSY = (JobStatus.ANALYZING, JobStatus.GENERATING_EXCEL)


class MappingWorkflowService:
    def __init__(
        self,
        settings: Settings,
        storage: JobStorage,
        artifacts: ArtifactStore,
        llm: LLMProvider | None,
        *,
        rules: MappingRules | None = None,
        excel: ExcelGenerator = no_excel_generator,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.artifacts = artifacts
        self.deps = WorkflowDeps(
            settings=settings,
            storage=storage,
            artifacts=artifacts,
            llm=llm,
            rules=rules or default_mapping_rules(),
            excel=excel,
        )
        self._conn: aiosqlite.Connection | None = None
        self._saver: AsyncSqliteSaver | None = None
        self._graph: Any = None
        self._tasks: dict[str, asyncio.Task[None]] = {}

    # --- lifecycle ----------------------------------------------------------------------------

    async def start(self) -> None:
        self.settings.work_dir.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.settings.checkpoint_db))
        saver = AsyncSqliteSaver(self._conn, serde=make_serializer())
        await saver.setup()
        self._saver = saver
        self._graph = build_workflow(self.deps, saver)
        await self._recover_interrupted_runs()

    @property
    def ready(self) -> bool:
        return self._graph is not None and self._conn is not None

    async def close(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        if self._conn is not None:
            await self._conn.close()

    async def _recover_interrupted_runs(self) -> None:
        """Runs that were executing when the process stopped cannot continue: mark them failed."""
        jobs_dir = self.storage.jobs_dir
        if not jobs_dir.is_dir():
            return
        for job_dir in jobs_dir.iterdir():
            try:
                record = self.storage.load_record(job_dir.name)
            except Exception:  # noqa: BLE001 - foreign or partial directories are skipped
                continue
            if record.status in _BUSY:
                self.storage.update_record(
                    record.job_id,
                    status=JobStatus.FAILED,
                    errors=[
                        *record.errors,
                        StageError(
                            stage=record.current_stage or WorkflowStage.ZIP_EXTRACTION,
                            code="interrupted",
                            message="Service restarted during analysis",
                        ),
                    ],
                )

    # --- commands -----------------------------------------------------------------------------

    def _config(self, record: JobRecord) -> dict[str, Any]:
        return {"configurable": {"thread_id": f"{record.job_id}:{record.analysis_run}"}}

    def _ensure_idle(self, job_id: str) -> JobRecord:
        record = self.storage.load_record(job_id)
        task = self._tasks.get(job_id)
        if (task is not None and not task.done()) or record.status in _BUSY:
            raise ConflictError(f"Job '{job_id}' is already being processed")
        return record

    async def analyze(self, job_id: str) -> JobRecord:
        record = self._ensure_idle(job_id)
        if not self.storage.extracted_exists(job_id):
            raise NotFoundError(f"Job '{job_id}' has no extracted package")
        record = self.storage.update_record(
            job_id,
            status=JobStatus.ANALYZING,
            analysis_run=record.analysis_run + 1,
            current_stage=None,
            errors=[],
        )
        self.artifacts.forget(job_id)
        self._spawn(record, {"job_id": job_id})
        return record

    async def submit_review(self, job_id: str, submission: ReviewSubmission) -> JobRecord:
        record = self._ensure_idle(job_id)
        if record.status is not JobStatus.AWAITING_REVIEW:
            raise ConflictError(f"Job '{job_id}' is not awaiting review (status: {record.status.value})")
        analysis = self.artifacts.load_mappings(job_id)
        unknown = [d.mapping_id for d in submission.decisions if analysis.find(d.mapping_id) is None]
        if unknown:
            raise ValidationFailedError("Unknown mapping id(s)", details={"mapping_ids": unknown[:50]})
        record = self.storage.update_record(job_id, status=JobStatus.ANALYZING)
        self._spawn(record, Command(resume=submission.model_dump(mode="json")))
        return record

    def _spawn(self, record: JobRecord, payload: Any) -> None:
        self._tasks[record.job_id] = asyncio.create_task(self._run(record, payload))

    async def _run(self, record: JobRecord, payload: Any) -> None:
        config = self._config(record)
        job_id = record.job_id
        try:
            result: WorkflowState = await self._graph.ainvoke(payload, config)
            snapshot = await self._graph.aget_state(config)
            if snapshot.next:
                self.storage.update_record(
                    job_id, status=JobStatus.AWAITING_REVIEW, current_stage=WorkflowStage.HUMAN_REVIEW
                )
            elif result.get("failed"):
                self.storage.update_record(job_id, status=JobStatus.FAILED, errors=result.get("errors", []))
            else:
                self.storage.update_record(job_id, status=JobStatus.COMPLETED, current_stage=None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - recorded on the job
            logger.error("workflow_run_failed", job_id=job_id, error_type=type(exc).__name__)
            self.storage.update_record(
                job_id,
                status=JobStatus.FAILED,
                errors=[
                    StageError(
                        stage=WorkflowStage.ZIP_EXTRACTION,
                        code="workflow_error",
                        message=f"{type(exc).__name__}: {exc}",
                    )
                ],
            )

    async def wait(self, job_id: str) -> None:
        """Wait for the current run of a job (used by tests and the CLI)."""
        task = self._tasks.get(job_id)
        if task is not None:
            await task

    # --- data removal -------------------------------------------------------------------------

    async def forget_jobs(self, job_ids: list[str]) -> int:
        """Delete workflow checkpoints of jobs (all analysis runs). Returns threads removed."""
        if not job_ids or self._conn is None or self._saver is None:
            return 0
        removed = 0
        for job_id in job_ids:
            self.artifacts.forget(job_id)
            async with self._conn.execute(
                "SELECT DISTINCT thread_id FROM checkpoints WHERE thread_id LIKE ?", (f"{job_id}:%",)
            ) as cursor:
                threads = [row[0] for row in await cursor.fetchall()]
            for thread_id in threads:
                await self._saver.adelete_thread(thread_id)
                removed += 1
        return removed

    async def delete_job(self, job_id: str) -> None:
        """User-initiated removal of everything stored for a job (files and checkpoints)."""
        self._ensure_idle(job_id)
        self.storage.delete(job_id)
        await self.forget_jobs([job_id])
        self._tasks.pop(job_id, None)
        logger.info("job_deleted", job_id=job_id)

    # --- queries ------------------------------------------------------------------------------

    async def workflow_state(self, job_id: str) -> WorkflowState:
        record = self.storage.load_record(job_id)
        if record.analysis_run == 0 or self._graph is None:
            return {}
        snapshot = await self._graph.aget_state(self._config(record))
        return dict(snapshot.values or {})  # type: ignore[return-value]

    def mappings(self, job_id: str) -> MappingAnalysisResult | None:
        return self.artifacts.load_mappings(job_id) if self.artifacts.has_mappings(job_id) else None
