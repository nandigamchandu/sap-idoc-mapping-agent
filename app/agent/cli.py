"""``python -m app.cli agent``: list the integrations of an upload, or map the one the user picks."""

from __future__ import annotations

import argparse
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from app.agent.integrations import Integration, find_integrations, pick
from app.agent.model import ApprovalNeededError, create_model, require_approval
from app.agent.project import load_project
from app.agent.runner import AgentRunner, open_state, resume_decisions
from app.config import Settings
from app.core.files import long_path


def add_arguments(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("agent", help="Mapping agent: pick one integration and map it")
    p.add_argument("inputs", type=Path, nargs="+", help="Package ZIPs, folders and XSD files")
    p.add_argument("--list", action="store_true", help="Only list the integrations")
    p.add_argument("--integration", help="Number, id, or a name that only one integration has")
    p.add_argument("--out", type=Path, default=Path("runs"), help="Folder for the run (default: runs)")
    p.add_argument("--template", type=Path, help="Excel template (default: AGENT_TEMPLATE_PATH)")
    p.add_argument("--no-llm", action="store_true", help="Fixed rules instead of an LLM (baseline)")
    p.add_argument(
        "--review-all", action="store_true", help="Send rows the code could confirm to the LLM too"
    )
    p.add_argument("--resume", type=Path, metavar="RUN_FOLDER", help="Keep the decisions of an earlier run")


def _show(integrations: list[Integration]) -> None:
    print(f"{len(integrations)} integration(s):")
    for n, i in enumerate(integrations, 1):
        print(f"  {n}. {i.name}")
        print(f"     {i.style} | id {i.id}")
        for note in i.notes:
            print(f"     note: {note}")


def _choose(integrations: list[Integration], choice: str | None) -> Integration | None:
    if choice:
        found = pick(integrations, choice)
        if found is None:
            print(f"error: '{choice}' does not name exactly one integration", file=sys.stderr)
        return found
    if len(integrations) == 1:
        return integrations[0]
    if not sys.stdin.isatty():
        print("Several integrations found. Pick one with --integration <number>.", file=sys.stderr)
        return None
    return pick(integrations, input("Which integration should be mapped (number)? ").strip())


async def run_agent_command(args: argparse.Namespace, settings: Settings) -> int:
    if not args.list and not args.no_llm:
        try:
            require_approval(settings)
        except ApprovalNeededError as exc:
            print(f"error: {exc.message} (--no-llm)", file=sys.stderr)
            return 2
    with tempfile.TemporaryDirectory(prefix="wm-agent-", dir=long_path(Path(tempfile.gettempdir()))) as tmp:
        project = load_project(args.inputs, Path(tmp), settings)
        for warning in project.warnings:
            print(f"warning: {warning}")
        integrations = find_integrations(project)
        if not integrations:
            print("error: no integration with target rows was found", file=sys.stderr)
            return 1
        if args.list or (len(integrations) > 1 and not args.integration):
            _show(integrations)
        if args.list:
            return 0
        chosen = _choose(integrations, args.integration)
        if chosen is None:
            return 2
        name = f"{datetime.now():%Y%m%d-%H%M%S}-{re.sub(r'[^a-z0-9]+', '-', chosen.id)[:50].strip('-')}"
        run_dir = args.out / name
        run_dir.mkdir(parents=True, exist_ok=True)
        model = create_model(settings, not args.no_llm)
        state = open_state(
            project,
            chosen,
            template=args.template or settings.agent_template_path,
            workbook=run_dir / "Mapping.xlsx",
            review_all=args.review_all,
            actor=model.label,
        )
        if args.resume:
            print(f"Resumed {resume_decisions(state, args.resume / 'decisions.json')} earlier decisions")
        print(f"Mapping: {chosen.name}")
        runner = AgentRunner(
            state,
            model,
            run_dir,
            max_steps=settings.agent_max_steps,
            max_tokens=settings.agent_max_tokens,
            max_seconds=settings.agent_max_minutes * 60,
            on_step=print,
        )
        result = await runner.run()
    print(f"\nStatus: {result.status}: {result.reason}")
    print(f"Rows: {len(state.rows)} | " + " | ".join(f"{k} {v}" for k, v in sorted(result.outcomes.items())))
    print(f"Steps: {result.steps} | tokens: {result.input_tokens} in, {result.output_tokens} out")
    print(f"Workbook: {run_dir / 'Mapping.xlsx'}")
    return result.exit_code
