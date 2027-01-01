"""Write the mapping specification into a copy of the mapping template.

The template's mapping sheet is recognised by its headings, so a renamed sheet still works. Its
layout and styles are kept; one sheet is written per target document. A Review sheet records
every decision with its reason and evidence, so the mapping sheet itself stays as designed.
"""

from __future__ import annotations

import re
from collections import defaultdict
from copy import copy
from dataclasses import replace
from datetime import date
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.worksheet import Worksheet

from app.agent.decisions import OPEN_OUTCOMES, Outcome, SavedDecision
from app.agent.integrations import Integration
from app.agent.rows import Candidate, EvidenceBook, FieldInfo, Row, segment_path
from app.core.exceptions import AppError
from app.core.files import replace_file
from app.models.mapping import MappingType

HEADING_ROW, FIRST_ROW, LAST_COLUMN = 4, 6, 15
_HEADINGS = {2: "Field Name", 4: "Repeating/ Array", 10: "Field Name", 12: "Repeating/ Array"}
_LOGIC_COLUMN, _LOGIC_HEADING = 8, "Transformation Logic"
_MIDDLEWARE_COLUMN = LAST_COLUMN + 1
_LONG_CONDITION = 60  # characters; shorter ones read better repeated
ENVELOPE = "Header and Trailer"
_REVIEW = PatternFill(fill_type="solid", fgColor="FFFFEB9C")
_OBJECT = re.compile(r"translated with object '([^']+)'")
# "A/B (from A/B)" -> "A/B"; "tmp (from A/B)" -> "A/B"; "tmp (= output 'o' of service s)" -> "output ..."
_SAME_ORIGIN = re.compile(r"(?<![\w/@*])([\w@*./]+) \(from \1\)")
_VARIABLE_ORIGIN = re.compile(r"(?<![\w/@*.])([\w@*]+) \(from ([^()]+)\)")
_VARIABLE_OUTPUT = re.compile(r"(?<![\w/@*.])[\w@*]+ \(= (output '[^']*' of service [^()]*)\)")
# "A/B (= output 'A/B' of service s)" -> "A/B"
_OWN_OUTPUT = re.compile(r"(?<![\w/@*.])([\w@*./]+) \(= output '\1' of service [\w.]+:\w+\)")
_HAS_ENTRIES = re.compile(
    r"(?<![\w/@*.])[\w@*]+ \(= number of entries in (?:output ')?([\w@*./]+)(?:' of service [\w.]+:\w+)?\)"
    r" (?:not in \('0'\)|!= '?0'?(?![\w.])|> '?0'?(?![\w.]))"
)
_SERVICE_OUTPUT = re.compile(r"[Oo]utput '(.+?)' of service [\w.]+:(\w+)(?: \(output inferred\))?")
# "'o' returned by s for x is not null" -> "there is a 'o' from s (x)": "x is not null" would mislead
_RESULT_GIVEN = re.compile(r"'([^']+)' returned by (\w+) for ((?:'[^']*'|[^';()])+?) is not null")
# "flag (set when a or b) is not null" -> "(a or b)"
_FLAG_SET = re.compile(r"[\w@*]+ \(set when ([^()]+)\) is not null")
_FLAG_UNSET = re.compile(r"[\w@*]+ \(set when ([^()]+)\) is null")
_LAST_CASE = re.compile(
    r"; ('[^']*') when none of the preceding conditions hold(?: \([^()]*\))?(?=$|\]|, only when)"
)


class TemplateError(AppError):
    code = "template_mismatch"
    status_code = 422


def find_mapping_sheet(sheets: list[Worksheet]) -> Worksheet:
    for ws in sheets:
        headings = all(str(ws.cell(HEADING_ROW, c).value or "").strip() == t for c, t in _HEADINGS.items())
        if headings and str(ws.cell(3, _LOGIC_COLUMN).value or "").strip() == _LOGIC_HEADING:
            return ws
    raise TemplateError("The template has no sheet with the expected mapping headings in rows 3 and 4")


