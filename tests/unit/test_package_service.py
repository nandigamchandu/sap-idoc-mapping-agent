from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.config import Settings
from app.core.exceptions import InvalidUploadError, JobNotFoundError, UnsafeArchiveError, UploadTooLargeError
from app.models.workflow_state import JobRecord, JobStatus
from app.services.package_service import JobStorage, PackageService, sanitize_filename
from tests.conftest import make_settings
from tests.package_builder import build_zip, standard_package_files


class FakeUpload:
    def __init__(self, data: bytes, filename: str | None = "pkg.zip") -> None:
        self.filename = filename
        self._data = data
        self._pos = 0

    async def read(self, size: int = -1) -> bytes:
        end = len(self._data) if size < 0 else self._pos + size
        chunk = self._data[self._pos : end]
        self._pos += len(chunk)
        return chunk


@pytest.fixture
def service_settings(tmp_path: Path) -> Settings:
    return make_settings(work_dir=tmp_path / "var", max_upload_size_mb=1)


@pytest.fixture
def service(service_settings: Settings) -> PackageService:
    return PackageService(service_settings)


def _jobs(service: PackageService) -> list[Path]:
    jobs_dir = service.storage.jobs_dir
    return list(jobs_dir.iterdir()) if jobs_dir.exists() else []


async def test_ingest_extracts_inventories_and_drops_upload(service: PackageService) -> None:
    inventory = await service.ingest_upload(FakeUpload(build_zip(standard_package_files())))
    job_dir = service.storage.job_dir(inventory.job_id)
    assert (job_dir / "extracted" / "manifest.v3").is_file()
    assert (job_dir / "inventory.json").is_file()
    assert not (job_dir / "upload.zip").exists()  # storage policy
    assert service.storage.load_record(inventory.job_id).source_archive == "pkg.zip"
    assert service.get_inventory(inventory.job_id) == inventory


@pytest.mark.parametrize("filename", ["pkg.tar.gz", "pkg", None])
async def test_rejects_non_zip_filenames(service: PackageService, filename: str | None) -> None:
    with pytest.raises(InvalidUploadError, match=r"\.zip"):
        await service.ingest_upload(FakeUpload(b"PK", filename=filename))
    assert _jobs(service) == []


async def test_rejects_empty_upload(service: PackageService) -> None:
    with pytest.raises(InvalidUploadError, match="empty"):
        await service.ingest_upload(FakeUpload(b""))
    assert _jobs(service) == []


async def test_rejects_oversized_upload_and_cleans_up(service: PackageService) -> None:
    with pytest.raises(UploadTooLargeError):
        await service.ingest_upload(FakeUpload(b"x" * (2 * 1024 * 1024)))
    assert _jobs(service) == []


async def test_unsafe_archive_leaves_nothing_behind(service: PackageService) -> None:
    with pytest.raises(UnsafeArchiveError):
        await service.ingest_upload(FakeUpload(build_zip({"a.txt": "1", "A.TXT": "2"})))
    assert _jobs(service) == []


async def test_not_a_zip_is_rejected(service: PackageService) -> None:
    with pytest.raises(InvalidUploadError, match="not a valid ZIP"):
        await service.ingest_upload(FakeUpload(b"definitely not a zip"))


def test_unknown_or_malformed_job_ids(service: PackageService) -> None:
    with pytest.raises(JobNotFoundError):
        service.get_inventory("f" * 32)
    for bad in ("../../etc", "ABC", "f" * 31):
        with pytest.raises(JobNotFoundError):
            service.storage.job_dir(bad)


async def test_purge_removes_only_expired_jobs(service: PackageService, service_settings: Settings) -> None:
    keep = await service.ingest_upload(FakeUpload(build_zip(standard_package_files())))
    old = await service.ingest_upload(FakeUpload(build_zip(standard_package_files())))
    record = service.storage.load_record(old.job_id)
    record.created_at = datetime.now(UTC) - timedelta(hours=service_settings.job_retention_hours + 1)
    service.storage.save_record(record)

    # A directory without a readable record falls back to its modification time.
    orphan = service.storage.jobs_dir / ("e" * 32)
    orphan.mkdir()
    old_ts = (datetime.now(UTC) - timedelta(days=30)).timestamp()
    os.utime(orphan, (old_ts, old_ts))
    # Non-job directories are never touched.
    (service.storage.jobs_dir / "not-a-job").mkdir()

    assert sorted(service.purge_expired()) == sorted([old.job_id, "e" * 32])
    remaining = sorted(p.name for p in _jobs(service))
    assert remaining == sorted([keep.job_id, "not-a-job"])


def test_purge_without_jobs_dir(service: PackageService) -> None:
    assert service.purge_expired() == []


async def test_purge_skips_jobs_being_processed(service: PackageService, service_settings: Settings) -> None:
    job = await service.ingest_upload(FakeUpload(build_zip(standard_package_files())))
    service.storage.update_record(
        job.job_id,
        status=JobStatus.ANALYZING,
        created_at=datetime.now(UTC) - timedelta(hours=service_settings.job_retention_hours + 1),
    )
    assert service.purge_expired() == []


def test_job_record_requires_hex_id() -> None:
    with pytest.raises(ValueError):
        JobRecord(job_id="../x")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("pkg.zip", "pkg.zip"),
        ("C:\\Users\\me\\pkg.zip", "pkg.zip"),
        ("../../etc/pkg.zip", "pkg.zip"),
        ("bad\x00\nname.zip", "badname.zip"),
        ("", "upload.zip"),
        (None, "upload.zip"),
    ],
)
def test_sanitize_filename(raw: str | None, expected: str) -> None:
    assert sanitize_filename(raw) == expected


def test_storage_paths_stay_inside_jobs_dir(tmp_path: Path) -> None:
    storage = JobStorage(tmp_path)
    job_id = storage.new_job_id()
    assert storage.extracted_dir(job_id).resolve().is_relative_to(storage.jobs_dir)
