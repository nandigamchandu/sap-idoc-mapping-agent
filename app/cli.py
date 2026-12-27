"""Command-line interface (no server needed).

    # Full pipeline: package ZIP -> mapping specification workbook (+ JSON analysis)
    uv run python -m app.cli generate samples/sample_packages/<package>.zip --out var/exports/spec.xlsx

    # Several ZIPs analysed together (e.g. a package plus the packages it depends on)
    uv run python -m app.cli generate main.zip dependency1.zip dependency2.zip --out spec.xlsx

    # Deterministic extraction only (no LLM, no workbook)
    uv run python -m app.cli extract samples/sample_packages/<package>.zip --out var/analysis.json

``generate`` runs the same LangGraph workflow as the API, without pausing for review:
flagged rows are marked "REQUIRES REVIEW" in the workbook. Working files go to a
temporary directory that is removed afterwards.
"""

from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

from app.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.logging import configure_logging
from app.llm.provider_factory import create_llm_provider
from app.models.mapping import MappingAnalysisResult, MappingType
from app.models.workflow_state import JobStatus
from app.parsers.inventory import build_inventory
from app.parsers.mapping_rules import load_mapping_rules
from app.parsers.webmethods_parser import extract_mappings, parse_package
from app.parsers.zip_parser import ArchiveLimits, extract_archives_safely


class _FileUpload:
    def __init__(self, path: Path) -> None:
        self.filename: str | None = path.name
        self._fh = path.open("rb")

    async def read(self, size: int = -1) -> bytes:
        return self._fh.read(size)

    def close(self) -> None:
        self._fh.close()


def _print_summary(result: MappingAnalysisResult) -> None:
    print(f"Package: {result.package_name}")
    print(f"{'service':70} {'mapped':>6} {'review':>6} {'unmapped':>8}  types")
    for definition in result.mappings:
        rows = definition.field_mappings
        mapped = [m for m in rows if m.mapping_type is not MappingType.UNMAPPED]
        flagged = sum(1 for m in mapped if m.requires_review or m.confidence < 1.0)
        types = Counter(m.mapping_type.value for m in mapped)
        unmapped = len(rows) - len(mapped)
        print(f"{definition.name[-70:]:70} {len(mapped):6} {flagged:6} {unmapped:8}  {dict(types)}")
    print(f"Translation objects: {', '.join(t.name for t in result.translation_objects) or '-'}")
    print(f"IDocs: {', '.join(f'{i.basic_type} ({i.completeness.value})' for i in result.idocs) or '-'}")
    print(f"End-to-end lineage rows: {len(result.chains)}")
    for issue in result.issues:
        if issue.severity.value == "error":
            print(f"[error] {issue.source_file}: {issue.message}")


def _extract(archives: list[Path], out: Path | None) -> int:
    settings = get_settings()
    limits = ArchiveLimits(
        max_extracted_bytes=settings.max_extracted_size_bytes,
        max_entries=settings.max_archive_entries,
        max_compression_ratio=settings.max_compression_ratio,
    )
    with tempfile.TemporaryDirectory(prefix="wm-extract-") as tmp:
        root = Path(tmp) / "extracted"
        extract_archives_safely([(a, a.name) for a in archives], root, limits)
        inventory = build_inventory(
            root,
            job_id="0" * 32,
            source_archive=archives[0].name,
            source_archives=[a.name for a in archives],
            max_parse_bytes=settings.max_parse_file_size_bytes,
        )
        parsed = parse_package(root, inventory, max_bytes=settings.max_parse_file_size_bytes)
        result = extract_mappings(parsed, load_mapping_rules(settings.mapping_rules_path))
    _print_summary(result)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        print(f"Written: {out}")
    return 0


