"""Grade a workbook written by the agent against an answer key.

Per expected field the grader finds the agent's row for the same record and field, puts the
agent's rule into the same categories as the answer key, and compares category, translation
object, constant value, IDoc sources and position. The agent's decision (from the Review sheet)
then says whether a wrong row was accepted (wrong and confident: the costly case) or left for a
person (caught).
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import asdict, dataclass
from dataclasses import field as dc_field
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from evals.answer_key import (
    CONSTANT,
    GENERATED,
    MAPPED,
    NOT_MAPPED,
    TRANSLATION,
    UNSPECIFIED,
    ExpectedField,
    norm,
)

# Layout of the agent's template (app/agent/workbook.py): data from row 6.
_FIRST_ROW = 6
_COL_SRC_SEGMENT, _COL_SRC_FIELD, _COL_LOGIC, _COL_RECORD, _COL_FIELD, _COL_POSITION = 1, 2, 8, 9, 10, 11
_NOT_MAPPING_SHEETS = {"version control", "review", "translation objects", "sample data,xsd"}
# Decisions in the Review sheet that leave the row to a person.
_FLAGGED = {"needs review", "missing dependency"}

_CONST = re.compile(r"^constant\s+'(.*?)'", re.I | re.S)
_TRANSLATION = re.compile(r"(?:object|translation)\s+'([^']+)'", re.I)
_POSITION = re.compile(r"position\s+(\d+)", re.I)
_CONDITIONAL = re.compile(r"\b(?:if|when|unless)\b", re.I)

# What the analysts' wording asks for, and what the agent's rule must then say.
_OPERATIONS = [
    (re.compile(r"^direct (?:mapping|copy)", re.I), re.compile(r"^direct copy", re.I)),
    (re.compile(r"\btrim", re.I), re.compile(r"trim|without leading", re.I)),
    (re.compile(r"\bfirst \w+ char", re.I), re.compile(r"position|first|substring", re.I)),
    (re.compile(r"\bTMF value", re.I), re.compile(r"TMF value", re.I)),
]


@dataclass
class AgentRow:
    sheet: str
    record: str
    field: str
    logic: str
    position: int | None
    idoc_sources: set[tuple[str, str]]
    decision: str = ""
    decided_by: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return (norm(self.record), norm(self.field))


@dataclass
class RowResult:
    record: str
    field: str
    expected_category: str
    agent_category: str | None
    verdict: str  # correct | wrong_accepted | wrong_flagged | correct_flagged | missing | not_scored
    checks: dict[str, bool | None] = dc_field(default_factory=dict)
    expected_rule: str = ""
    agent_logic: str = ""
    decision: str = ""
    decided_by: str = ""
    note: str = ""


def classify_agent(logic: str) -> str:
    """The rule category of the agent's logic text, in the answer key's terms."""
    text = logic.strip()
    low = text.lower()
    if not text:
        return UNSPECIFIED
    if low.startswith(("not mapped", "no mapping")):
        return NOT_MAPPED
    if "translat" in low and _TRANSLATION.search(text):
        return TRANSLATION
    if _CONST.match(text):
        return CONSTANT
    if low.startswith(("current date", "current time", "generated", "a new ")) or "date/time" in low:
        return GENERATED
    return MAPPED


def read_agent_workbook(path: Path) -> list[AgentRow]:
    wb = load_workbook(path, read_only=True, data_only=True)
    rows: list[AgentRow] = []
    for ws in wb.worksheets:
        if ws.title.strip().lower() in _NOT_MAPPING_SHEETS:
            continue
        for values in ws.iter_rows(min_row=_FIRST_ROW, values_only=True):
            cells = list(values) + [None] * 16
            name = str(cells[_COL_FIELD - 1] or "").strip()
            if not name:
                continue
            segments = str(cells[_COL_SRC_SEGMENT - 1] or "").splitlines()
            fields = str(cells[_COL_SRC_FIELD - 1] or "").splitlines()
            position = _POSITION.search(str(cells[_COL_POSITION - 1] or ""))
            rows.append(
                AgentRow(
                    sheet=ws.title,
                    record=str(cells[_COL_RECORD - 1] or "").strip(),
                    field=name,
                    logic=str(cells[_COL_LOGIC - 1] or ""),
                    position=int(position.group(1)) if position else None,
                    idoc_sources={
                        (s.strip().rsplit("/", 1)[-1].upper(), f.strip().upper())  # own segment
                        for s, f in zip(segments, fields, strict=False)
                        if s.strip() and f.strip()
                    },
                )
            )
    # Decisions: the Review sheet lists rows in the same order, as "<record>/<field>".
    if "Review" in wb.sheetnames:
        decisions: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for values in wb["Review"].iter_rows(min_row=2, values_only=True):
            if values and values[1]:
                record, _, name = str(values[1]).strip().rpartition("/")
                decisions[f"{norm(record)}/{norm(name)}"].append((str(values[3] or ""), str(values[4] or "")))
        seen: dict[str, int] = defaultdict(int)
        for row in rows:
            k = f"{norm(row.record)}/{norm(row.field)}"
            if seen[k] < len(decisions.get(k, [])):
                row.decision, row.decided_by = decisions[k][seen[k]]
            seen[k] += 1
    return rows


def _same_text(a: str | None, b: str | None) -> bool:
    return (a or "").strip().casefold() == (b or "").strip().casefold()


def _compare(exp: ExpectedField, got: AgentRow) -> dict[str, bool | None]:
    category = classify_agent(got.logic)
    checks: dict[str, bool | None] = {"category": category == exp.category}
    # A translation object named in the agent's text counts even if the category differs.
    if exp.category == TRANSLATION:
        match = _TRANSLATION.search(got.logic)
        checks["translation_object"] = bool(match and _same_text(match.group(1), exp.translation_object))
        checks["category"] = checks["category"] or checks["translation_object"]
    if exp.category == CONSTANT and exp.constant_value is not None:
        match = _CONST.match(got.logic.strip())
        checks["constant_value"] = bool(match and match.group(1).strip() == exp.constant_value.strip())
    if exp.idoc_sources and exp.category in (MAPPED, TRANSLATION):
        checks["idoc_source"] = bool(exp.idoc_sources & got.idoc_sources) if got.idoc_sources else False
    if exp.category == MAPPED and _CONDITIONAL.search(exp.rule_text):
        checks["condition"] = bool(_CONDITIONAL.search(got.logic))
    for wording, shown in _OPERATIONS:
        if exp.category == MAPPED and wording.search(exp.rule_text):
            checks["operation"] = bool(shown.search(got.logic))
    if exp.position is not None and got.position is not None:
        checks["position"] = exp.position == got.position
    return checks


def _correct(checks: dict[str, bool | None]) -> bool:
    # Position is reported but not part of correctness: positions come from the flat file schema.
    return all(v for k, v in checks.items() if k != "position" and v is not None)


def grade(expected: list[ExpectedField], agent: list[AgentRow]) -> list[RowResult]:
    by_key: dict[tuple[str, str], list[AgentRow]] = defaultdict(list)
    by_field: dict[str, list[AgentRow]] = defaultdict(list)
    for row in agent:
        by_key[row.key].append(row)
        by_field[norm(row.field)].append(row)
    used: set[int] = set()
    results: list[RowResult] = []
    for exp in expected:
        note = ""
        candidates = [r for r in by_key.get(exp.key, []) if id(r) not in used]
        if not candidates:
            candidates = [r for r in by_field.get(norm(exp.field), []) if id(r) not in used]
            note = "matched on field name only (records differ)" if candidates else ""
        if exp.category == UNSPECIFIED:
            results.append(
                RowResult(
                    exp.record, exp.field, exp.category, None, "not_scored", expected_rule=exp.rule_text
                )
            )
            continue
        if not candidates:
            results.append(
                RowResult(
                    exp.record,
                    exp.field,
                    exp.category,
                    None,
                    "missing",
                    expected_rule=exp.rule_text,
                    note="no row for this target field in the agent's workbook",
                )
            )
            continue
        # Repeated fields (e.g. several attribute blocks): take the first candidate that fits.
        scored = [(r, _compare(exp, r)) for r in candidates]
        got, checks = next(((r, c) for r, c in scored if _correct(c)), scored[0])
        used.add(id(got))
        flagged = got.decision.strip().lower() in _FLAGGED
        ok = _correct(checks)
        verdict = (
            ("correct_flagged" if flagged else "correct")
            if ok
            else ("wrong_flagged" if flagged else "wrong_accepted")
        )
        results.append(
            RowResult(
                exp.record,
                exp.field,
                exp.category,
                classify_agent(got.logic),
                verdict,
                checks,
                exp.rule_text,
                got.logic,
                got.decision,
                got.decided_by,
                note,
            )
        )
    return results


def summarize(results: list[RowResult]) -> dict[str, Any]:
    scored = [r for r in results if r.verdict != "not_scored"]
    count: dict[str, int] = defaultdict(int)
    for r in scored:
        count[r.verdict] += 1
    total = len(scored)
    decided = count["correct"] + count["wrong_accepted"]

    def pct(n: int, d: int) -> float | None:
        return round(100.0 * n / d, 1) if d else None

    by_category: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in scored:
        by_category[r.expected_category]["total"] += 1
        by_category[r.expected_category]["correct"] += r.verdict in ("correct", "correct_flagged")
    positions = [r.checks.get("position") for r in scored if r.checks.get("position") is not None]
    return {
        "scored_fields": total,
        "not_scored": len(results) - total,
        "verdicts": dict(count),
        # Right answer, whether or not the agent was sure.
        "accuracy_pct": pct(count["correct"] + count["correct_flagged"], total),
        # Of the rows the agent accepted without a person, how many are right.
        "precision_of_accepted_pct": pct(count["correct"], decided),
        # Wrong rows that went out as if they were checked: the costly case.
        "wrong_accepted_pct": pct(count["wrong_accepted"], total),
        # Rows the agent decided itself (not left for review).
        "coverage_pct": pct(decided, total),
        "missing_rows": count["missing"],
        "position_match_pct": pct(sum(1 for p in positions if p), len(positions)),
        "by_category": {k: dict(v) for k, v in sorted(by_category.items())},
    }


def results_as_dicts(results: list[RowResult]) -> list[dict[str, Any]]:
    return [asdict(r) for r in results]
