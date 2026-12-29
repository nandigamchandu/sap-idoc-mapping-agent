"""Uploads and runs behind the web API.

Everything of a job lives under ``<WORK_DIR>/jobs/<job_id>/``::

    job.json      the upload: file names, warnings, integrations found
    input/        the uploaded ZIPs and XSDs (needed again after a restart)
    runs/<n>/     integration n: status.json, decisions.json, reviews.json, run.json,
                  transcript.json, Mapping.xlsx

A run works in its own thread, so the API keeps answering. Jobs are deleted on request and after
``JOB_RETENTION_HOURS``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import shutil
import tempfile
import threading
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, Field

from app.agent.decisions import OPEN_OUTCOMES, PERSON, Outcome, SavedDecision
from app.agent.integrations import Integration, find_integrations
from app.agent.model import DecisionModel, create_model, require_approval
from app.agent.project import InputError, Project, load_project
from app.agent.review import Review, ReviewEntry, apply_review
from app.agent.rows import Row
from app.agent.runner import AgentRunner, open_state, restore_decisions, resume_decisions
from app.agent.tools import RunState
from app.agent.workbook import logic_cell
from app.config import Settings
from app.core.exceptions import (
    AppError,
    ConflictError,
    InvalidUploadError,
    JobNotFoundError,
    NotFoundError,
    UploadTooLargeError,
)
from app.core.files import is_file, long_path, read_text, write_text
from app.core.logging import get_logger

logger = get_logger(__name__)

JOB_ID_PATTERN = r"^[0-9a-f]{32}$"
_JOB_ID = re.compile(JOB_ID_PATTERN)
_CHUNK = 1024 * 1024
_MAX_FILES = 50
_MAX_PARALLEL_RUNS = 2
_MAX_CACHED_PROJECTS = 2
ModelFactory = Callable[[Settings, bool], DecisionModel]


class Upload(Protocol):
    """The part of FastAPI's UploadFile used here."""

    filename: str | None

    async def read(self, size: int = -1) -> bytes: ...


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    FINISHED = "finished"
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


_ACTIVE = (RunStatus.QUEUED, RunStatus.RUNNING)


class Job(BaseModel):
    job_id: str
    files: list[str]
    created_at: datetime
    warnings: list[str] = Field(default_factory=list)
    integrations: list[Integration] = Field(default_factory=list)


class Run(BaseModel):
    integration: int = Field(description="Number of the integration in the job's list.")
    name: str
    status: RunStatus
    uses_llm: bool
    message: str = Field(default="", description="Last step, or how the run ended.")
    started_at: datetime
    finished_at: datetime | None = None
    rows: int = 0
    outcomes: dict[str, int] = Field(default_factory=dict)
    to_review: int = Field(default=0, description="Rows a person still has to look at.")
    reviewed: int = Field(default=0, description="Rows a person decided.")
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


class RowView(BaseModel):
    row: str
    target: str
    occurrence: str
    part: str
    sources: list[str]
    rule: str = Field(description="The transformation logic as the workbook shows it.")
    outcome: Outcome | None
    decided_by: str
    reason: str
    notes: list[str]
    missing_services: list[str]
    evidence: list[str]


class _Stopped(Exception):
    """The server is shutting down."""