async def _generate(archives: list[Path], out: Path, json_out: Path | None, use_llm: bool | None) -> int:
    # Imported here so `extract` stays light.
    from app.services.artifact_store import ArtifactStore
    from app.services.excel_service import ExcelService
    from app.services.mapping_service import MappingWorkflowService
    from app.services.package_service import PackageService

    base = get_settings()
    with tempfile.TemporaryDirectory(prefix="wm-generate-") as tmp:
        overrides: dict[str, object] = {"work_dir": Path(tmp), "require_human_review": False}
        if use_llm is not None:
            overrides["llm_interpretation_enabled"] = use_llm
        settings = Settings.model_validate({**base.model_dump(), **overrides})
        packages = PackageService(settings)
        uploads = [_FileUpload(a) for a in archives]
        try:
            job_id = (await packages.ingest_uploads(list(uploads))).job_id
        finally:
            for upload in uploads:
                upload.close()
        artifacts = ArtifactStore(packages.storage, max_parse_bytes=settings.max_parse_file_size_bytes)
        rules = load_mapping_rules(settings.mapping_rules_path)
        excel = ExcelService(settings, artifacts, rules)
        llm = create_llm_provider(settings) if settings.llm_interpretation_enabled else None
        service = MappingWorkflowService(settings, packages.storage, artifacts, llm, rules=rules, excel=excel)
        await service.start()
        try:
            await service.analyze(job_id)
            await service.wait(job_id)
            record = packages.storage.load_record(job_id)
            state = await service.workflow_state(job_id)
            analysis = service.mappings(job_id)
        finally:
            await service.close()

        if record.status is not JobStatus.COMPLETED or analysis is None:
            for error in record.errors:
                print(f"error [{error.stage.value}]: {error.message}", file=sys.stderr)
            return 1
        _print_summary(analysis)
        interpretation = state.get("interpretation")
        if interpretation is not None and interpretation.enabled:
            print(
                f"LLM descriptions: {interpretation.annotated_mappings} mappings "
                f"({interpretation.generated} generated, {interpretation.rejected} rejected by guardrail)"
            )
        excel_status = state.get("excel")
        workbook = excel.output_path(job_id)
        if excel_status is None or not excel_status.generated or not workbook.is_file():
            message = excel_status.message if excel_status else "?"
            print(f"error: workbook not generated: {message}", file=sys.stderr)
            return 1
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(workbook, out)
        print(f"Workbook: {out} ({excel_status.message})")
        if json_out is not None:
            json_out.parent.mkdir(parents=True, exist_ok=True)
            json_out.write_text(analysis.model_dump_json(indent=2), encoding="utf-8")
            print(f"Analysis: {json_out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="app.cli", description="SAP IDoc / webMethods mapping documentation"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    extract = sub.add_parser("extract", help="Deterministic extraction to JSON (no LLM, no workbook)")
    extract.add_argument("archives", type=Path, nargs="+", metavar="archive", help="Package ZIP(s)")
    extract.add_argument("--out", type=Path, default=None, help="Write the full analysis as JSON")

    generate = sub.add_parser("generate", help="Full workflow: package ZIP -> mapping specification workbook")
    generate.add_argument(
        "archives",
        type=Path,
        nargs="+",
        metavar="archive",
        help="Package ZIP(s); several are analysed together (main package first)",
    )
    generate.add_argument("--out", type=Path, required=True, help="Workbook path (.xlsx)")
    generate.add_argument("--json", type=Path, default=None, help="Also write the analysis as JSON")
    llm = generate.add_mutually_exclusive_group()
    llm.add_argument(
        "--llm",
        dest="use_llm",
        action="store_true",
        default=None,
        help="Write AI descriptions of transformations (default: LLM_INTERPRETATION_ENABLED)",
    )
    llm.add_argument("--no-llm", dest="use_llm", action="store_false", help="Deterministic only")

    args = parser.parse_args(argv)
    configure_logging(get_settings().model_copy(update={"log_level": "WARNING"}))
    try:
        missing = [a for a in args.archives if not a.is_file()]
        if missing:
            print(f"error: {', '.join(map(str, missing))} not found", file=sys.stderr)
            return 1
        if args.command == "extract":
            return _extract(args.archives, args.out)
        return asyncio.run(_generate(args.archives, args.out, args.json, args.use_llm))
    except AppError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
