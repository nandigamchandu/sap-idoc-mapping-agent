"""Package ingestion: store upload → validate → extract → inventory.

Storage policy
--------------
Everything for a job lives under ``<WORK_DIR>/jobs/<job_id>/``::

    job.json         job record (status, timestamps)
    extracted/       safely extracted package contents (one sub-folder per archive
                     when several ZIPs were uploaded together)
    inventory.json   package inventory

Several ZIPs can be uploaded as one job, typically a package plus the packages it
depends on. Uploaded ZIPs are deleted as soon as they have been extracted. Job directories
older than ``JOB_RETENTION_HOURS`` are purged at startup and periodically
(``CLEANUP_INTERVAL_MINUTES``), together with their workflow checkpoints.
"""

from __future__ import annotations

import re
import shutil
import threading
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from starlette.concurrency import run_in_threadpool

from app.config import Settings
from app.core.exceptions import InvalidUploadError, JobNotFoundError, UploadTooLargeError
from app.core.logging import get_logger
from app.models.package import PackageInventory
from app.models.workflow_state import JobRecord, JobStatus
from app.parsers.inventory import build_inventory
from app.parsers.zip_parser import ArchiveLimits, extract_archives_safely

logger = get_logger(__name__)

JOB_ID_PATTERN = r"^[0-9a-f]{32}$"
_JOB_ID_RE = re.compile(JOB_ID_PATTERN)
_CHUNK = 1024 * 1024


class AsyncReadable(Protocol):
    """The subset of FastAPI's UploadFile used here (keeps the service framework-agnostic)."""

    filename: str | None

    async def read(self, size: int = -1) -> bytes: ...


