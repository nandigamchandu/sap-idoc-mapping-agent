"""The eval answer key and grader, on synthetic workbooks (no customer data)."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook

from evals.answer_key import (
    CONSTANT,
    GENERATED,
    MAPPED,
    NOT_MAPPED,
    TRANSLATION,
    UNSPECIFIED,
    apply_corrections,
    norm,
    read_answer_key,
)
from evals.grader import classify_agent, grade, read_agent_workbook, summarize

# Expected workbook: column 1 = label, 3/4 = IDoc segment/field, 5 = rule, 6 = target field, 7 = position.
LAYOUT = {
    "field": 6,
    "position": 7,
    "rule": 5,
    "idoc_segment": 3,
    "idoc_field": 4,
    "data_starts_after": "Data",
    "field_aliases": {"TYPO_FLD": "REAL_FLD"},
}


def _expected(tmp_path: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Spec"
    rows = [
        ["Title"],
        ["Control"],
        ["Ignored", None, None, None, 'Hard Code to "X"'],  # before "Data": not a target field
        ["Data"],
        ["REC"],  # record heading
        ["Record Id", None, None, None, "Hardcode", "record-id", 0, None],
        ["Action", None, None, None, 'Hard Code to "N"', "ACTION", 1],
        ["Date", None, None, None, "Initilize", "REC_DATE", 2],
        [None, None, "SEG1", "EXTRA", "Required for QTY"],  # adds a source to the next field
        ["Qty", None, "SEG1", "QTY", "If unit = EA then quantity", "QTY", 3],
        ["Unit", None, "SEG2", "UNIT", 'Use translation object "UOM"', "UNIT", 4],
        ["Flag", None, None, None, "No Mapping", "FLAG", 5],
        ["Typo", None, None, None, "No Mapping", "TYPO_FLD", 6],
        ["Unclear", None, None, None, "Ask the business", "NOTE", 7],
    ]
    for r in rows:
        ws.append(r)
    path = tmp_path / "expected.xlsx"
    wb.save(path)
    return path


def _agent(tmp_path: Path, rows: list[tuple[str, str, str, str, str]], decisions: list[str]) -> Path:
    """Agent workbook: mapping sheet (data from row 6) and a Review sheet in the same order."""
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "SRC to TGT"
    for _ in range(5):
        ws.append([])
    for (record, name, logic, segment, field), _decision in zip(rows, decisions, strict=True):
        position = len([r for r in ws.iter_rows(min_row=6) if r[9].value]) if ws.max_row >= 6 else 0
        ws.append([segment, field, None, None, None, None, None, logic, record, name, f"Position {position}"])
    review = wb.create_sheet("Review")
    review.append(["Row", "Target field", "Occurrence", "Decision", "Decided by"])
    for i, ((record, name, *_), decision) in enumerate(zip(rows, decisions, strict=True), 1):
        review.append([f"r{i}", f"{record}/{name}", None, decision, "code"])
    path = tmp_path / "agent.xlsx"
    wb.save(path)
    return path


def test_answer_key_reads_categories_sources_and_aliases(tmp_path: Path) -> None:
    key = {e.field: e for e in read_answer_key(_expected(tmp_path), "Spec", LAYOUT)}
    assert list(key) == ["record-id", "ACTION", "REC_DATE", "QTY", "UNIT", "FLAG", "REAL_FLD", "NOTE"]
    assert key["ACTION"].category == CONSTANT and key["ACTION"].constant_value == "N"
    assert key["REC_DATE"].category == GENERATED
    assert key["QTY"].category == MAPPED
    assert key["QTY"].idoc_sources == {("SEG1", "QTY"), ("SEG1", "EXTRA")}  # "Required for" row joined
    assert key["UNIT"].category == TRANSLATION and key["UNIT"].translation_object == "UOM"
    assert key["FLAG"].category == NOT_MAPPED and key["REAL_FLD"].category == NOT_MAPPED
    assert key["NOTE"].category == UNSPECIFIED  # a rule the grader cannot judge is not scored
    assert {e.record for e in key.values()} == {"REC"}
    assert key["QTY"].position == 3


def test_names_compare_without_case_punctuation_or_occurrence() -> None:
    assert norm("record-id") == norm("RECORD_ID") == "RECORDID"
    assert norm("SKUA (2 of 3)") == "SKUA"
    assert norm("SKUA (SOME_CODE)") == "SKUA"


@pytest.mark.parametrize(
    ("logic", "category"),
    [
        ("Not mapped", NOT_MAPPED),
        ("Constant 'N', only when x is not null", CONSTANT),
        ("Current date/time in pattern 'MMddyyyy'", GENERATED),
        ("E1MARAM/RAUBE translated with object 'TEMP'", TRANSLATION),
        ("Direct copy, only when a = b", MAPPED),
        ("Output 'x' of service a.b:c", MAPPED),
    ],
)
def test_agent_logic_categories(logic: str, category: str) -> None:
    assert classify_agent(logic) == category


def test_grading_separates_right_flagged_and_wrong_accepted(tmp_path: Path) -> None:
    key = read_answer_key(_expected(tmp_path), "Spec", LAYOUT)
    agent = read_agent_workbook(
        _agent(
            tmp_path,
            [
                ("REC", "RECORD_ID", "Constant 'REC'", "", ""),
                ("REC", "ACTION", "Constant 'Y'", "", ""),  # wrong value, accepted
                ("REC", "REC_DATE", "Current date/time in pattern 'MMddyyyy'", "", ""),
                ("REC", "QTY", "Direct copy, only when unit = 'EA'", "SEG1", "QTY"),
                ("REC", "UNIT", "Output 'x' of service missing:svc", "", ""),  # wrong, but flagged
                ("REC", "FLAG", "Not mapped", "", ""),
                ("REC", "REAL_FLD", "Not mapped", "", ""),
            ],
            [
                "accept code",
                "accept code",
                "accept code",
                "accept code",
                "missing dependency",
                "not mapped",
                "not mapped",
            ],
        )
    )
    verdicts = {r.field: r.verdict for r in grade(key, agent)}
    assert verdicts == {
        "record-id": "correct",
        "ACTION": "wrong_accepted",
        "REC_DATE": "correct",
        "QTY": "correct",
        "UNIT": "wrong_flagged",
        "FLAG": "correct",
        "REAL_FLD": "correct",
        "NOTE": "not_scored",
    }
    summary = summarize(grade(key, agent))
    assert summary["scored_fields"] == 7 and summary["not_scored"] == 1
    assert summary["wrong_accepted_pct"] == round(100 / 7, 1)
    assert summary["precision_of_accepted_pct"] == round(500 / 6, 1)  # 5 of 6 accepted rows are right


def test_a_field_the_agent_did_not_write_is_missing(tmp_path: Path) -> None:
    key = read_answer_key(_expected(tmp_path), "Spec", LAYOUT)
    agent = read_agent_workbook(_agent(tmp_path, [("REC", "FLAG", "Not mapped", "", "")], ["not mapped"]))
    verdicts = {r.field: r.verdict for r in grade(key, agent)}
    assert verdicts["FLAG"] == "correct" and verdicts["QTY"] == "missing"


def test_corrections_are_applied_and_reported(tmp_path: Path) -> None:
    key = read_answer_key(_expected(tmp_path), "Spec", LAYOUT)
    notes = apply_corrections(
        key,
        [
            {"record": "REC", "field": "UNIT", "category": "not_mapped", "reason": "flow never writes UNIT"},
            {"record": "REC", "field": "NOPE", "category": "not_mapped"},
        ],
    )
    assert next(e for e in key if e.field == "UNIT").category == NOT_MAPPED
    assert notes[0].startswith(
        "REC/UNIT: category 'translation' -> 'not_mapped'. Reason: flow never writes UNIT"
    )
    assert notes[1].startswith("NOT APPLIED")


def test_a_case_can_be_given_on_the_command_line(tmp_path: Path) -> None:
    from evals.run_evals import case_from_args, main

    zips = [tmp_path / "a.zip", tmp_path / "b.zip"]
    for z in zips:
        z.write_bytes(b"PK")
    expected = _expected(tmp_path)
    argv = ["--inputs", *map(str, zips), "--integration", "4", "--expected", str(expected), "--sheet", "Spec"]

    import argparse

    args = argparse.Namespace(
        inputs=zips,
        integration="4",
        expected=expected,
        sheet="Spec",
        layout="jhpz",
        data_starts_after="Fields",
        name="cli_case",
    )
    case = case_from_args(args)
    assert case["name"] == "cli_case" and case["integration"] == "4"
    assert case["inputs"] == [str(z.resolve()) for z in zips]
    assert case["expected"]["layout"]["field"] == 16
    assert case["expected"]["layout"]["data_starts_after"] == "Fields"

    with pytest.raises(SystemExit, match="--sheet"):
        main(argv[:-2])
    with pytest.raises(SystemExit, match="Not found"):
        main(["--inputs", str(tmp_path / "none.zip"), *argv[3:]])
