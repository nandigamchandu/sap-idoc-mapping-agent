"""LangGraph nodes: one per workflow responsibility.

Each node is a thin adapter: it loads what it needs from the ArtifactStore,
calls a deterministic parser or agent, saves artifacts and returns a compact
state update. A shared wrapper records stage timing and current stage, and
turns exceptions into stage errors (``failed=True``) so routing can stop the
graph cleanly. LangGraph's own interrupt signal is re-raised untouched.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from langgraph.errors import GraphBubbleUp
from langgraph.types import interrupt

from app.agents.mapping_analyzer import compose_chains
from app.agents.review_handler import apply_review, pending_review
from app.agents.structure_analyzer import analyze_structure
from app.agents.transformation_analyzer import TransformationInterpreter
from app.agents.validation_agent import validate_mappings
from app.config import Settings
from app.core.exceptions import AppError
from app.core.logging import get_logger
from app.graph.state import WorkflowState
from app.llm.provider_factory import LLMProvider
from app.models.analysis import (
    ExcelStatus,
    ExtractionSummary,
    InterpretationSummary,
    PackageClassification,
    PackageSummary,
    ParseSummary,
    ReviewRound,
    ReviewSubmission,
    StructureAnalysis,
)
from app.models.mapping import MappingAnalysisResult, MappingType
from app.models.package import ArtifactKind
from app.models.workflow_state import StageError, StageEvent, WorkflowStage
from app.parsers.mapping_rules import MappingRules, default_mapping_rules
from app.parsers.webmethods_parser import extract_mappings
from app.services.artifact_store import ArtifactStore
from app.services.package_service import JobStorage

logger = get_logger(__name__)

Update = dict[str, Any]


class ExcelGenerator(Protocol):
    def __call__(
        self,
        job_id: str,
        analysis: MappingAnalysisResult,
        structure: StructureAnalysis | None,
        reviews: list[ReviewRound],
    ) -> ExcelStatus: ...


def no_excel_generator(
    job_id: str,
    analysis: MappingAnalysisResult,
    structure: StructureAnalysis | None,
    reviews: list[ReviewRound],
) -> ExcelStatus:
    return ExcelStatus(generated=False, message="No Excel generator configured")


@dataclass
class WorkflowDeps:
    settings: Settings
    storage: JobStorage
    artifacts: ArtifactStore
    llm: LLMProvider | None = None
    rules: MappingRules = field(default_factory=default_mapping_rules)
    excel: ExcelGenerator = no_excel_generator


# --- stage wrapper --------------------------------------------------------------------------------


def _stage(stage: WorkflowStage, deps: WorkflowDeps) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        def begin(state: WorkflowState) -> datetime:
            deps.storage.update_record(state["job_id"], current_stage=stage)
            return datetime.now(UTC)

        def finish(update: Update | None, started: datetime) -> Update:
            update = dict(update or {})
            event = StageEvent(
                stage=stage, status="completed", started_at=started, finished_at=datetime.now(UTC)
            )
            update["history"] = [*update.get("history", []), event]
            return update

        def fail(exc: Exception, started: datetime) -> Update:
            code = exc.code if isinstance(exc, AppError) else "internal_error"
            message = exc.message if isinstance(exc, AppError) else f"{type(exc).__name__}: {exc}"
            logger.error("workflow_stage_failed", stage=stage.value, code=code, error_type=type(exc).__name__)
            return {
                "failed": True,
                "errors": [StageError(stage=stage, code=code, message=message)],
                "history": [
                    StageEvent(
                        stage=stage,
                        status="failed",
                        started_at=started,
                        finished_at=datetime.now(UTC),
                        message=message,
                    )
                ],
            }

        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def run_async(state: WorkflowState) -> Update:
                started = begin(state)
                try:
                    return finish(await fn(state), started)
                except GraphBubbleUp:
                    raise
                except Exception as exc:  # noqa: BLE001 - converted to a stage error
                    return fail(exc, started)

            return run_async

        @functools.wraps(fn)
        def run(state: WorkflowState) -> Update:
            started = begin(state)
            try:
                return finish(fn(state), started)
            except GraphBubbleUp:
                raise
            except Exception as exc:  # noqa: BLE001 - converted to a stage error
                return fail(exc, started)

        return run

    return decorate


# --- nodes ----------------------------------------------------------------------------------------


def build_nodes(
    deps: WorkflowDeps,
) -> dict[WorkflowStage, Callable[[WorkflowState], Update | Awaitable[Update]]]:
    store, storage, settings = deps.artifacts, deps.storage, deps.settings

    @_stage(WorkflowStage.ZIP_EXTRACTION, deps)
    def zip_extraction(state: WorkflowState) -> Update:
        job_id = state["job_id"]
        if not storage.extracted_exists(job_id):
            raise AppError("Package files are not available; upload the package again")
        store.inventory(job_id)  # raises if missing
        return {}

    @_stage(WorkflowStage.PACKAGE_CLASSIFICATION, deps)
    def package_classification(state: WorkflowState) -> Update:
        inventory = store.inventory(state["job_id"])
        included = {p.package_name for p in inventory.packages}
        kinds = inventory.count_by_kind()
        return {
            "classification": PackageClassification(
                packages=[
                    PackageSummary(
                        name=p.package_name,
                        version=p.version,
                        build=p.build,
                        dependencies=p.dependencies,
                        missing_dependencies=[d for d in p.dependencies if d not in included],
                    )
                    for p in inventory.packages
                ],
                artifact_counts=kinds,
                status_counts=inventory.count_by_status(),
                flow_service_count=kinds.get(ArtifactKind.FLOW_SERVICE.value, 0),
                document_type_count=kinds.get(ArtifactKind.DOCUMENT_TYPE.value, 0),
                warnings=inventory.warnings,
            )
        }

    @_stage(WorkflowStage.ARTIFACT_PARSING, deps)
    def artifact_parsing(state: WorkflowState) -> Update:
        parsed = store.parsed_package(state["job_id"])
        return {
            "parse_summary": ParseSummary(
                document_types=len(parsed.document_types),
                flow_services=len(parsed.flow_services),
                idocs=len(parsed.idocs),
                failures=[f"{f.source_file}: {f.message}" for f in parsed.failures],
            )
        }

    @_stage(WorkflowStage.STRUCTURE_ANALYSIS, deps)
    def structure_analysis(state: WorkflowState) -> Update:
        return {"structure": analyze_structure(store.parsed_package(state["job_id"]))}

    @_stage(WorkflowStage.MAPPING_EXTRACTION, deps)
    def mapping_extraction(state: WorkflowState) -> Update:
        job_id = state["job_id"]
        analysis = extract_mappings(store.parsed_package(job_id), deps.rules)
        analysis.job_id = job_id
        analysis.chains = compose_chains(analysis, state["structure"])
        store.save_extraction(job_id, analysis)
        store.save_mappings(job_id, analysis)
        rows = analysis.all_field_mappings
        unmapped = sum(1 for m in rows if m.mapping_type is MappingType.UNMAPPED)
        return {
            "extraction": ExtractionSummary(
                services_with_mappings=len(analysis.mappings),
                field_mappings=len(rows) - unmapped,
                unmapped_fields=unmapped,
                chained_mappings=len(analysis.chains),
                translation_objects=len(analysis.translation_objects),
            )
        }

    @_stage(WorkflowStage.MAPPING_INTERPRETATION, deps)
    async def mapping_interpretation(state: WorkflowState) -> Update:
        job_id = state["job_id"]
        if (
            not settings.llm_interpretation_enabled
            or deps.llm is None
            or settings.llm_max_interpretations == 0
        ):
            return {
                "interpretation": InterpretationSummary(
                    enabled=False, warnings=["LLM interpretation disabled"]
                )
            }
        analysis = store.load_mappings(job_id)
        interpreter = TransformationInterpreter(
            deps.llm,
            max_items=settings.llm_max_interpretations,
            cache=store.load_llm_cache(job_id),
            on_cache_update=lambda cache: store.save_llm_cache(job_id, cache),
        )
        summary = await interpreter.interpret(analysis)
        store.save_mappings(job_id, analysis)
        return {"interpretation": summary}

    @_stage(WorkflowStage.MAPPING_VALIDATION, deps)
    def mapping_validation(state: WorkflowState) -> Update:
        job_id = state["job_id"]
        analysis = store.load_mappings(job_id)
        report = validate_mappings(
            analysis,
            inventory_files={a.relative_path for a in store.inventory(job_id).artifacts},
            classification=state.get("classification"),
            min_confidence=settings.auto_verify_min_confidence,
        )
        store.save_mappings(job_id, analysis)
        return {"validation": report}

    @_stage(WorkflowStage.HUMAN_REVIEW, deps)
    def human_review(state: WorkflowState) -> Update:
        job_id = state["job_id"]
        analysis = store.load_mappings(job_id)
        pending = pending_review(analysis)
        validation = state.get("validation")
        # Everything above re-runs on resume, so it must stay side-effect free.
        raw = interrupt(
            {
                "job_id": job_id,
                "pending_mappings": len(pending),
                "unmapped_fields": validation.unmapped_fields if validation else 0,
                "blocking_reasons": validation.blocking_reasons if validation else [],
            }
        )
        submission = ReviewSubmission.model_validate(raw)
        review = apply_review(analysis, submission)
        analysis.chains = compose_chains(
            analysis, state["structure"]
        )  # rejected/corrected rows change lineage
        store.save_mappings(job_id, analysis)
        return {
            "review_rounds": [review],
            "review_finalized": submission.finalize or review.pending_after == 0,
        }

    @_stage(WorkflowStage.EXCEL_GENERATION, deps)
    def excel_generation(state: WorkflowState) -> Update:
        job_id = state["job_id"]
        status = deps.excel(
            job_id, store.load_mappings(job_id), state.get("structure"), state.get("review_rounds", [])
        )
        return {"excel": status}

    return {
        WorkflowStage.ZIP_EXTRACTION: zip_extraction,
        WorkflowStage.PACKAGE_CLASSIFICATION: package_classification,
        WorkflowStage.ARTIFACT_PARSING: artifact_parsing,
        WorkflowStage.STRUCTURE_ANALYSIS: structure_analysis,
        WorkflowStage.MAPPING_EXTRACTION: mapping_extraction,
        WorkflowStage.MAPPING_INTERPRETATION: mapping_interpretation,
        WorkflowStage.MAPPING_VALIDATION: mapping_validation,
        WorkflowStage.HUMAN_REVIEW: human_review,
        WorkflowStage.EXCEL_GENERATION: excel_generation,
    }