def sanitize_filename(name: str | None) -> str:
    """Display-only original filename: basename, no control characters, bounded length."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(ch for ch in base if unicodedata.category(ch)[0] != "C").strip()
    return cleaned[:255] or "upload.zip"


class JobStorage:
    """Filesystem layout for jobs. All paths are derived from validated job IDs."""

    def __init__(self, work_dir: Path) -> None:
        self.jobs_dir = (work_dir / "jobs").resolve()
        self._lock = threading.Lock()

    @staticmethod
    def new_job_id() -> str:
        return uuid.uuid4().hex

    def job_dir(self, job_id: str) -> Path:
        if not _JOB_ID_RE.fullmatch(job_id):
            raise JobNotFoundError(f"Job '{job_id}' not found")
        return self.jobs_dir / job_id

    def upload_path(self, job_id: str, index: int = 0) -> Path:
        return self.job_dir(job_id) / ("upload.zip" if index == 0 else f"upload_{index}.zip")

    def extracted_dir(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "extracted"

    def inventory_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "inventory.json"

    def record_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "job.json"

    def save_record(self, record: JobRecord) -> None:
        self.record_path(record.job_id).write_text(record.model_dump_json(indent=2), encoding="utf-8")

    def load_record(self, job_id: str) -> JobRecord:
        path = self.record_path(job_id)
        if not path.is_file():
            raise JobNotFoundError(f"Job '{job_id}' not found")
        return JobRecord.model_validate_json(path.read_text(encoding="utf-8"))

    def update_record(self, job_id: str, **changes: Any) -> JobRecord:
        """Atomic read-modify-write of job.json (workflow nodes run in worker threads)."""
        with self._lock:
            record = self.load_record(job_id)
            data = record.model_dump()
            data.update(changes, updated_at=datetime.now(UTC))
            updated = JobRecord.model_validate(data)
            path = self.record_path(job_id)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(updated.model_dump_json(indent=2), encoding="utf-8")
            tmp.replace(path)
            return updated

    def extracted_exists(self, job_id: str) -> bool:
        return self.extracted_dir(job_id).is_dir()

    def delete(self, job_id: str) -> None:
        shutil.rmtree(self.job_dir(job_id), ignore_errors=True)


class PackageService:
    def __init__(self, settings: Settings, storage: JobStorage | None = None) -> None:
        self._settings = settings
        self._storage = storage or JobStorage(settings.work_dir)
        self._limits = ArchiveLimits(
            max_extracted_bytes=settings.max_extracted_size_bytes,
            max_entries=settings.max_archive_entries,
            max_compression_ratio=settings.max_compression_ratio,
        )

    @property
    def storage(self) -> JobStorage:
        return self._storage

    async def ingest_upload(self, upload: AsyncReadable) -> PackageInventory:
        return await self.ingest_uploads([upload])

    async def ingest_uploads(self, uploads: list[AsyncReadable]) -> PackageInventory:
        """One job from one or more package ZIPs (e.g. a package plus its dependencies)."""
        if not uploads:
            raise InvalidUploadError("No file uploaded")
        if len(uploads) > self._settings.max_upload_files:
            raise InvalidUploadError(
                f"Too many files: {len(uploads)} (limit {self._settings.max_upload_files} per upload)"
            )
        # Check the names the client sent; sanitize_filename's fallback is for display only.
        for upload in uploads:
            if not (upload.filename or "").strip().lower().endswith(".zip"):
                raise InvalidUploadError("Only .zip webMethods package exports are accepted")
        names = [sanitize_filename(u.filename) for u in uploads]
        duplicates = sorted({n for n in names if [m.lower() for m in names].count(n.lower()) > 1})
        if duplicates:
            raise InvalidUploadError(f"The same file was uploaded more than once: {', '.join(duplicates)}")

        job_id = self._storage.new_job_id()
        job_dir = self._storage.job_dir(job_id)
        job_dir.mkdir(parents=True)
        try:
            remaining = self._settings.max_upload_size_bytes
            for index, upload in enumerate(uploads):
                remaining -= await self._write_upload(
                    upload, self._storage.upload_path(job_id, index), remaining, names[index]
                )
            record = JobRecord(
                job_id=job_id, source_archive=names[0], source_archives=names, status=JobStatus.EXTRACTING
            )
            self._storage.save_record(record)
            inventory = await run_in_threadpool(self._extract_and_inventory, job_id, names)
        except Exception:
            self._storage.delete(job_id)
            raise

        record.status = JobStatus.UPLOADED
        record.updated_at = datetime.now(UTC)
        self._storage.save_record(record)
        logger.info(
            "package_ingested",
            job_id=job_id,
            archives=len(names),
            artifacts=len(inventory.artifacts),
            packages=[p.package_name for p in inventory.packages],
        )
        return inventory

    async def _write_upload(self, upload: AsyncReadable, target: Path, limit: int, name: str) -> int:
        written = 0
        with target.open("xb") as fh:
            while chunk := await upload.read(_CHUNK):
                written += len(chunk)
                if written > limit:
                    raise UploadTooLargeError(
                        f"Upload exceeds the {self._settings.max_upload_size_mb} MB limit"
                    )
                fh.write(chunk)
        if written == 0:
            raise InvalidUploadError(f"Uploaded file is empty: {name}")
        return written

    def _extract_and_inventory(self, job_id: str, names: list[str]) -> PackageInventory:
        uploads = [(self._storage.upload_path(job_id, i), name) for i, name in enumerate(names)]
        extracted = self._storage.extracted_dir(job_id)
        try:
            extract_archives_safely(uploads, extracted, self._limits)
        finally:
            for path, _ in uploads:  # storage policy: keep only extracted content
                path.unlink(missing_ok=True)
        inventory = build_inventory(
            extracted,
            job_id=job_id,
            source_archive=names[0],
            source_archives=names,
            max_parse_bytes=self._settings.max_parse_file_size_bytes,
        )
        _reject_duplicate_packages(inventory)
        self._storage.inventory_path(job_id).write_text(inventory.model_dump_json(indent=2), encoding="utf-8")
        return inventory

    def get_inventory(self, job_id: str) -> PackageInventory:
        path = self._storage.inventory_path(job_id)
        if not path.is_file():
            raise JobNotFoundError(f"Job '{job_id}' not found")
        return PackageInventory.model_validate_json(path.read_text(encoding="utf-8"))

    def purge_expired(self, now: datetime | None = None) -> list[str]:
        """Delete job directories older than the retention period. Returns the removed job IDs.

        Jobs that are being processed are skipped (they are purged on a later run).
        """
        jobs_dir = self._storage.jobs_dir
        if not jobs_dir.is_dir():
            return []
        cutoff = (now or datetime.now(UTC)) - timedelta(hours=self._settings.job_retention_hours)
        removed: list[str] = []
        for job_dir in jobs_dir.iterdir():
            if not job_dir.is_dir() or not _JOB_ID_RE.fullmatch(job_dir.name):
                continue
            try:
                record = self._storage.load_record(job_dir.name)
                created = record.created_at
                if record.status in (JobStatus.ANALYZING, JobStatus.GENERATING_EXCEL, JobStatus.EXTRACTING):
                    continue
            except Exception:  # noqa: BLE001 - unreadable record: fall back to directory age
                created = datetime.fromtimestamp(job_dir.stat().st_mtime, tz=UTC)
            if created < cutoff:
                shutil.rmtree(job_dir, ignore_errors=True)
                removed.append(job_dir.name)
        if removed:
            logger.info("expired_jobs_purged", count=len(removed))
        return removed


def _reject_duplicate_packages(inventory: PackageInventory) -> None:
    """Two copies of one package would give every service and document type two definitions."""
    roots: dict[str, list[str]] = {}
    for package in inventory.packages:
        roots.setdefault(package.package_name, []).append(package.root_path)
    duplicated = {name: paths for name, paths in roots.items() if len(paths) > 1}
    if duplicated:
        listing = "; ".join(f"{name} (in {', '.join(paths)})" for name, paths in sorted(duplicated.items()))
        raise InvalidUploadError(f"Package uploaded more than once: {listing}")
