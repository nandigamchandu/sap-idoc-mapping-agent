from __future__ import annotations

import io
import stat
import warnings
import zipfile
from pathlib import Path

import pytest

from app.core.exceptions import InvalidUploadError, UnsafeArchiveError
from app.parsers.zip_parser import (
    ArchiveLimits,
    archive_folder_names,
    extract_archives_safely,
    extract_zip_safely,
    normalize_entry_name,
)
from tests.package_builder import build_zip, dependency_package_files, standard_package_files

LIMITS = ArchiveLimits(max_extracted_bytes=10 * 1024 * 1024, max_entries=1000, max_compression_ratio=200)


def _zip_path(tmp_path: Path, files: dict[str, bytes | str]) -> Path:
    path = tmp_path / "upload.zip"
    path.write_bytes(build_zip(files))
    return path


def _raw_zip(tmp_path: Path, infos: list[tuple[zipfile.ZipInfo, bytes]]) -> Path:
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # duplicate-name warnings are the point of some tests
        with zipfile.ZipFile(buffer, "w") as archive:
            for info, data in infos:
                archive.writestr(info, data)
    path = tmp_path / "raw.zip"
    path.write_bytes(buffer.getvalue())
    return path


def test_extracts_package_and_preserves_structure(tmp_path: Path) -> None:
    files = standard_package_files()
    result = extract_zip_safely(_zip_path(tmp_path, files), tmp_path / "out", LIMITS)
    assert sorted(result.files) == sorted(files)
    assert (tmp_path / "out" / "ns/TestPkg_v1/maps/mapItem/flow.xml").read_bytes() == files[
        "ns/TestPkg_v1/maps/mapItem/flow.xml"
    ]
    assert result.total_bytes == sum(len(v) for v in files.values())


def test_skips_os_clutter(tmp_path: Path) -> None:
    files: dict[str, bytes | str] = {
        "manifest.v3": "x",
        "__MACOSX/._manifest.v3": "junk",
        "ns/.DS_Store": "junk",
        "ns/._node.idf": "junk",
    }
    result = extract_zip_safely(_zip_path(tmp_path, files), tmp_path / "out", LIMITS)
    assert result.files == ["manifest.v3"]
    assert len(result.skipped) == 3


@pytest.mark.parametrize(
    "name",
    ["../evil.txt", "a/../../evil.txt", "/etc/passwd", "C:/evil.txt", "a\\..\\evil.txt", "a\x00b"],
)
def test_rejects_unsafe_entry_names(name: str) -> None:
    with pytest.raises(UnsafeArchiveError):
        normalize_entry_name(name)


def test_normalizes_dot_segments() -> None:
    assert str(normalize_entry_name("./ns//pkg/./node.idf")) == "ns/pkg/node.idf"


def test_path_traversal_archive_is_rejected_and_nothing_written(tmp_path: Path) -> None:
    archive = _raw_zip(tmp_path, [(zipfile.ZipInfo("ok.txt"), b"ok"), (zipfile.ZipInfo("../evil.txt"), b"x")])
    with pytest.raises(UnsafeArchiveError):
        extract_zip_safely(archive, tmp_path / "out", LIMITS)
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "out").exists()


def test_rejects_symlink_entries(tmp_path: Path) -> None:
    info = zipfile.ZipInfo("link")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with pytest.raises(UnsafeArchiveError, match="symbolic link"):
        extract_zip_safely(_raw_zip(tmp_path, [(info, b"/etc/passwd")]), tmp_path / "out", LIMITS)


def _set_encryption_flag(data: bytes) -> bytes:
    """zipfile cannot write encrypted entries, so set general-purpose bit 0 in the headers directly."""
    buf = bytearray(data)
    for signature, flag_offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        pos = buf.find(signature)
        while pos != -1:
            buf[pos + flag_offset] |= 0x01
            pos = buf.find(signature, pos + 4)
    return bytes(buf)


def test_rejects_encrypted_entries(tmp_path: Path) -> None:
    path = tmp_path / "enc.zip"
    path.write_bytes(_set_encryption_flag(build_zip({"secret.txt": "data"}, compression=zipfile.ZIP_STORED)))
    with zipfile.ZipFile(path) as archive:
        assert archive.infolist()[0].flag_bits & 0x1  # precondition: the entry really is flagged
    with pytest.raises(UnsafeArchiveError, match="Encrypted"):
        extract_zip_safely(path, tmp_path / "out", LIMITS)


def test_rejects_duplicate_entries(tmp_path: Path) -> None:
    archive = _raw_zip(tmp_path, [(zipfile.ZipInfo("a.xml"), b"1"), (zipfile.ZipInfo("a.xml"), b"2")])
    with pytest.raises(UnsafeArchiveError, match="duplicate"):
        extract_zip_safely(archive, tmp_path / "out", LIMITS)


def test_rejects_case_only_duplicates(tmp_path: Path) -> None:
    with pytest.raises(UnsafeArchiveError, match="duplicate"):
        extract_zip_safely(_zip_path(tmp_path, {"A.xml": "1", "a.xml": "2"}), tmp_path / "out", LIMITS)


