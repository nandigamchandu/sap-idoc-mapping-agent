"""Safe ZIP validation and extraction.

Rejects (raising :class:`UnsafeArchiveError`) rather than "fixing" anything suspicious:

* path traversal: absolute paths, drive letters, ``..`` segments, backslashes, NUL bytes;
* symbolic links and encrypted entries;
* duplicate entries, including case-only duplicates that would collide on
  case-insensitive filesystems (macOS, Windows);
* zip bombs: too many entries, total declared size over the limit, or an extreme
  per-entry compression ratio. Actual bytes written are also counted, because
  ZIP headers can lie about sizes.

OS clutter (``__MACOSX/``, ``.DS_Store``, ``Thumbs.db``) is skipped and reported.
"""

from __future__ import annotations

import re
import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from pydantic import Field, StrictStr

from app.core.exceptions import InvalidUploadError, UnsafeArchiveError
from app.core.logging import get_logger
from app.models.base import DomainModel

logger = get_logger(__name__)

_JUNK_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
_JUNK_DIRS = {"__MACOSX"}
_RATIO_CHECK_MIN_BYTES = 1024 * 1024  # small files compress extremely well legitimately
_CHUNK = 64 * 1024


@dataclass(frozen=True)
class ArchiveLimits:
    max_extracted_bytes: int
    max_entries: int
    max_compression_ratio: int


class ExtractionResult(DomainModel):
    root: Path
    files: list[StrictStr] = Field(
        default_factory=list, description="Extracted file paths (POSIX, relative)."
    )
    skipped: list[StrictStr] = Field(default_factory=list, description="OS clutter entries not extracted.")
    total_bytes: int = Field(default=0, ge=0)


def normalize_entry_name(name: str) -> PurePosixPath | None:
    """Validate a ZIP entry name. Returns None for OS clutter; raises if unsafe."""
    if "\x00" in name:
        raise UnsafeArchiveError("Archive entry name contains a NUL byte")
    if "\\" in name:
        raise UnsafeArchiveError(f"Archive entry uses backslashes: {name!r}")
    if name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        raise UnsafeArchiveError(f"Archive entry has an absolute path: {name!r}")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise UnsafeArchiveError(f"Archive entry escapes the extraction directory: {name!r}")
    if not parts:
        return None
    if parts[0] in _JUNK_DIRS or parts[-1] in _JUNK_NAMES or parts[-1].startswith("._"):
        return None
    return PurePosixPath(*parts)


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    return stat.S_ISLNK(mode)


def validate_archive(
    archive: zipfile.ZipFile, limits: ArchiveLimits
) -> list[tuple[zipfile.ZipInfo, PurePosixPath]]:
    """Check every entry before anything is written. Returns the file entries to extract."""
    infos = archive.infolist()
    if len(infos) > limits.max_entries:
        raise UnsafeArchiveError(f"Archive has {len(infos)} entries (limit {limits.max_entries})")

    planned: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
    seen: set[str] = set()
    declared_total = 0
    for info in infos:
        if info.flag_bits & 0x1:
            raise UnsafeArchiveError(f"Encrypted archive entries are not supported: {info.filename!r}")
        if _is_symlink(info):
            raise UnsafeArchiveError(f"Archive contains a symbolic link: {info.filename!r}")
        path = normalize_entry_name(info.filename)
        if path is None or info.is_dir():
            continue
        key = str(path).casefold()
        if key in seen:
            raise UnsafeArchiveError(f"Archive contains duplicate entries for {str(path)!r}")
        seen.add(key)
        if info.file_size > _RATIO_CHECK_MIN_BYTES:
            ratio = info.file_size / max(info.compress_size, 1)
            if ratio > limits.max_compression_ratio:
                raise UnsafeArchiveError(
                    f"Entry {str(path)!r} has compression ratio {ratio:.0f}:1 "
                    f"(limit {limits.max_compression_ratio}:1)"
                )
        declared_total += info.file_size
        if declared_total > limits.max_extracted_bytes:
            raise UnsafeArchiveError(f"Archive expands beyond the {limits.max_extracted_bytes} byte limit")
        planned.append((info, path))

    # A file path that is also used as a directory prefix would collide on disk.
    file_keys = {str(p).casefold() for _, p in planned}
    for _, path in planned:
        for parent in path.parents:
            if str(parent) != "." and str(parent).casefold() in file_keys:
                raise UnsafeArchiveError(f"Archive path {str(parent)!r} is both a file and a directory")
    return planned


