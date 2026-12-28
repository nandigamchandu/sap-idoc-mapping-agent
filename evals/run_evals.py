"""Run the mapping agent on eval cases and grade its workbooks against expected specifications.

    uv run python -m evals.run_evals                              # all cases, fixed rules + llama3.1
    uv run python -m evals.run_evals --models rules               # baseline only (seconds)
    uv run python -m evals.run_evals --models rules,ollama:llama3.1 --trials 3
    uv run python -m evals.run_evals --models azure               # the LLM configured in .env
    uv run python -m evals.run_evals --regrade evals/results/<run>  # grade existing workbooks again

Models: ``rules`` (fixed rules, no LLM: the baseline), ``ollama:<model>`` (local), ``azure``
(Azure OpenAI settings from .env). Results go to ``--out`` (default ``evals/results/<time>/``):
``report.md``, ``scores.json``, one CSV of graded rows and the workbook per run. Case files and
results hold customer data; both folders are ignored by Git.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from evals.answer_key import apply_corrections, read_answer_key
from evals.grader import grade, read_agent_workbook, results_as_dicts, summarize

ROOT = Path(__file__).resolve().parents[1]
_WORKBOOK_LINE = re.compile(r"^Workbook:\s*(.+\.xlsx)\s*$", re.M)


# Column layout of JHPZ-style specifications (one row per target field, see evals/README.md).
LAYOUT_PRESETS: dict[str, dict[str, Any]] = {
    "jhpz": {
        "field": 16,
        "position": 17,
        "rule": 15,
        "comment": 19,
        "idoc_segment": 3,
        "idoc_field": 4,
        "udm_field": 14,
        "data_starts_after": "UDM Data",
        "field_aliases": {"DEF_PFG_NO": "DEF_PKG_NO"},  # typo in the JHPZ workbook
    },
}


def case_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """A case given on the command line instead of a file in evals/cases/."""
    missing = [n for n in ("expected", "sheet", "integration") if getattr(args, n) is None]
    if missing:
        raise SystemExit("With --inputs, also give " + ", ".join(f"--{n}" for n in missing))
    for path in [*args.inputs, args.expected]:
        if not path.is_file():
            raise SystemExit(f"Not found: {path}")
    if args.layout in LAYOUT_PRESETS:
        layout = dict(LAYOUT_PRESETS[args.layout])
    else:
        layout = json.loads(Path(args.layout).read_text(encoding="utf-8"))
    if args.data_starts_after:
        layout["data_starts_after"] = args.data_starts_after
    return {
        "name": args.name or f"{args.expected.stem}__{args.sheet}".replace(" ", "_"),
        "description": f"Given on the command line: integration {args.integration}, sheet {args.sheet}",
        "inputs": [str(p.resolve()) for p in args.inputs],
        "integration": args.integration,
        "expected": {"workbook": str(args.expected.resolve()), "sheet": args.sheet, "layout": layout},
        "answer_key_corrections": [],
    }


def load_cases(folder: Path) -> list[dict[str, Any]]:
    cases = []
    for path in sorted(folder.glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        case.setdefault("name", path.stem)
        cases.append(case)
    return cases


def model_env(model: str, timeout: int) -> tuple[list[str], dict[str, str]]:
    """CLI flags and environment for one model."""
    env = dict(os.environ)
    if model == "rules":
        return ["--no-llm"], env
    if model.startswith("ollama:"):
        env.update(
            LLM_PROVIDER="ollama",
            OLLAMA_MODEL=model.split(":", 1)[1],
            OLLAMA_NUM_CTX=env.get("OLLAMA_NUM_CTX", "12288"),
            LLM_TEMPERATURE=env.get("LLM_TEMPERATURE", "0"),
            LLM_TIMEOUT_SECONDS=str(timeout),
            LLM_ALLOW_PACKAGE_DATA="true",  # local model: nothing leaves the machine
        )
        return [], env
    if model == "azure":
        env.update(LLM_PROVIDER="azure_openai", LLM_TIMEOUT_SECONDS=str(timeout))
        return [], env  # LLM_ALLOW_PACKAGE_DATA comes from .env: approval stays a deliberate setting
    raise SystemExit(f"Unknown model '{model}': use rules, ollama:<model> or azure")


def run_agent(case: dict[str, Any], model: str, folder: Path, timeout: int) -> dict[str, Any]:
    flags, env = model_env(model, timeout)
    inputs = [str((ROOT / p).resolve()) for p in case["inputs"]]
    cmd = [
        sys.executable,
        "-m",
        "app.cli",
        "agent",
        *inputs,
        "--integration",
        str(case["integration"]),
        "--out",
        str(folder),
        *flags,
    ]
    folder.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    seconds = round(time.monotonic() - started, 1)
    (folder / "agent.log").write_text(proc.stdout + "\n" + proc.stderr, encoding="utf-8")
    match = _WORKBOOK_LINE.search(proc.stdout)
    workbook = Path(match.group(1).strip()) if match else None
    if workbook is not None and not workbook.is_absolute():
        workbook = ROOT / workbook
    run_json = workbook.parent / "run.json" if workbook else None
    run = json.loads(run_json.read_text(encoding="utf-8")) if run_json and run_json.is_file() else {}
    return {
        "exit_code": proc.returncode,
        "seconds": seconds,
        "workbook": str(workbook) if workbook and workbook.is_file() else None,
        "status": run.get("status", "no result"),
        "reason": run.get("reason", proc.stderr.strip()[-300:]),
        "steps": run.get("steps"),
        "input_tokens": run.get("input_tokens"),
        "output_tokens": run.get("output_tokens"),
    }


def grade_run(case: dict[str, Any], workbook: Path) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    exp = case["expected"]
    key = read_answer_key(ROOT / exp["workbook"], exp["sheet"], exp["layout"])
    corrections = apply_corrections(key, case.get("answer_key_corrections", []))
    results = grade(key, read_agent_workbook(workbook))
    return summarize(results), results_as_dicts(results), corrections


def _write_rows_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    columns = [
        "record",
        "field",
        "verdict",
        "expected_category",
        "agent_category",
        "decision",
        "decided_by",
        "checks",
        "expected_rule",
        "agent_logic",
        "note",
    ]
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "checks": json.dumps(row["checks"])})


def _fmt(value: Any, suffix: str = "") -> str:
    return "-" if value is None else f"{value}{suffix}"


def _pct(summary: dict[str, Any], key: str) -> str:
    return _fmt(summary.get(key), "%")


def write_report(out: Path, entries: list[dict[str, Any]]) -> None:
    lines = [f"# Agent evals — {datetime.now():%Y-%m-%d %H:%M}", ""]
    lines += [
        "| Measure | Meaning |",
        "|---|---|",
        "| Accuracy | Rows whose rule matches the expected workbook, decided or flagged |",
        "| Accepted right | Of the rows the agent accepted without a person, the share that is right |",
        "| Wrong accepted | Wrong rows that went out as if checked: the costly case |",
        "| Coverage | Rows the agent decided itself instead of leaving them for review |",
        "",
    ]
    for case_name in dict.fromkeys(e["case"] for e in entries):
        group = [e for e in entries if e["case"] == case_name]
        lines += [
            f"## {case_name}",
            "",
            "| Model | Trial | Status | Accuracy | Accepted right | Wrong accepted | "
            "Coverage | Missing rows | Position | Steps | Tokens in/out | Time |",
            "|" + "---|" * 12,
        ]
        for e in group:
            s, r = e.get("summary") or {}, e["run"]
            tokens = f"{_fmt(r.get('input_tokens'))}/{_fmt(r.get('output_tokens'))}"
            lines.append(
                f"| {e['model']} | {e['trial']} | {r['status'][:40]} | {_pct(s, 'accuracy_pct')} | "
                f"{_pct(s, 'precision_of_accepted_pct')} | {_pct(s, 'wrong_accepted_pct')} | "
                f"{_pct(s, 'coverage_pct')} | {_fmt(s.get('missing_rows'))} | "
                f"{_pct(s, 'position_match_pct')} | {_fmt(r.get('steps'))} | {tokens} | {r['seconds']} s |"
            )
        means = {}
        for model in dict.fromkeys(e["model"] for e in group):
            values = [e["summary"]["accuracy_pct"] for e in group if e["model"] == model and e.get("summary")]
            values = [v for v in values if v is not None]
            if len(values) > 1:
                means[model] = f"{statistics.mean(values):.1f}% (min {min(values)}%, max {max(values)}%)"
        if means:
            lines += ["", "Mean accuracy over trials: " + "; ".join(f"{m}: {v}" for m, v in means.items())]
        first = next((e for e in group if e.get("summary")), None)
        if first:
            s = first["summary"]
            lines += [
                "",
                f"Scored fields: {s['scored_fields']} (not scored, expected workbook gives no rule: "
                f"{s['not_scored']}). By category: "
                + ", ".join(f"{k} {v.get('correct', 0)}/{v['total']}" for k, v in s["by_category"].items()),
            ]
        if first and first.get("corrections"):
            lines += [
                "",
                "**Answer key corrections applied** (the expected workbook disagrees with the package; "
                "confirm with an analyst, then fix the workbook and remove them from the case):",
                "",
            ]
            lines += [f"- {c}" for c in first["corrections"]]
        for e in group:
            bad = [r for r in e.get("rows", []) if r["verdict"] not in ("correct", "not_scored")]
            if not bad:
                continue
            lines += [
                "",
                f"### Not right: {e['model']}, trial {e['trial']}",
                "",
                "| Field | Verdict | Expected | Agent | Decision | Failed checks |",
                "|---|---|---|---|---|---|",
            ]
            for r in bad:
                failed = ", ".join(k for k, v in r["checks"].items() if v is False) or r["note"]
                exp = r["expected_rule"].replace("\n", " ").replace("|", "/")[:60]
                got = r["agent_logic"].replace("\n", " ").replace("|", "/")[:70]
                lines.append(
                    f"| {r['record']}/{r['field']} | {r['verdict']} | {r['expected_category']}: {exp} | "
                    f"{r['agent_category']}: {got} | {r['decision']} | {failed} |"
                )
        lines.append("")
    (out / "report.md").write_text("\n".join(lines), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="evals.run_evals", description=__doc__.split("\n\n")[0])
    parser.add_argument("--cases", type=Path, default=ROOT / "evals" / "cases")
    parser.add_argument(
        "--models", default="rules,ollama:llama3.1", help="Comma-separated: rules, ollama:<model>, azure"
    )
    parser.add_argument("--trials", type=int, default=1, help="Runs per LLM model (rules always runs once)")
    parser.add_argument(
        "--out", type=Path, default=None, help="Results folder (default evals/results/<time>)"
    )
    parser.add_argument("--timeout", type=int, default=600, help="Seconds per LLM reply")
    parser.add_argument("--only", default=None, help="Run only the case with this name")
    parser.add_argument(
        "--regrade", type=Path, default=None, help="Grade the workbooks of an earlier results folder"
    )
    given = parser.add_argument_group("a case on the command line (instead of evals/cases/)")
    given.add_argument("--inputs", type=Path, nargs="+", default=None, help="Package ZIPs (and XSDs)")
    given.add_argument("--integration", default=None, help="Number, id or name (see app.cli agent --list)")
    given.add_argument("--expected", type=Path, default=None, help="Expected specification (.xlsx)")
    given.add_argument("--sheet", default=None, help="Sheet of the expected workbook with one row per field")
    given.add_argument(
        "--layout",
        default="jhpz",
        help="Column layout: a preset (jhpz) or a JSON file with the layout keys of a case file",
    )
    given.add_argument("--data-starts-after", default=None, help="Text in column A where target fields start")
    given.add_argument("--name", default=None, help="Case name (default: from the workbook and sheet)")
    given.add_argument(
        "--save-case",
        action="store_true",
        help="Also save the case to evals/cases/<name>.json for later runs",
    )
    args = parser.parse_args(argv)

    if args.inputs:
        case = case_from_args(args)
        if args.save_case:
            args.cases.mkdir(parents=True, exist_ok=True)
            saved = args.cases / f"{case['name']}.json"
            saved.write_text(json.dumps({k: v for k, v in case.items() if k != "name"}, indent=2) + "\n")
            print(f"Case saved: {saved}")
        cases = [case]
    else:
        cases = [c for c in load_cases(args.cases) if args.only in (None, c["name"])]
    if not cases:
        print(f"No cases in {args.cases} (copy evals/cases.example.json there)", file=sys.stderr)
        return 2
    by_name = {c["name"]: c for c in cases}

    if args.regrade:
        out = args.regrade
        entries = json.loads((out / "scores.json").read_text(encoding="utf-8"))
        for e in entries:
            if e["run"].get("workbook") and e["case"] in by_name:
                e["summary"], e["rows"], e["corrections"] = grade_run(
                    by_name[e["case"]], Path(e["run"]["workbook"])
                )
    else:
        out = args.out or ROOT / "evals" / "results" / datetime.now().strftime("%Y%m%d-%H%M%S")
        out.mkdir(parents=True, exist_ok=True)
        entries = []
        for case in cases:
            for model in [m.strip() for m in args.models.split(",") if m.strip()]:
                for trial in range(1, (1 if model == "rules" else args.trials) + 1):
                    label = model.replace(":", "-")
                    print(
                        f"[{datetime.now():%H:%M:%S}] {case['name']} | {model} | trial {trial} ...",
                        flush=True,
                    )
                    run = run_agent(
                        case, model, out / "runs" / case["name"] / f"{label}-t{trial}", args.timeout
                    )
                    entry: dict[str, Any] = {"case": case["name"], "model": model, "trial": trial, "run": run}
                    if run["workbook"]:
                        copy = out / "workbooks" / f"{case['name']}__{label}__t{trial}.xlsx"
                        copy.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(run["workbook"], copy)
                        entry["summary"], entry["rows"], entry["corrections"] = grade_run(
                            case, Path(run["workbook"])
                        )
                    entries.append(entry)
                    s = entry.get("summary") or {}
                    print(
                        f"    {run['status'][:60]} | accuracy {_pct(s, 'accuracy_pct')} | wrong accepted "
                        f"{_pct(s, 'wrong_accepted_pct')} | coverage {_pct(s, 'coverage_pct')} | "
                        f"{run['seconds']} s",
                        flush=True,
                    )
                    (out / "scores.json").write_text(
                        json.dumps(entries, indent=1, default=str), encoding="utf-8"
                    )
    for e in entries:
        if e.get("rows"):
            _write_rows_csv(
                out / f"rows__{e['case']}__{e['model'].replace(':', '-')}__t{e['trial']}.csv", e["rows"]
            )
    (out / "scores.json").write_text(json.dumps(entries, indent=1, default=str), encoding="utf-8")
    write_report(out, entries)
    print(f"Report: {out / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