def safe_file_name(name: str | None) -> str:
    """The client's file name without folders, control characters or characters Windows refuses."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    kept = "".join(c for c in base if unicodedata.category(c)[0] != "C")
    path = Path(re.sub(r'[<>:"|?*]', "_", kept).strip(" ."))
    return f"{path.stem[:120].strip(' .')}{path.suffix[:10]}" if path.stem.strip(" .") else ""


class JobService:
    def __init__(self, settings: Settings, *, model_factory: ModelFactory = create_model) -> None:
        self.settings = settings
        self.jobs_dir = long_path((settings.work_dir / "jobs").resolve())
        self._model_factory = model_factory
        self._tasks: dict[tuple[str, int], asyncio.Task[None]] = {}
        self._reviewing: set[tuple[str, int]] = set()
        self._slots = asyncio.Semaphore(_MAX_PARALLEL_RUNS)
        self._projects: dict[str, tuple[Project, list[Integration]]] = {}
        self._loading = threading.Lock()
        self._stopping = threading.Event()
        self._cleanup: asyncio.Task[None] | None = None

    # --- life cycle ---------------------------------------------------------------------------

    async def start(self) -> None:
        await asyncio.to_thread(self.purge_expired)
        self._cleanup = asyncio.create_task(self._clean_regularly())

    async def close(self) -> None:
        """Runs stop at their next step and are marked as interrupted."""
        self._stopping.set()
        if self._cleanup is not None:
            self._cleanup.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._cleanup
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def wait(self, job_id: str, number: int) -> None:
        task = self._tasks.get((job_id, number))
        if task is not None:
            await task

    async def _clean_regularly(self) -> None:
        while True:
            await asyncio.sleep(self.settings.cleanup_interval_minutes * 60)
            try:
                await asyncio.to_thread(self.purge_expired)
            except Exception as exc:  # noqa: BLE001 - cleanup must never stop the service
                logger.error("cleanup_failed", error_type=type(exc).__name__)

    def purge_expired(self, now: datetime | None = None) -> list[str]:
        if not self.jobs_dir.is_dir():
            return []
        cutoff = (now or datetime.now(UTC)) - timedelta(hours=self.settings.job_retention_hours)
        removed = []
        for folder in self.jobs_dir.iterdir():
            if not folder.is_dir() or not _JOB_ID.fullmatch(folder.name) or self._busy(folder.name):
                continue
            try:
                created = self.job(folder.name).created_at
            except (AppError, ValueError):  # unreadable record: fall back to the folder's age
                created = datetime.fromtimestamp(folder.stat().st_mtime, tz=UTC)
            if created < cutoff:
                self._remove(folder.name)
                removed.append(folder.name)
        if removed:
            logger.info("expired_jobs_removed", count=len(removed))
        return removed

    # --- jobs ---------------------------------------------------------------------------------

    def _job_dir(self, job_id: str) -> Path:
        if not _JOB_ID.fullmatch(job_id):
            raise JobNotFoundError(f"Job '{job_id}' not found")
        return self.jobs_dir / job_id

    def _run_dir(self, job_id: str, number: int) -> Path:
        return self._job_dir(job_id) / "runs" / str(number)

    async def upload(self, files: list[Upload]) -> Job:
        """Store the files, read them and list the integrations. Nothing is kept when that fails."""
        if len(files) > _MAX_FILES:
            raise InvalidUploadError(f"At most {_MAX_FILES} files per upload")
        job_id = uuid.uuid4().hex
        folder = self._job_dir(job_id)
        inputs = folder / "input"
        inputs.mkdir(parents=True)
        try:
            names = await self._store(files, inputs)
            job = Job(job_id=job_id, files=names, created_at=datetime.now(UTC))
            write_text(folder / "job.json", job.model_dump_json(indent=2))
            project, integrations = await asyncio.to_thread(self._load, job)
            if not integrations:
                raise InputError("No integration with target rows was found in the upload")
            job.warnings, job.integrations = project.warnings, integrations
            write_text(folder / "job.json", job.model_dump_json(indent=2))
        except BaseException:
            self._remove(job_id)
            raise
        logger.info("job_created", job_id=job_id, files=len(names), integrations=len(integrations))
        return job

    async def _store(self, files: list[Upload], folder: Path) -> list[str]:
        limit, written = self.settings.max_upload_size_bytes, 0
        names: list[str] = []
        for file in files:
            name = safe_file_name(file.filename)
            if Path(name).suffix.lower() not in (".zip", ".xsd"):
                raise InvalidUploadError("Only .zip package exports and .xsd files are accepted")
            if name.casefold() in (n.casefold() for n in names):
                raise InvalidUploadError(f"Two files are named {name}")
            size = 0
            with (folder / name).open("xb") as out:
                while chunk := await file.read(_CHUNK):
                    size += len(chunk)
                    if written + size > limit:
                        raise UploadTooLargeError(
                            f"Upload exceeds the {self.settings.max_upload_size_mb} MB limit"
                        )
                    out.write(chunk)
            if size == 0:
                raise InvalidUploadError(f"{name} is empty")
            written += size
            names.append(name)
        return names

    def job(self, job_id: str) -> Job:
        path = self._job_dir(job_id) / "job.json"
        if not is_file(path):
            raise JobNotFoundError(f"Job '{job_id}' not found")
        return Job.model_validate_json(read_text(path))

    def runs(self, job_id: str) -> list[Run]:
        numbers = range(1, len(self.job(job_id).integrations) + 1)
        return [self.run(job_id, n) for n in numbers if is_file(self._run_dir(job_id, n) / "status.json")]

    async def delete(self, job_id: str) -> None:
        self.job(job_id)
        if self._busy(job_id):
            raise ConflictError("A run or review of this job is still working")
        await asyncio.to_thread(self._remove, job_id)

    def _busy(self, job_id: str) -> bool:
        active = [key for key, task in list(self._tasks.items()) if not task.done()]
        return any(key[0] == job_id for key in (*active, *list(self._reviewing)))

    def _remove(self, job_id: str) -> None:
        self._projects.pop(job_id, None)
        shutil.rmtree(self._job_dir(job_id), ignore_errors=True)

    def _load(self, job: Job) -> tuple[Project, list[Integration]]:
        """The analysed upload, from memory or read again (the result is always the same)."""
        with self._loading:
            if job.job_id in self._projects:
                return self._projects[job.job_id]
            inputs = [self._job_dir(job.job_id) / "input" / name for name in job.files]
            with tempfile.TemporaryDirectory(
                prefix="wm-agent-", dir=long_path(Path(tempfile.gettempdir()))
            ) as tmp:
                project = load_project(inputs, Path(tmp), self.settings)
            loaded = project, find_integrations(project)
            while len(self._projects) >= _MAX_CACHED_PROJECTS:
                self._projects.pop(next(iter(self._projects)))
            self._projects[job.job_id] = loaded
            return loaded

    # --- runs ---------------------------------------------------------------------------------

    def _integration(self, job_id: str, number: int) -> tuple[Job, Integration]:
        job = self.job(job_id)
        if not 1 <= number <= len(job.integrations):
            raise NotFoundError(f"This job has no integration {number}")
        return job, job.integrations[number - 1]

    def run(self, job_id: str, number: int) -> Run:
        self._integration(job_id, number)
        path = self._run_dir(job_id, number) / "status.json"
        if not is_file(path):
            raise NotFoundError(f"Integration {number} has not been mapped yet")
        run = Run.model_validate_json(read_text(path))
        if run.status in _ACTIVE and (job_id, number) not in self._tasks:
            run.status, run.message = RunStatus.INTERRUPTED, "The server stopped during this run"
        return run

    def _save(self, job_id: str, run: Run) -> None:
        write_text(self._run_dir(job_id, run.integration) / "status.json", run.model_dump_json(indent=2))

    async def map(
        self,
        job_id: str,
        number: int,
        *,
        use_llm: bool = True,
        review_all: bool = False,
        resume: bool = False,
    ) -> Run:
        """Start a run. People's decisions are always kept, the model's only with ``resume``."""
        job, integration = self._integration(job_id, number)
        if use_llm:
            require_approval(self.settings)
        key = (job_id, number)
        if key in self._tasks or key in self._reviewing:
            raise ConflictError("This integration is being mapped or reviewed right now")
        run = Run(
            integration=number,
            name=integration.name,
            status=RunStatus.QUEUED,
            uses_llm=use_llm,
            started_at=datetime.now(UTC),
        )
        self._run_dir(job_id, number).mkdir(parents=True, exist_ok=True)
        self._save(job_id, run)
        task = asyncio.create_task(self._work(job, run.model_copy(), review_all, resume))
        self._tasks[key] = task
        task.add_done_callback(lambda _: self._tasks.pop(key, None))
        return run

    async def _work(self, job: Job, run: Run, review_all: bool, resume: bool) -> None:
        try:
            async with self._slots:
                await asyncio.to_thread(self._execute, job, run, review_all, resume)
        except _Stopped:
            run.status, run.message = RunStatus.INTERRUPTED, "The server stopped during this run"
        except AppError as exc:
            run.status, run.message = RunStatus.FAILED, exc.message
        except Exception as exc:
            logger.error("run_failed", job_id=job.job_id, error_type=type(exc).__name__, exc_info=exc)
            run.status, run.message = RunStatus.FAILED, f"Unexpected error: {type(exc).__name__}"
        run.finished_at = datetime.now(UTC)
        self._save(job.job_id, run)

    def _execute(self, job: Job, run: Run, review_all: bool, resume: bool) -> None:
        """In a worker thread, with its own event loop: tracing is CPU work."""

        def on_step(text: str) -> None:
            if self._stopping.is_set():
                raise _Stopped
            run.message = text
            self._save(job.job_id, run)

        run.status = RunStatus.RUNNING
        on_step("reading the packages")
        folder = self._run_dir(job.job_id, run.integration)
        model = self._model_factory(self.settings, run.uses_llm)
        state = self._state(job, run.integration, actor=model.label, review_all=review_all)
        earlier = folder / "decisions.json"
        if is_file(earlier):
            resume_decisions(state, earlier, people_only=not resume)
        runner = AgentRunner(
            state,
            model,
            folder,
            max_steps=self.settings.agent_max_steps,
            max_tokens=self.settings.agent_max_tokens,
            max_seconds=self.settings.agent_max_minutes * 60,
            on_step=on_step,
        )
        result = asyncio.run(runner.run())
        run.status, run.message = RunStatus(result.status), result.reason
        run.steps = result.steps
        run.input_tokens, run.output_tokens = result.input_tokens, result.output_tokens
        _count(run, state)

    def _state(self, job: Job, number: int, *, actor: str = "agent", review_all: bool = False) -> RunState:
        project, integrations = self._load(job)
        wanted = job.integrations[number - 1].id
        integration = next((i for i in integrations if i.id == wanted), None)
        if integration is None:
            raise ConflictError("The list of integrations changed; upload the packages again")
        return open_state(
            project,
            integration,
            template=self.settings.agent_template_path,
            workbook=self._run_dir(job.job_id, number) / "Mapping.xlsx",
            actor=actor,
            review_all=review_all,
        )

    # --- results and review -------------------------------------------------------------------

    def _ended(self, job_id: str, number: int) -> Run:
        run = self.run(job_id, number)
        if run.status in _ACTIVE:
            raise ConflictError("The run is still working")
        if not is_file(self._run_dir(job_id, number) / "decisions.json"):
            raise ConflictError(f"The run has no result (status: {run.status.value}); map it again")
        return run

    def _decided_state(self, job_id: str, number: int) -> tuple[Run, RunState]:
        run = self._ended(job_id, number)
        state = self._state(self.job(job_id), number)
        restore_decisions(state, self._run_dir(job_id, number) / "decisions.json")
        return run, state

    def rows(self, job_id: str, number: int) -> list[RowView]:
        _, state = self._decided_state(job_id, number)
        return [_view(row, state.decisions.get(row.id)) for row in state.rows]

    def workbook(self, job_id: str, number: int) -> Path:
        self._ended(job_id, number)
        path = self._run_dir(job_id, number) / "Mapping.xlsx"
        if not is_file(path):
            raise ConflictError("The run has no workbook; map it again")
        return path

    async def review(self, job_id: str, number: int, review: Review) -> Run:
        key = (job_id, number)
        self._ended(job_id, number)
        if key in self._tasks or key in self._reviewing:
            raise ConflictError("This integration is being mapped or reviewed right now")
        self._reviewing.add(key)
        try:
            return await asyncio.to_thread(self._review, job_id, number, review)
        finally:
            self._reviewing.discard(key)

    def _review(self, job_id: str, number: int, review: Review) -> Run:
        run, state = self._decided_state(job_id, number)
        apply_review(state, review)
        folder = self._run_dir(job_id, number)
        state.write()
        write_text(
            folder / "decisions.json",
            json.dumps([d.model_dump(mode="json") for d in state.decisions.values()], indent=2),
        )
        path = folder / "reviews.json"
        history = json.loads(read_text(path)) if is_file(path) else []
        history.append(ReviewEntry(**review.model_dump()).model_dump(mode="json"))
        write_text(path, json.dumps(history, indent=2, ensure_ascii=False))
        _count(run, state)
        self._save(job_id, run)
        return run


def _count(run: Run, state: RunState) -> None:
    decisions = state.decisions.values()
    run.rows = len(state.rows)
    run.outcomes = dict(Counter(d.outcome.value for d in decisions))
    run.to_review = sum(d.outcome in OPEN_OUTCOMES for d in decisions)
    run.reviewed = sum(d.decided_by.startswith(PERSON) for d in decisions)


def _view(row: Row, decision: SavedDecision | None) -> RowView:
    corrected = decision is not None and decision.outcome is Outcome.CORRECT
    sources = (
        decision.sources
        if decision and corrected
        else [f"{s.record}/{s.name}".strip("/") for c in row.candidates for s in c.sources]
    )
    notes = [*row.flags, *(n for c in row.candidates for n in c.notes)]
    return RowView(
        row=row.id,
        target=f"{row.target.record}/{row.target.name}".strip("/"),
        occurrence=row.occurrence,
        part=row.part,
        sources=list(dict.fromkeys(sources)),
        rule=logic_cell(row, decision),
        outcome=decision.outcome if decision else None,
        decided_by=decision.decided_by if decision else "",
        reason=decision.reason if decision else "",
        notes=list(dict.fromkeys(notes)),
        missing_services=row.missing_services,
        evidence=list(dict.fromkeys(e for c in row.candidates for e in c.evidence)),
    )