# webMethods loop syntax: "list[$iteration-1]/field" and "$iteration = '1'".
# $iteration counts from 1 and list indices from 0, so "-1" is the entry being processed.
_LOOP_ENTRY = re.compile(r"([\w.:]+)\[\$iteration(\s*-\s*1)?\](?:\[\])?/([\w@*]+(?:/[\w@*]+)*)")
_FIRST_PASS = re.compile(r"\$iteration = '1'")


def _entry(match: re.Match[str]) -> str:
    which = "current" if match[2] else "next"
    return f"{match[3]} of the {which} {match[1]} entry"


def readable(text: str) -> str:
    """Flow condition syntax in plain words."""
    text = re.sub(r"%([^%]+)%", r"\1", text)
    text = _LOOP_ENTRY.sub(_entry, text)
    text = _FIRST_PASS.sub("this is the first pass of the loop", text)
    text = text.replace("[]", "").replace(" (= no value)", "")
    text = re.sub(r"\s*\|\|\s*", " or ", text)
    text = re.sub(r"\s*(?:&&| AND )\s*", " and ", text)
    text = re.sub(r"\s*(?:==|L_EQUALS)\s*", " = ", text)
    text = _SAME_ORIGIN.sub(r"\1", text)
    text = _VARIABLE_OUTPUT.sub(r"\1", text)  # first: it takes the name off a reused variable
    origins: dict[str, set[str]] = defaultdict(set)
    for name, origin in _VARIABLE_ORIGIN.findall(text):
        origins[name].add(origin)
    for name, found in origins.items():
        # A variable reused for a second value keeps its name: one source would be wrong for it.
        if len(found) != 1 or re.search(rf"(?<![\w/@*.]){re.escape(name)} \(= ", text):
            continue
        origin = next(iter(found))
        # Every use of the variable gets the same name, so one field never reads as two.
        use = rf"(?<![\w/@*.'\"]){re.escape(name)}(?: \(from {re.escape(origin)}\))?(?![\w/'\"])"
        text = re.sub(use, lambda _, shown=origin: shown, text)  # type: ignore[misc]
    text = _OWN_OUTPUT.sub(r"\1", text)
    text = _HAS_ENTRIES.sub(r"\1 has entries", text)
    text = _SERVICE_OUTPUT.sub(r"'\1' returned by \2", text)
    text = _RESULT_GIVEN.sub(r"there is a '\1' from \2 (\3)", text)
    text = _FLAG_SET.sub(r"(\1)", text)
    text = _FLAG_UNSET.sub(r"not (\1)", text)
    text = _LAST_CASE.sub(r"; otherwise \1", text)
    return text.replace("no branch label matched", "otherwise").strip()


def rule_text(c: Candidate) -> str:
    if c.kind in (MappingType.CONSTANT, MappingType.CONDITIONAL) and c.constant is not None:
        rule = f"Constant '{c.constant}'" if c.constant else "Empty value"
        if c.constant != c.constant.rstrip():
            rule += " (ends in a space)"
    elif c.kind in (MappingType.DIRECT, MappingType.CONDITIONAL) and "/" in c.logic and " " not in c.logic:
        rule = "Direct copy"
    else:
        rule = readable(c.logic)
        if rule.startswith("[") and rule.endswith("]") and rule.count("[") == 1:
            rule = rule[1:-1]
        rule = rule[:1].upper() + rule[1:]
    condition = readable(c.condition)
    if not condition:
        return rule
    return f"{rule}, otherwise" if condition == "otherwise" else f"{rule}, only when {condition}"


def _with_fallback(candidates: list[Candidate]) -> str | None:
    """One sentence for "convert the value; if that gives nothing, pass it on unchanged"."""
    if len(candidates) != 2:
        return None
    for plain, converted in (candidates, candidates[::-1]):
        empty = plain.condition
        if (
            empty.endswith(" is null")
            and converted.condition == f"{empty.removesuffix(' null')} not null"
            and f"(= {converted.logic})" in empty
            and " " not in plain.logic
        ):
            rule = readable(converted.logic)
            return f"{rule[:1].upper()}{rule[1:]}; {plain.logic} unchanged when that gives no value"
    return None


