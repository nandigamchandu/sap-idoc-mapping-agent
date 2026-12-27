"""Behaviour that differs between Windows and macOS / Linux."""

from __future__ import annotations

import sys
import threading
import zipfile
from pathlib import Path

import pytest

from app.config import Settings
from app.core import files
from app.core.exceptions import UnsafeArchiveError
from app.parsers.zip_parser import ArchiveLimits, extract_zip_safely, normalize_entry_name


def test_extended_path() -> None:
    assert files.extended_path("C:\\work\\var") == "\\\\?\\C:\\work\\var"
    assert files.extended_path("\\\\server\\share\\x") == "\\\\?\\UNC\\server\\share\\x"
    assert files.extended_path("\\\\?\\C:\\work") == "\\\\?\\C:\\work"


def test_replace_waits_for_a_file_in_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, target = tmp_path / "new", tmp_path / "old"
    source.write_text("new", encoding="utf-8")
    real, calls = Path.replace, []

    def busy_twice(self: Path, other: Path) -> Path:
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        return real(self, other)

    monkeypatch.setattr(files, "_DELAY_SECONDS", 0)
    monkeypatch.setattr(Path, "replace", busy_twice)
    files.replace_file(source, target)
    assert len(calls) == 3 and target.read_text(encoding="utf-8") == "new"


def test_job_updates_while_status_is_polled(tmp_path: Path) -> None:
    path = tmp_path / "status.json"
    files.write_text(path, "0")
    stop, errors = threading.Event(), []

    def poll() -> None:
        while not stop.is_set():
            try:
                assert files.is_file(path) and files.read_text(path).isdigit()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    readers = [threading.Thread(target=poll) for _ in range(4)]
    for reader in readers:
        reader.start()
    try:
        for n in range(100):
            files.write_text(path, str(n))
    finally:
        stop.set()
        for reader in readers:
            reader.join()
    assert errors == []


def test_deep_folders_and_trailing_dots_are_extracted(tmp_path: Path) -> None:
    name = "ns/" + "/".join(f"a_long_folder_name_{i}" for i in range(16)) + "/dot./flow.xml"
    archive = tmp_path / "deep.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(name, "<FLOW/>")
    dest = files.long_path(tmp_path) / "out"
    extract_zip_safely(archive, dest, ArchiveLimits(10_000, 10, 200))
    assert [p.relative_to(dest).as_posix() for p in dest.rglob("*.xml")] == [name]


def test_names_windows_cannot_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(UnsafeArchiveError, match="Windows"):
        normalize_entry_name("ns/ab:cd.xml")


def test_env_file_saved_by_notepad(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("OLLAMA_MODEL=from-file\n", encoding="utf-8-sig")
    assert Settings(_env_file=env).ollama_model == "from-file"  # type: ignore[call-arg]
