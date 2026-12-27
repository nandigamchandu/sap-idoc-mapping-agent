from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.cli import main
from tests.package_builder import DEP_PKG, PKG, dependency_package_files, standard_package_files, write_zip

pytestmark = pytest.mark.e2e


def test_errors_exit_non_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["generate", str(tmp_path / "missing.zip"), "--out", str(tmp_path / "x.xlsx")]) == 1
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    assert main(["generate", str(bad), "--out", str(tmp_path / "x.xlsx"), "--no-llm"]) == 1
    assert "not a valid ZIP" in capsys.readouterr().err


def test_extract_accepts_several_archives(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main_zip = write_zip(tmp_path / "main.zip", standard_package_files())
    dep_zip = write_zip(tmp_path / "dep.zip", dependency_package_files())
    out = tmp_path / "analysis.json"
    assert main(["extract", str(main_zip), str(dep_zip), "--out", str(out)]) == 0
    assert set(json.loads(out.read_text())["package_name"].split(", ")) == {PKG, DEP_PKG}
    assert main(["extract", str(main_zip), str(tmp_path / "missing.zip")]) == 1
