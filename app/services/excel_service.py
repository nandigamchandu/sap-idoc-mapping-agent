"""Generate the mapping specification workbook from the reference template.

The template is opened read-only in memory and the result is saved to the job folder
(``mapping_specification.xlsx``). The template file is never written. Sheets are bound
to services by the workbook profile. If the profile binds nothing in this package,
one cloned mapping sheet is generated per mapping service instead. After writing, the
output's layout is compared with the template, and any difference is reported as a warning.
"""

from __future__ import annotations

import re
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.workbook.workbook import Workbook
from openpyxl.worksheet.copier import WorksheetCopy
from openpyxl.worksheet.worksheet import Worksheet

from app.config import Settings
from app.core.exceptions import AppError, NotFoundError
from app.core.logging import get_logger
from app.excel.fidelity import compare_layout
from app.excel.mapping_sheet import MappingSheetInput, MappingSheetWriter, SheetStats
from app.excel.profile import WorkbookProfile, load_profile, service_matches
from app.excel.record_sheet import write_record_sheet
from app.excel.revision_sheet import write_revision_sheet
from app.excel.translation_sheet import write_translation_sheet
from app.models.analysis import ExcelStatus, ReviewRound, ServiceRole, StructureAnalysis
from app.models.flow import FlowService
from app.models.mapping import ExcelGenerationResult, MappingAnalysisResult, MappingType
from app.parsers.mapping_rules import MappingRules, default_mapping_rules
from app.parsers.webmethods_parser import ParsedPackage
from app.services.artifact_store import ArtifactStore

logger = get_logger(__name__)

OUTPUT_NAME = "mapping_specification.xlsx"
_MAPPING_ROLES = (ServiceRole.IDOC_INBOUND, ServiceRole.IDOC_OUTBOUND, ServiceRole.DOCUMENT_MAP)


class ExcelTemplateError(AppError):
    code = "excel_template_error"
    status_code = 500


def _sheet_name(base: str, existing: list[str]) -> str:
    name = re.sub(r"[\[\]:*?/\\]", "_", base)[:31] or "Mapping"
    candidate, n = name, 2
    while candidate in existing:
        suffix = f"_{n}"
        candidate, n = name[: 31 - len(suffix)] + suffix, n + 1
    return candidate


def _clone(wb: Workbook, source: Worksheet, title: str) -> Worksheet:
    """Copy a sheet under a valid title (copy_worksheet would first name it '<title> Copy',
    which can exceed Excel's 31-character limit)."""
    target = wb.create_sheet(title)
    WorksheetCopy(source_worksheet=source, target_worksheet=target).copy_worksheet()
    target.freeze_panes = source.freeze_panes
    return target


def _find_service(services: dict[str, FlowService], pattern: str, warnings: list[str]) -> FlowService | None:
    """The service a profile pattern names. Several matches (typical when packages are uploaded
    together) give a deterministic choice plus a warning; the profile should then use the full
    namespace."""
    matches = sorted(ns for ns in services if service_matches(ns, pattern))
    if len(matches) > 1:
        warning = (
            f"Profile service '{pattern}' matches {len(matches)} services ({', '.join(matches)}); "
            f"used {matches[0]}. Put the full namespace in the workbook profile to choose another."
        )
        if warning not in warnings:
            warnings.append(warning)
    return services[matches[0]] if matches else None


