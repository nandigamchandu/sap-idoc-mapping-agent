from __future__ import annotations

from pathlib import Path

import pytest

from app.cli import main

pytestmark = pytest.mark.e2e


def test_errors_exit_non_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["generate", str(tmp_path / "missing.zip"), "--out", str(tmp_path / "x.xlsx")]) == 1
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    assert main(["generate", str(bad), "--out", str(tmp_path / "x.xlsx"), "--no-llm"]) == 1
    assert "not a valid ZIP" in capsys.readouterr().err