def extract_zip_safely(archive_path: Path, dest_dir: Path, limits: ArchiveLimits) -> ExtractionResult:
    """Validate then extract ``archive_path`` into ``dest_dir`` (must not exist or be empty).

    On any failure the partially extracted directory is removed.
    """
    if not zipfile.is_zipfile(archive_path):
        raise InvalidUploadError("Uploaded file is not a valid ZIP archive")
    if dest_dir.exists() and any(dest_dir.iterdir()):
        raise ValueError(f"Extraction directory must be empty: {dest_dir}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_root = dest_dir.resolve()

    try:
        with zipfile.ZipFile(archive_path) as archive:
            planned = validate_archive(archive, limits)
            skipped = sorted(
                info.filename
                for info in archive.infolist()
                if not info.is_dir() and normalize_entry_name(info.filename) is None
            )
            total = 0
            files: list[str] = []
            for info, rel_path in planned:
                target = (dest_root / rel_path).resolve()
                if not target.is_relative_to(dest_root):  # defense in depth
                    raise UnsafeArchiveError(
                        f"Entry resolves outside extraction directory: {info.filename!r}"
                    )
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(info) as src, target.open("xb") as dst:
                    while chunk := src.read(_CHUNK):
                        written += len(chunk)
                        total += len(chunk)
                        if written > info.file_size:
                            raise UnsafeArchiveError(
                                f"Entry {info.filename!r} is larger than its header declares"
                            )
                        if total > limits.max_extracted_bytes:
                            raise UnsafeArchiveError(
                                f"Archive expands beyond the {limits.max_extracted_bytes} byte limit"
                            )
                        dst.write(chunk)
                files.append(str(rel_path))
    except zipfile.BadZipFile as exc:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise InvalidUploadError(f"Corrupt ZIP archive: {exc}") from exc
    except Exception:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise

    if not files:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise InvalidUploadError("Archive contains no files")

    logger.info("zip_extracted", files=len(files), skipped=len(skipped), total_bytes=total)
    return ExtractionResult(root=dest_dir, files=files, skipped=skipped, total_bytes=total)


_SAFE_FOLDER = re.compile(r"[^A-Za-z0-9._-]+")


def archive_folder_names(archive_names: list[str]) -> list[str]:
    """Distinct, filesystem-safe folder names (one per archive) derived from the file names."""
    used: set[str] = set()
    names: list[str] = []
    for name in archive_names:
        stem = name.rsplit("/", 1)[-1]
        stem = stem[:-4] if stem.lower().endswith(".zip") else stem
        base = _SAFE_FOLDER.sub("_", stem).strip("._") or "archive"
        base = base[:100]
        candidate, n = base, 2
        while candidate.lower() in used:
            candidate, n = f"{base}_{n}", n + 1
        used.add(candidate.lower())
        names.append(candidate)
    return names


def extract_archives_safely(
    archives: list[tuple[Path, str]], dest_dir: Path, limits: ArchiveLimits
) -> list[ExtractionResult]:
    """Extract several archives (``(path, original name)``) into one directory.

    A single archive is extracted directly into ``dest_dir``. With several, each goes into its
    own sub-folder named after the archive, so identical paths in two archives cannot collide.
    The size and entry limits apply to all archives together. On failure ``dest_dir`` is removed.
    """
    if not archives:
        raise InvalidUploadError("No archive uploaded")
    if len(archives) == 1:
        return [extract_zip_safely(archives[0][0], dest_dir, limits)]
    if dest_dir.exists() and any(dest_dir.iterdir()):
        raise ValueError(f"Extraction directory must be empty: {dest_dir}")
    folders = archive_folder_names([name for _, name in archives])
    results: list[ExtractionResult] = []
    used_bytes = used_entries = 0
    try:
        for (path, name), folder in zip(archives, folders, strict=True):
            remaining = ArchiveLimits(
                max_extracted_bytes=limits.max_extracted_bytes - used_bytes,
                max_entries=limits.max_entries - used_entries,
                max_compression_ratio=limits.max_compression_ratio,
            )
            if remaining.max_extracted_bytes <= 0 or remaining.max_entries <= 0:
                raise UnsafeArchiveError("The uploaded archives together exceed the extraction limits")
            try:
                result = extract_zip_safely(path, dest_dir / folder, remaining)
            except (InvalidUploadError, UnsafeArchiveError) as exc:
                raise type(exc)(f"{name}: {exc.message}") from exc
            used_bytes += result.total_bytes
            used_entries += len(result.files) + len(result.skipped)
            results.append(result)
    except BaseException:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise
    return results