def generate_workbook(
    *,
    template: Path,
    output: Path,
    profile: WorkbookProfile,
    analysis: MappingAnalysisResult,
    parsed: ParsedPackage,
    structure: StructureAnalysis | None,
    reviews: list[ReviewRound],
    rules: MappingRules,
    generator: str,
) -> ExcelGenerationResult:
    if not template.is_file():
        raise ExcelTemplateError(f"Excel template not found: {template}")
    if output.resolve() == template.resolve():
        raise ExcelTemplateError("Output path must differ from the template")
    wb: Workbook = load_workbook(template)
    services = {s.namespace: s for s in parsed.flow_services}
    definitions = {d.name: d for d in analysis.mappings}
    documents = {d.namespace: d for d in parsed.document_types if d.namespace}
    stats: list[SheetStats] = []
    warnings: list[str] = []

    def find_service(pattern: str) -> FlowService | None:
        return _find_service(services, pattern, warnings)

    def mapping_input(service: FlowService | None, pattern: str, **kw: object) -> MappingSheetInput:
        definition = definitions.get(service.namespace) if service else None
        return MappingSheetInput(
            analysis=analysis,
            service=service,
            definition=definition,
            target_documents=documents,
            missing_service=None if (service and definition) else pattern,
            **kw,  # type: ignore[arg-type]
        )

    template_sheet = profile.mapping_template_sheet
    if template_sheet not in wb.sheetnames:
        raise ExcelTemplateError(f"Template has no sheet '{template_sheet}'")
    pristine = _clone(wb, wb[template_sheet], "_template_")  # untouched copy, cloned for unbound services

    bound = [(b, find_service(b.service)) for b in profile.mapping_sheets if b.sheet in wb.sheetnames]
    any_bound = any(service is not None for _, service in bound)
    for binding, service in bound:
        writer = MappingSheetWriter(wb[binding.sheet], profile.mapping_layout)
        stats.append(
            writer.write(
                mapping_input(
                    service,
                    binding.service,
                    upstream_patterns=binding.upstream_services,
                    control=binding.control_section,
                    data_section_title=binding.data_section_title,
                )
            )
        )

    if not any_bound:
        # The profile does not describe this package: one generic sheet per mapping service.
        roles = {p.namespace: p.role for p in structure.services} if structure else {}
        for definition in analysis.mappings:
            if roles and roles.get(definition.name) not in _MAPPING_ROLES:
                continue
            if not any(m.mapping_type is not MappingType.UNMAPPED for m in definition.field_mappings):
                continue
            ws = _clone(wb, pristine, _sheet_name(definition.name.rsplit(":", 1)[-1], wb.sheetnames))
            ws["A1"] = definition.name
            writer = MappingSheetWriter(ws, profile.mapping_layout)
            stats.append(writer.write(mapping_input(services.get(definition.name), definition.name)))
        warnings.append("No profile binding matched this package; generated one sheet per mapping service")
    wb.remove(pristine)

    for record in profile.record_sheets:
        if record.sheet in wb.sheetnames:
            stats.append(write_record_sheet(wb[record.sheet], record, find_service(record.service), rules))
    if profile.translation and profile.translation.sheet in wb.sheetnames:
        stats.append(
            write_translation_sheet(
                wb[profile.translation.sheet], profile.translation, analysis.translation_objects
            )
        )
    mapped = [m for m in analysis.all_field_mappings if m.mapping_type is not MappingType.UNMAPPED]
    if profile.revisions and profile.revisions.sheet in wb.sheetnames:
        summary = (
            f"Generated from package {analysis.package_name or '?'}: {len(mapped)} mappings, "
            f"{sum(1 for m in mapped if m.requires_review)} requiring review, "
            f"{len(analysis.chains)} end-to-end lineage rows"
        )
        stats.append(
            write_revision_sheet(
                wb[profile.revisions.sheet],
                profile.revisions,
                title=f"{analysis.package_name or 'Package'} mapping specification",
                reference=analysis.job_id,
                summary=summary,
                generator=generator,
                reviews=reviews,
            )
        )

    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(".tmp.xlsx")
    wb.save(tmp)
    tmp.replace(output)

    header_rows = {b.sheet: profile.mapping_layout.header_rows for b in profile.mapping_sheets}
    header_rows.update({r.sheet: r.header_rows for r in profile.record_sheets})
    regenerated = {profile.translation.sheet} if profile.translation else set()
    fidelity = compare_layout(template, output, header_rows, regenerated=regenerated)
    warnings += [w for s in stats for w in s.warnings]
    warnings += [f"Layout differs from template: {issue}" for issue in fidelity]
    return ExcelGenerationResult(
        job_id=analysis.job_id,
        output_path=output,
        template_path=template,
        sheets_written=[s.sheet for s in stats],
        rows_written=sum(s.rows for s in stats),
        review_flagged_rows=sum(s.review_rows for s in stats),
        warnings=warnings,
    )


class ExcelService:
    """Adapter used by the workflow's excel_generation node and the export endpoint."""

    def __init__(
        self, settings: Settings, artifacts: ArtifactStore, rules: MappingRules | None = None
    ) -> None:
        self.settings = settings
        self.artifacts = artifacts
        self.rules = rules or default_mapping_rules()

    def output_path(self, job_id: str) -> Path:
        return self.artifacts.storage.job_dir(job_id) / OUTPUT_NAME

    def generate(
        self,
        job_id: str,
        analysis: MappingAnalysisResult,
        *,
        structure: StructureAnalysis | None = None,
        reviews: list[ReviewRound] | None = None,
    ) -> ExcelGenerationResult:
        profile = load_profile(self.settings.excel_profile_path)
        result = generate_workbook(
            template=self.settings.excel_template_path,
            output=self.output_path(job_id),
            profile=profile,
            analysis=analysis,
            parsed=self.artifacts.parsed_package(job_id),
            structure=structure,
            reviews=reviews or [],
            rules=self.rules,
            generator=profile.generator_name,
        )
        logger.info(
            "excel_generated",
            job_id=job_id,
            sheets=len(result.sheets_written),
            rows=result.rows_written,
            review_rows=result.review_flagged_rows,
            warnings=len(result.warnings),
        )
        return result

    def __call__(
        self,
        job_id: str,
        analysis: MappingAnalysisResult,
        structure: StructureAnalysis | None,
        reviews: list[ReviewRound],
    ) -> ExcelStatus:
        try:
            result = self.generate(job_id, analysis, structure=structure, reviews=reviews)
        except AppError as exc:
            # The mappings and their review stay valid; only the workbook could not be produced.
            logger.warning("excel_generation_failed", job_id=job_id, code=exc.code)
            return ExcelStatus(generated=False, message=f"Excel not generated: {exc.message}")
        message = (
            f"{len(result.sheets_written)} sheets, {result.rows_written} rows, "
            f"{result.review_flagged_rows} requiring review"
        )
        if result.warnings:
            message += f"; {len(result.warnings)} warning(s): " + " | ".join(result.warnings[:5])
        return ExcelStatus(generated=True, output_file=str(result.output_path.name), message=message)

    def existing_output(self, job_id: str) -> Path:
        path = self.output_path(job_id)
        if not path.is_file():
            raise NotFoundError(f"Job '{job_id}' has no generated workbook yet")
        return path
