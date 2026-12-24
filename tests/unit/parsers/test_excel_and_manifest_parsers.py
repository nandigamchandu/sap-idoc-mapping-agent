from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook

from app.core.exceptions import ArtifactParseError
from app.parsers.excel_parser import OLE2_MAGIC, summarize_workbook
from app.parsers.manifest_parser import parse_manifest
from tests.package_builder import MANIFEST, MANIFEST_WITHOUT_NAME

MB = 1024 * 1024


def test_summarizes_sheets_and_detects_header_row(tmp_path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Translation"
    ws["A1"] = "SAP_StockStatus"
    ws.append(["In Value", "Out Value"])
    ws.append(["01", "A"])
    wb.create_sheet("Empty")
    path = tmp_path / "xref.xlsx"
    wb.save(path)

    summary = summarize_workbook(path, source_file="xref.xlsx", max_bytes=MB)
    first, empty = summary.sheets
    assert first.name == "Translation"
    assert first.header_row == 2
    assert first.headers == ["In Value", "Out Value"]
    assert empty.headers == []


def test_rejects_legacy_xls(tmp_path: Path) -> None:
    path = tmp_path / "old.xls"
    path.write_bytes(OLE2_MAGIC + b"\x00" * 100)
    with pytest.raises(ArtifactParseError, match=r"Legacy \.xls"):
        summarize_workbook(path, source_file="old.xls", max_bytes=MB)


def test_rejects_corrupt_workbook(tmp_path: Path) -> None:
    path = tmp_path / "bad.xlsx"
    path.write_bytes(b"PK\x03\x04 not really a workbook")
    with pytest.raises(ArtifactParseError, match="Unreadable workbook"):
        summarize_workbook(path, source_file="bad.xlsx", max_bytes=MB)


def test_manifest_fields(tmp_path: Path) -> None:
    path = tmp_path / "manifest.v3"
    path.write_text(MANIFEST)
    meta = parse_manifest(path, source_file="manifest.v3", root_path=".", fallback_name=None, max_bytes=MB)
    assert meta.package_name == "TestPkg_v1"
    assert (meta.version, meta.build) == ("2.0", "7")
    assert meta.description == "Synthetic test package"
    assert meta.dependencies == ["WmPublic", "Test_TranslationObjects_v1"]
    assert meta.startup_services == ["TestPkg_v1.utils:init"]
    assert meta.notes == []


def test_manifest_without_name_uses_ns_folder_and_says_so(tmp_path: Path) -> None:
    path = tmp_path / "manifest.v3"
    path.write_text(MANIFEST_WITHOUT_NAME)
    meta = parse_manifest(
        path, source_file="manifest.v3", root_path=".", fallback_name="FromNs_v1", max_bytes=MB
    )
    assert meta.package_name == "FromNs_v1"
    assert meta.dependencies == []
    assert meta.build is None
    assert "derived from ns/" in meta.notes[0]
