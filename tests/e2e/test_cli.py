from __future__ import annotations

import json
from pathlib import Path

import pytest
from openpyxl import load_workbook

from app.cli import main
from tests.mapping_package import mapping_package_zip

pytestmark = pytest.mark.e2e


@pytest.fixture
def package(tmp_path: Path) -> Path:
    path = tmp_path / "pkg.zip"
    path.write_bytes(mapping_package_zip())
    return path


def test_generate_workbook_offline(package: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out, analysis = tmp_path / "out" / "spec.xlsx", tmp_path / "out" / "analysis.json"
    assert main(["generate", str(package), "--out", str(out), "--json", str(analysis), "--no-llm"]) == 0
    wb = load_workbook(out)
    assert {"Revisions", "Translation objects"} <= set(wb.sheetnames)
    data = json.loads(analysis.read_text())
    assert data["chains"] and data["mappings"]
    printed = capsys.readouterr().out
    assert "Workbook:" in printed and "End-to-end lineage rows" in printed


def test_extract_to_json(package: Path, tmp_path: Path) -> None:
    out = tmp_path / "a.json"
    assert main(["extract", str(package), "--out", str(out)]) == 0
    assert json.loads(out.read_text())["translation_objects"][0]["name"] == "SAP_ProductCategory_MARC"


def test_errors_exit_non_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["generate", str(tmp_path / "missing.zip"), "--out", str(tmp_path / "x.xlsx")]) == 1
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    assert main(["generate", str(bad), "--out", str(tmp_path / "x.xlsx"), "--no-llm"]) == 1
    assert "not a valid ZIP" in capsys.readouterr().err