def logic_cell(row: Row, decision: SavedDecision | None) -> str:
    rules = _with_fallback(row.candidates) or "\n".join(rule_text(c) for c in row.candidates)
    if decision is None:
        return f"{rules}\nNot decided".strip()
    if decision.outcome is Outcome.CORRECT:
        condition = readable(decision.condition)
        return decision.logic + (f", only when {condition}" if condition else "")
    if decision.outcome is Outcome.NOT_MAPPED:
        return "Not mapped"
    if decision.outcome is Outcome.MISSING_DEPENDENCY:
        return f"{rules}\nNot in the upload: {', '.join(row.missing_services)}".strip()
    if decision.outcome is Outcome.NEEDS_REVIEW:
        return f"{rules or 'Not mapped'}\nTo review: {readable(decision.reason)}"
    return rules


def _state_once(rows: list[Row], decisions: dict[str, SavedDecision]) -> list[tuple[Row, str]]:
    """A condition every filled field of a record shares is said once, on the record's first such row.

    Returns each row (with that condition taken out) and the sentence to add under its rule.
    """
    groups: dict[tuple[str, str], list[int]] = defaultdict(list)
    for n, row in enumerate(rows):
        decision = decisions.get(row.id)
        filled = any(not c.from_schema for c in row.candidates)
        if filled and not (decision and decision.outcome in (Outcome.CORRECT, Outcome.NOT_MAPPED)):
            groups[(row.target.record, row.occurrence)].append(n)
    result = [(row, "") for row in rows]
    for members in groups.values():
        candidates = [c for n in members for c in rows[n].candidates]
        shared = [
            part
            for part in candidates[0].condition.split(" AND ")
            if part and all(part in c.condition.split(" AND ") for c in candidates)
        ]
        if len(members) < 3 or not shared:
            continue
        for n in members:
            trimmed = [
                replace(c, condition=" AND ".join(p for p in c.condition.split(" AND ") if p not in shared))
                for c in rows[n].candidates
            ]
            result[n] = (replace(rows[n], candidates=trimmed), "")
        first = result[members[0]][0]
        note = f"This record is written only when {readable(' AND '.join(shared))}"
        # The fields that condition reads belong to the row that states it.
        stated = replace(first.candidates[0], used=rows[members[0]].candidates[0].used)
        result[members[0]] = (replace(first, candidates=[stated, *first.candidates[1:]]), note)
    return _refer_back(result)


def _refer_back(rows: list[tuple[Row, str]]) -> list[tuple[Row, str]]:
    """A long condition repeated within a record is written once; later rows point to that field."""
    first: dict[tuple[str, str, str], str] = {}
    result = []
    for row, note in rows:
        conditions = {c.condition for c in row.candidates}
        condition = next(iter(conditions)) if len(conditions) == 1 else ""
        if len(readable(condition)) > _LONG_CONDITION:
            key = (row.target.record, row.occurrence, condition)
            if key in first:
                row = replace(row, candidates=[replace(c, condition="") for c in row.candidates])
                note = f"Same condition as {first[key]}"
            else:
                first[key] = f"{segment_path(row.target)} {row.target.name}".strip()
        result.append((row, note))
    return result


def _sources(row: Row, decision: SavedDecision | None) -> list[FieldInfo]:
    known = {f"{s.record}/{s.name}".strip("/"): s for c in row.candidates for s in c.sources}
    if decision and decision.outcome is Outcome.CORRECT:
        found = []
        for name in decision.sources:
            record, _, field_name = name.rpartition("/")
            found.append(known.get(name) or FieldInfo(record=record, name=field_name, path=name))
        return found
    if decision and decision.outcome is Outcome.NOT_MAPPED:
        return []
    return list({s.path: s for c in row.candidates for s in c.sources}.values())


