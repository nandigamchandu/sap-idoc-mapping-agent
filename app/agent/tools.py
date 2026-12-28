"""The tools the model can call, and the state of one run."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app.agent.decisions import Decision, Outcome, SavedDecision
from app.agent.guards import check_decision, guard_text
from app.agent.integrations import Integration
from app.agent.project import Project
from app.agent.rows import EvidenceBook, Row
from app.agent.skills_loader import Skill
from app.agent.workbook import write_workbook
from app.models.flow import FlowStep, InvokeStep, MapBlock, MapCopy, MapDelete, MapInvoke, MapSet, MapStep
from app.parsers.flow_path import parse_path
from app.parsers.logic_text import plain_path

MAX_TRACE = 10
PAGE = 40
MAX_REJECTIONS = 3
_MAX_FLOW_LINES = 160
_STR = {"type": "string"}


def _schema(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


TOOL_SCHEMAS = [
    _schema(
        "activate_skill",
        "Load a skill's instructions. A tool works only after its skill is active.",
        {"name": _STR},
        ["name"],
    ),
    _schema("analyze_rows", f"List open rows, {PAGE} per page.", {"offset": {"type": "integer"}}, []),
    _schema(
        "trace_field",
        f"Full candidates and flow steps for up to {MAX_TRACE} rows.",
        {"rows": {"type": "array", "items": _STR}},
        ["rows"],
    ),
    _schema(
        "read_flow",
        "Steps of one flow service between two line numbers.",
        {"service": _STR, "from_line": {"type": "integer"}, "to_line": {"type": "integer"}},
        ["service"],
    ),
    _schema("find_missing", "Services outside the upload, by package, with the rows they affect.", {}, []),
    _schema(
        "save_decisions",
        "Record decisions. Each is checked by code; the reply says which were rejected and why.",
        {
            "decisions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "row": _STR,
                        "outcome": {"type": "string", "enum": [o.value for o in Outcome]},
                        "logic": _STR,
                        "condition": _STR,
                        "sources": {"type": "array", "items": _STR},
                        "evidence": {"type": "array", "items": _STR},
                        "reason": _STR,
                    },
                    "required": ["row", "outcome"],
                },
            }
        },
        ["decisions"],
    ),
    _schema("build_workbook", "Write Mapping.xlsx from the decisions.", {}, []),
    _schema(
        "finish",
        "End the run. Refused until every row is decided and the workbook is current.",
        {"summary": _STR},
        ["summary"],
    ),
]


@dataclass
class ToolResult:
    ok: bool
    text: str


@dataclass
class RunState:
    project: Project
    integration: Integration
    rows: list[Row]
    evidence: EvidenceBook
    skills: dict[str, Skill]
    template: Path
    workbook: Path
    review_all: bool = False
    actor: str = "agent"
    active: list[str] = field(default_factory=list)
    decisions: dict[str, SavedDecision] = field(default_factory=dict)
    seen: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    extra: dict[str, str] = field(default_factory=lambda: defaultdict(str))
    rejections: Counter[str] = field(default_factory=Counter)
    analyzed: bool = False
    missing_checked: bool = False
    built: bool = False
    finished: bool = False
    summary: str = ""
    masked: int = 0
    injections: int = 0

    def __post_init__(self) -> None:
        self.by_id = {r.id: r for r in self.rows}
        self.tool_skill = {t: s.name for s in self.skills.values() for t in s.tools}

    # --- shared helpers -----------------------------------------------------------------------

    @property
    def open_rows(self) -> list[Row]:
        return [r for r in self.rows if r.id not in self.decisions]

    def save(self, row: Row, decision: Decision, by: str) -> None:
        self.decisions[row.id] = SavedDecision(
            **decision.model_dump(), key=row.key, basis=row.basis, decided_by=by
        )
        self.built = False

    def confirm_settled(self) -> int:
        """Rows with nothing to decide are confirmed by code, which saves steps and tokens."""
        count = 0
        for row in self.open_rows:
            if row.settled:
                outcome = Outcome.ACCEPT_CODE if row.candidates else Outcome.NOT_MAPPED
                reason = (
                    "one unconditional, fully traced rule"
                    if row.candidates
                    else "no step writes this field in the traced flows"
                )
                self.save(row, Decision(row=row.id, outcome=outcome, reason=reason), "code")
                count += 1
        return count

    def close_open(self, reason: str) -> int:
        rows = self.open_rows
        for row in rows:
            self.save(row, Decision(row=row.id, outcome=Outcome.NEEDS_REVIEW, reason=reason), "runner")
        return len(rows)

    def affected_by_missing(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = defaultdict(list)
        for row in self.rows:
            for service in row.missing_services:
                found[service].append(row.id)
        return dict(found)

    # --- dispatch -----------------------------------------------------------------------------

    def call(self, name: str, args: dict[str, Any]) -> ToolResult:
        handlers: dict[str, Callable[[dict[str, Any]], ToolResult]] = {
            "activate_skill": self._activate,
            "analyze_rows": self._analyze,
            "trace_field": self._trace,
            "read_flow": self._read_flow,
            "find_missing": self._find_missing,
            "save_decisions": self._save,
            "build_workbook": self._build,
            "finish": self._finish,
        }
        handler = handlers.get(name)
        if handler is None:
            return ToolResult(False, f"No tool '{name}'. Tools: {', '.join(handlers)}")
        skill = self.tool_skill.get(name)
        if skill and skill not in self.active:
            return ToolResult(False, f"Activate the skill '{skill}' before using {name}")
        result = handler(args)
        text, masked, suspicious = guard_text(result.text)
        self.masked += masked
        self.injections += int(suspicious)
        return ToolResult(result.ok, text)

    def _activate(self, args: dict[str, Any]) -> ToolResult:
        # "skill" is accepted too: smaller models send that key despite the schema.
        name = str(args.get("name") or args.get("skill") or "")
        if not name:
            # Say what is wrong: weaker models send the skill under another key and then repeat it.
            given = ", ".join(sorted(args)) or "none"
            return ToolResult(
                False,
                f"activate_skill needs the argument 'name' (got: {given}), "
                f'e.g. {{"name": "mapping-workflow"}}. Skills: {", ".join(self.skills)}',
            )
        skill = self.skills.get(name)
        if skill is None:
            return ToolResult(False, f"No skill '{name}'. Skills: {', '.join(self.skills)}")
        if name not in self.active:
            self.active.append(name)
        return ToolResult(True, f"Skill {name} is active. It unlocks: {', '.join(skill.tools)}")

    def _analyze(self, args: dict[str, Any]) -> ToolResult:
        confirmed = 0
        if not self.analyzed:
            self.analyzed = True
            if not self.review_all:
                confirmed = self.confirm_settled()
        rows = self.open_rows
        offset = args.get("offset")
        start = offset if isinstance(offset, int) and offset > 0 else 0
        page = rows[start : start + PAGE]
        body = {
            "integration": self.integration.name,
            "rows": len(self.rows),
            "confirmed_by_code": confirmed,
            "open": len(rows),
            "missing_services": len(self.affected_by_missing()),
            "open_rows": [self._brief(r) for r in page],
        }
        if start + PAGE < len(rows):
            body["next_offset"] = start + PAGE
        return ToolResult(True, _json(body))

    def _brief(self, row: Row) -> dict[str, Any]:
        first = row.candidates[0] if row.candidates else None
        text = first.logic + (f" IF {first.condition}" if first.condition else "") if first else ""
        brief: dict[str, Any] = {"row": row.id, "target": _target(row), "rule": text[:160]}
        if len(row.candidates) > 1:
            brief["candidates"] = len(row.candidates)
        if row.flags:
            brief["flags"] = row.flags
        return brief

    def _trace(self, args: dict[str, Any]) -> ToolResult:
        ids = args.get("rows")
        if not isinstance(ids, list) or not ids:
            return ToolResult(False, "Pass rows as a list of row ids")
        unknown = [str(i) for i in ids if str(i) not in self.by_id]
        if unknown:
            return ToolResult(False, f"Unknown rows: {', '.join(unknown)}")
        body = []
        for row in (self.by_id[str(i)] for i in ids[:MAX_TRACE]):
            steps: dict[str, str] = {}
            for c in row.candidates:
                for e in c.evidence:
                    steps[e] = _step_text(self.evidence.items[e].snippet or "")
            self.seen[row.id].update(steps)
            self.seen[row.id].add("traced")
            body.append(
                {
                    "row": row.id,
                    "target": _target(row),
                    "candidates": [
                        {
                            k: v
                            for k, v in {
                                "logic": c.logic,
                                "condition": c.condition,
                                "sources": [f"{s.record}/{s.name}".strip("/") for s in c.sources],
                                "notes": c.notes,
                                "steps": c.evidence,
                            }.items()
                            if v
                        }
                        for c in row.candidates
                    ],
                    "steps": steps,
                    **({"flags": row.flags} if row.flags else {}),
                    **({"missing_services": row.missing_services} if row.missing_services else {}),
                }
            )
        note = f" (only the first {MAX_TRACE} rows)" if len(ids) > MAX_TRACE else ""
        return ToolResult(True, _json({"traced": body}) + note)

    def _read_flow(self, args: dict[str, Any]) -> ToolResult:
        wanted = str(args.get("service", ""))
        names = [s for s in self.integration.services if s == wanted or s.rsplit(":", 1)[-1] == wanted]
        if not names:
            short = ", ".join(s.rsplit(":", 1)[-1] for s in self.integration.services)
            return ToolResult(False, f"No service '{wanted}' in this integration. Services: {short}")
        flow = self.project.services[names[0]]
        start, end = args.get("from_line"), args.get("to_line")
        low = start if isinstance(start, int) else 0
        high = end if isinstance(end, int) else 10**9
        lines = [t for n, t in _outline(flow.steps) if low <= n <= high]
        text = "\n".join(lines[:_MAX_FLOW_LINES])
        if len(lines) > _MAX_FLOW_LINES:
            text += f"\n… {len(lines) - _MAX_FLOW_LINES} more steps; narrow the line range"
        for row in self.open_rows:
            if "traced" in self.seen[row.id]:
                self.extra[row.id] += " " + text  # a correction may use what was read here
        return ToolResult(True, f"{names[0]}\n{text or '(no steps in this range)'}")

    def _find_missing(self, _: dict[str, Any]) -> ToolResult:
        self.missing_checked = True
        affected = self.affected_by_missing()
        packages: dict[str, dict[str, list[str]]] = defaultdict(dict)
        for service in self.integration.missing_services:
            packages[service.split(":")[0].split(".")[0]][service] = affected.get(service, [])
        return ToolResult(True, _json({"missing_packages": packages}))

    def _save(self, args: dict[str, Any]) -> ToolResult:
        items = args.get("decisions")
        if not isinstance(items, list) or not items:
            return ToolResult(False, "Pass decisions as a list")
        accepted: list[str] = []
        rejected: dict[str, list[str]] = {}
        closed: list[str] = []
        for item in items:
            row_id = str(item.get("row", "?")) if isinstance(item, dict) else "?"
            row = self.by_id.get(row_id)
            if row is None:
                rejected[row_id] = ["unknown row"]
                continue
            if row_id in self.decisions and self.decisions[row_id].by_person:
                rejected[row_id] = ["a person decided this row"]
                continue
            try:
                decision = Decision.model_validate(item)
            except ValidationError as exc:
                error = exc.errors()[0]
                problems = [f"{'.'.join(str(p) for p in error['loc'])}: {error['msg']}"]
            else:
                if "traced" not in self.seen[row_id]:
                    # Not counted as a rejection: the row was simply decided too early.
                    rejected[row_id] = ["trace the row before deciding it"]
                    continue
                problems = check_decision(
                    decision,
                    row,
                    evidence=self.evidence,
                    seen=self.seen[row_id],
                    extra=self.extra[row_id],
                    missing=row.missing_services,
                )
            if not problems:
                self.save(row, decision, self.actor)
                accepted.append(row_id)
                continue
            rejected[row_id] = problems
            self.rejections[row_id] += 1
            if self.rejections[row_id] >= MAX_REJECTIONS:
                reason = f"closed after {MAX_REJECTIONS} rejected decisions: {'; '.join(problems)}"
                self.save(
                    row, Decision(row=row_id, outcome=Outcome.NEEDS_REVIEW, reason=reason[:600]), "runner"
                )
                closed.append(row_id)
        body: dict[str, Any] = {"accepted": accepted, "open": len(self.open_rows)}
        if rejected:
            body["rejected"] = rejected
        if closed:
            body["closed_as_needs_review"] = closed
        body["next"] = [r.id for r in self.open_rows[:MAX_TRACE]]
        return ToolResult(not rejected or bool(accepted), _json(body))

    def _build(self, _: dict[str, Any]) -> ToolResult:
        if self.open_rows:
            return ToolResult(False, f"{len(self.open_rows)} rows are still open; decide them first")
        self.write()
        return ToolResult(True, f"Workbook written with {len(self.rows)} rows")

    def write(self) -> None:
        write_workbook(
            self.template, self.workbook, self.integration, self.rows, self.decisions, self.evidence
        )
        self.built = True

    def _finish(self, args: dict[str, Any]) -> ToolResult:
        summary = str(args.get("summary", "")).strip()
        affected = self.affected_by_missing()
        packages = sorted({s.split(":")[0].split(".")[0] for s in affected})
        problems = []
        if not self.analyzed:
            problems.append("analyze_rows was never called")
        if self.open_rows:
            problems.append(f"{len(self.open_rows)} rows are open")
        if affected and not self.missing_checked:
            problems.append("find_missing was not run, although missing services affect rows")
        if not self.built:
            problems.append("the workbook was not built after the last decision")
        unnamed = [p for p in packages if p not in summary]
        if unnamed:
            problems.append(f"the summary does not name: {', '.join(unnamed)}")
        if not summary:
            problems.append("a summary is required")
        if problems:
            return ToolResult(False, "Not finished: " + "; ".join(problems))
        self.finished, self.summary = True, summary
        return ToolResult(True, "Run finished")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _target(row: Row) -> str:
    label = f"{row.target.record}/{row.target.name}".strip("/")
    return label + (f" (occurrence {row.occurrence})" if row.occurrence else "")


def _step_text(snippet: str) -> str:
    """Flow paths without type codes: ``/Doc;2;0/ID;1;0`` -> ``Doc/ID``."""
    parts = snippet.split('"')
    for i in range(1, len(parts), 2):
        if ";" in parts[i]:
            parts[i] = plain_path(parse_path(parts[i]).short_display)
    return '"'.join(parts)[:400]


def _outline(steps: list[FlowStep], depth: int = 0) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    pad = "  " * depth

    def ops(block: MapBlock | None, prefix: str) -> None:
        for op in block.operations if block else []:
            off = "DISABLED " if op.disabled else ""
            line = op.location.line or 0
            if isinstance(op, MapCopy):
                text = f"copy {_path(op.from_path)} -> {_path(op.to_path)}"
            elif isinstance(op, MapSet):
                value = op.value if op.value is not None else str(op.structured_value)
                text = f"set {_path(op.field)} = {value[:200]!r}"
            elif isinstance(op, MapDelete):
                text = f"drop {_path(op.field)}"
            elif isinstance(op, MapInvoke):
                text = f"transformer {op.service}"
            found.append((line, f"{line}: {pad}  {off}{prefix}{text}"))
            if isinstance(op, MapInvoke):
                ops(MapBlock(mode="INVOKEINPUT", operations=op.input_ops), prefix + "  in ")
                ops(MapBlock(mode="INVOKEOUTPUT", operations=op.output_ops), prefix + "  out ")

    for step in steps:
        line = step.location.line or 0
        label = f" [{step.label}]" if step.label else ""
        off = "DISABLED " if step.disabled else ""
        detail = ""
        if isinstance(step, InvokeStep):
            detail = f" {step.service}"
        elif getattr(step, "switch", None):
            detail = f" on {_path(step.switch)}"  # type: ignore[union-attr,arg-type]
        elif getattr(step, "in_array", None):
            detail = f" over {_path(step.in_array)}"  # type: ignore[union-attr,arg-type]
        elif getattr(step, "exit_on", None):
            detail = f" exit on {step.exit_on}"  # type: ignore[union-attr]
        found.append((line, f"{line}: {pad}{off}{step.kind.upper()}{label}{detail}"))
        if isinstance(step, MapStep):
            ops(step.map, "")
        elif isinstance(step, InvokeStep):
            ops(step.input_map, "in ")
            ops(step.output_map, "out ")
        found += _outline(getattr(step, "children", None) or [], depth + 1)
    return found


def _path(raw: str) -> str:
    return plain_path(parse_path(raw).short_display)