def test_rejects_file_directory_collision(tmp_path: Path) -> None:
    with pytest.raises(UnsafeArchiveError, match="both a file and a directory"):
        extract_zip_safely(_zip_path(tmp_path, {"a": "1", "a/b": "2"}), tmp_path / "out", LIMITS)


def test_rejects_too_many_entries(tmp_path: Path) -> None:
    limits = ArchiveLimits(max_extracted_bytes=10_000, max_entries=2, max_compression_ratio=200)
    with pytest.raises(UnsafeArchiveError, match="entries"):
        extract_zip_safely(_zip_path(tmp_path, {"a": "1", "b": "2", "c": "3"}), tmp_path / "out", limits)


def test_rejects_total_size_over_limit(tmp_path: Path) -> None:
    limits = ArchiveLimits(max_extracted_bytes=100, max_entries=10, max_compression_ratio=10_000)
    with pytest.raises(UnsafeArchiveError, match="byte limit"):
        extract_zip_safely(_zip_path(tmp_path, {"a": "x" * 101}), tmp_path / "out", limits)


def test_rejects_zip_bomb_compression_ratio(tmp_path: Path) -> None:
    bomb = {"zeros.bin": b"\x00" * (4 * 1024 * 1024)}
    with pytest.raises(UnsafeArchiveError, match="compression ratio"):
        extract_zip_safely(_zip_path(tmp_path, bomb), tmp_path / "out", LIMITS)


def test_rejects_non_zip(tmp_path: Path) -> None:
    path = tmp_path / "fake.zip"
    path.write_bytes(b"this is not a zip")
    with pytest.raises(InvalidUploadError, match="not a valid ZIP"):
        extract_zip_safely(path, tmp_path / "out", LIMITS)


def test_rejects_archive_without_files(tmp_path: Path) -> None:
    archive = _raw_zip(tmp_path, [(zipfile.ZipInfo("only_dir/"), b"")])
    with pytest.raises(InvalidUploadError, match="no files"):
        extract_zip_safely(archive, tmp_path / "out", LIMITS)
    assert not (tmp_path / "out").exists()


def test_refuses_non_empty_destination(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "existing").write_text("x")
    with pytest.raises(ValueError, match="must be empty"):
        extract_zip_safely(_zip_path(tmp_path, {"a": "1"}), dest, LIMITS)


# --- several archives -----------------------------------------------------------------------------


def _named_zip(tmp_path: Path, name: str, files: dict[str, bytes | str]) -> tuple[Path, str]:
    path = tmp_path / f"in_{name}"
    path.write_bytes(build_zip(files))
    return path, name


def test_single_archive_extracts_directly(tmp_path: Path) -> None:
    archive = _named_zip(tmp_path, "pkg.zip", standard_package_files())
    extract_archives_safely([archive], tmp_path / "out", LIMITS)
    assert (tmp_path / "out" / "manifest.v3").is_file()


def test_several_archives_get_one_folder_each(tmp_path: Path) -> None:
    archives = [
        _named_zip(tmp_path, "Main Pkg.zip", standard_package_files()),
        _named_zip(tmp_path, "dep.zip", dependency_package_files()),
        _named_zip(tmp_path, "same-paths.zip", {"manifest.v3": "<Values/>"}),
    ]
    results = extract_archives_safely(archives, tmp_path / "out", LIMITS)
    assert [r.root.name for r in results] == ["Main_Pkg", "dep", "same-paths"]
    assert (tmp_path / "out" / "Main_Pkg" / "manifest.v3").is_file()
    assert (tmp_path / "out" / "same-paths" / "manifest.v3").is_file()  # same path, no collision
    assert (tmp_path / "out" / "dep" / "ns").is_dir()


def test_failing_archive_is_named_and_nothing_is_left(tmp_path: Path) -> None:
    archives = [
        _named_zip(tmp_path, "good.zip", standard_package_files()),
        _named_zip(tmp_path, "evil.zip", {"../escape.txt": "x"}),
    ]
    with pytest.raises(UnsafeArchiveError, match=r"^evil\.zip: "):
        extract_archives_safely(archives, tmp_path / "out", LIMITS)
    assert not (tmp_path / "out").exists()


def test_limits_apply_to_all_archives_together(tmp_path: Path) -> None:
    limits = ArchiveLimits(max_extracted_bytes=1500, max_entries=1000, max_compression_ratio=200)
    archives = [_named_zip(tmp_path, f"{i}.zip", {"a.txt": "x" * 1000}) for i in range(2)]
    extract_archives_safely(archives[:1], tmp_path / "one", limits)  # each alone fits
    with pytest.raises(UnsafeArchiveError):
        extract_archives_safely(archives, tmp_path / "both", limits)
    assert not (tmp_path / "both").exists()


def test_archive_folder_names_are_safe_and_distinct() -> None:
    assert archive_folder_names(["a.zip", "A.ZIP", "a b.zip", "../x.zip", "...zip"]) == [
        "a",
        "A_2",
        "a_b",
        "x",
        "archive",
    ]