def _read_by_conditions(row: Row, shown: str) -> list[FieldInfo]:
    """Source fields the written rule mentions without copying them, marked as such."""
    found = {s.path: s for c in row.candidates for s in c.used}
    return [
        replace(s, name=f"{s.name} (used in condition)")
        for s in found.values()
        if f"{s.record}/{s.name}" in shown
    ]


def _clean(value: str) -> str | None:
    return ILLEGAL_CHARACTERS_RE.sub("", value)[:32000] or None


def _sheet_title(name: str, taken: list[str]) -> str:
    base = re.sub(r"[\[\]:*?/\\]", "_", name)[:31] or "Mapping"
    title, n = base, 2
    while title in taken:
        suffix = f"_{n}"
        title, n = base[: 31 - len(suffix)] + suffix, n + 1
    return title


def write_workbook(
    template: Path,
    output: Path,
    integration: Integration,
    rows: list[Row],
    decisions: dict[str, SavedDecision],
    evidence: EvidenceBook,
) -> None:
    if not template.is_file():
        raise TemplateError(f"Excel template not found: {template}")
    if output.resolve() == template.resolve():
        raise TemplateError("The output must not overwrite the template")
    wb = load_workbook(template)
    first = find_mapping_sheet(wb.worksheets)
    by_target: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        by_target[row.target_document if row.part == "main" else ENVELOPE].append(row)
    sheets = [first]
    for _ in list(by_target)[1:]:
        sheets.append(wb.copy_worksheet(first))
    for ws, (target, content) in zip(sheets, by_target.items(), strict=False):
        short = target.rsplit(":", 1)[-1]
        title = short if target == ENVELOPE else f"{integration.source} to {short}"
        ws.title = _sheet_title(title, [s.title for s in wb if s is not ws])
        _write_mapping(ws, integration.source, short, content, decisions)
    _write_versions(wb.worksheets, integration)
    _write_review(wb.create_sheet("Review"), rows, decisions, evidence)
    objects: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        for name in dict.fromkeys(o for c in row.candidates for o in _OBJECT.findall(c.logic)):
            objects[name].append(f"{row.target.record}/{row.target.name}".strip("/"))
    if objects:
        ws = wb.create_sheet("Translation Objects")
        _table(
            ws,
            ["Object", "Used for", "Values"],
            [[n, ", ".join(used), "Kept outside the flows"] for n, used in objects.items()],
            [34, 60, 44],
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(".tmp.xlsx")
    wb.save(tmp)
    replace_file(tmp, output)


def _write_mapping(
    ws: Worksheet, source: str, target: str, rows: list[Row], decisions: dict[str, SavedDecision]
) -> None:
    ws["A1"], ws["I1"] = f"Direction : {source} → webMethods", f"Direction : webMethods → {target}"
    ws["H1"] = "MiddleWare - webMethods"
    ws["A2"], ws["I2"] = source, target
    styles = [copy(ws.cell(FIRST_ROW, c)._style) for c in range(1, LAST_COLUMN + 1)]
    for r in range(FIRST_ROW, ws.max_row + 1):
        for c in range(1, LAST_COLUMN + 1):
            ws.cell(r, c).value = None
    _middleware_heading(ws)
    for n, (row, note) in enumerate(_state_once(rows, decisions), FIRST_ROW):
        decision = decisions.get(row.id)
        logic = logic_cell(row, decision)
        if note:
            logic = f"{logic}\n{note}"
        found = _sources(row, decision)
        if not (decision and decision.outcome in (Outcome.CORRECT, Outcome.NOT_MAPPED)):
            found = [*found, *_read_by_conditions(row, logic)]
        record = segment_path(row.target) + (f" ({row.occurrence})" if row.occurrence else "")
        values = [
            "\n".join(segment_path(s) for s in found),
            *("\n".join(getattr(s, a) for s in found) for a in _ATTRIBUTES[1:]),
            logic,
            record,
            *(getattr(row.target, a) for a in _ATTRIBUTES[1:]),
        ]
        for c, value in enumerate(values, 1):
            cell = ws.cell(n, c)
            cell._style = copy(styles[c - 1])
            cell.value = _clean(value) if value.strip() else None
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        through = ws.cell(n, _MIDDLEWARE_COLUMN)
        through._style = copy(styles[_LOGIC_COLUMN - 1])
        through.value = _clean("\n".join(dict.fromkeys(v for c in row.candidates for v in c.via)))
        through.alignment = Alignment(wrap_text=True, vertical="top")
        if decision is None or decision.outcome in OPEN_OUTCOMES:
            ws.cell(n, _LOGIC_COLUMN).fill = _REVIEW
    ws.column_dimensions["H"].width = max(ws.column_dimensions["H"].width or 0, 70)
    for column in "BJ":
        ws.column_dimensions[column].width = max(ws.column_dimensions[column].width or 0, 26)
    ws.freeze_panes = ws.cell(FIRST_ROW, 1)


def _middleware_heading(ws: Worksheet) -> None:
    """A column after the template's own, so the template's layout stays as it is."""
    heading = ws.cell(HEADING_ROW, _MIDDLEWARE_COLUMN, "Middleware (webMethods) field")
    heading._style = copy(ws.cell(HEADING_ROW, _LOGIC_COLUMN)._style)
    heading.alignment = Alignment(wrap_text=True, vertical="top")
    ws.column_dimensions[heading.column_letter].width = 60


_ATTRIBUTES = ("record", "name", "description", "repeating", "type", "length", "mandatory")


def _write_versions(sheets: list[Worksheet], integration: Integration) -> None:
    for ws in sheets:
        if str(ws["C1"].value or "").strip() == "Version History":
            for column, value in {
                "A": 1,
                "B": date.today().isoformat(),
                "C": "1.0",
                "D": f"Generated from the webMethods flows: {integration.name}",
                "E": "Mapping agent",
            }.items():
                ws[f"{column}2"] = value
            return


def _write_review(
    ws: Worksheet, rows: list[Row], decisions: dict[str, SavedDecision], evidence: EvidenceBook
) -> None:
    body = []
    for row in rows:
        d = decisions.get(row.id)
        cited = d.evidence if d and d.evidence else [e for c in row.candidates for e in c.evidence]
        steps = list(dict.fromkeys(cited))
        files = [
            f"{evidence.items[e].source_file} ({(evidence.items[e].location or '').split(':')[0]})"
            for e in steps[:6]
            if e in evidence.items
        ]
        if len(steps) > 6:
            files.append(f"+{len(steps) - 6} more steps")
        notes = [*row.flags, *(n for c in row.candidates for n in c.notes)]
        body.append(
            [
                row.id,
                f"{segment_path(row.target)}/{row.target.name}".strip("/"),
                row.occurrence,
                d.outcome.value.replace("_", " ") if d else "not decided",
                d.decided_by if d else "",
                readable(d.reason) if d else "",
                readable("\n".join(dict.fromkeys(notes))),
                "\n".join(files),
                "\n".join(dict.fromkeys(v for c in row.candidates for v in c.via)),
            ]
        )
    headings = [
        "Row",
        "Target field",
        "Occurrence",
        "Decision",
        "Decided by",
        "Reason",
        "Notes",
        "Evidence",
        "Middleware field",
    ]
    _table(ws, headings, body, [7, 38, 11, 20, 18, 50, 60, 90, 70])
    for cells in ws.iter_rows(min_row=2, min_col=4, max_col=4):
        if cells[0].value in ("needs review", "missing dependency", "not decided"):
            cells[0].fill = _REVIEW


def _table(ws: Worksheet, headings: list[str], rows: list[list[str]], widths: list[int]) -> None:
    for c, (heading, width) in enumerate(zip(headings, widths, strict=True), 1):
        ws.cell(1, c, heading).font = Font(bold=True)
        ws.column_dimensions[ws.cell(1, c).column_letter].width = width
    for r, values in enumerate(rows, 2):
        for c, value in enumerate(values, 1):
            ws.cell(r, c, _clean(value)).alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
