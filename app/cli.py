"""Command line (no server needed).

# Map one integration of an upload (see docs/AGENT.md)
uv run python -m app.cli agent Package.zip Target.xsd --integration 2

# Only what the flows say, as JSON (no agent, no workbook)
uv run python -m app.cli extract Package.zip --out analysis.json
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from collections import Counter
from pathlib import Path

from app.agent.cli import add_arguments, run_agent_command
from app.config import get_settings
from app.core.exceptions import AppError
from app.core.files import long_path
from app.core.logging import configure_logging
from app.models.mapping import MappingAnalysisResult, MappingType
from app.parsers.inventory import build_inventory
from app.parsers.mapping_rules import load_mapping_rules
from app.parsers.webmethods_parser import extract_mappings, parse_package
from app.parsers.zip_parser import ArchiveLimits, extract_zip_safely


def _temp_dir(prefix: str) -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix=prefix, dir=long_path(Path(tempfile.gettempdir())))


def _print_summary(result: MappingAnalysisResult) -> None:
    print(f"Package: {result.package_name}")
    print(f"{'service':70} {'mapped':>6} {'unsure':>6} {'unmapped':>8}  types")
    for definition in result.mappings:
        rows = definition.field_mappings
        mapped = [m for m in rows if m.mapping_type is not MappingType.UNMAPPED]
        flagged = sum(1 for m in mapped if m.confidence < 1.0)
        types = Counter(m.mapping_type.value for m in mapped)
        unmapped = len(rows) - len(mapped)
        print(f"{definition.name[-70:]:70} {len(mapped):6} {flagged:6} {unmapped:8}  {dict(types)}")
    print(f"Translation objects: {', '.join(t.name for t in result.translation_objects) or '-'}")
    print(f"IDocs: {', '.join(f'{i.basic_type} ({i.completeness.value})' for i in result.idocs) or '-'}")
    for issue in result.issues:
        if issue.severity.value == "error":
            print(f"[error] {issue.source_file}: {issue.message}")


def _extract(archive: Path, out: Path | None) -> int:
    settings = get_settings()
    limits = ArchiveLimits(
        max_extracted_bytes=settings.max_extracted_size_bytes,
        max_entries=settings.max_archive_entries,
        max_compression_ratio=settings.max_compression_ratio,
    )
    with _temp_dir("wm-extract-") as tmp:
        extracted = extract_zip_safely(archive, Path(tmp) / "extracted", limits)
        inventory = build_inventory(
            extracted.root,
            job_id="0" * 32,
            source_archive=archive.name,
            max_parse_bytes=settings.max_parse_file_size_bytes,
        )
        parsed = parse_package(extracted.root, inventory, max_bytes=settings.max_parse_file_size_bytes)
        result = extract_mappings(parsed, load_mapping_rules(settings.mapping_rules_path))
    _print_summary(result)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        print(f"Written: {out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="app.cli", description="SAP IDoc / webMethods mapping documentation"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    extract = sub.add_parser("extract", help="What the flows say, as JSON (no agent, no workbook)")
    extract.add_argument("archive", type=Path)
    extract.add_argument("--out", type=Path, default=None, help="Write the full analysis as JSON")

    add_arguments(sub)
    args = parser.parse_args(argv)
    configure_logging(get_settings().model_copy(update={"log_level": "WARNING"}))
    try:
        if args.command == "agent":
            return asyncio.run(run_agent_command(args, get_settings()))
        return _extract(args.archive, args.out)
    except AppError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
