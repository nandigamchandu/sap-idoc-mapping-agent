"""Shared typed state of the analysis workflow.

The state carries compact, typed stage results. Large artifacts (the mapping
analysis, the parsed package) live in the job's ArtifactStore, so checkpoints
stay small. Lists annotated with ``operator.add`` accumulate across nodes.
"""

from __future__ import annotations

import inspect
import operator
from enum import Enum
from typing import Annotated, TypedDict

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pydantic import BaseModel

from app.models import analysis, document, mapping, package, workflow_state
from app.models.analysis import (
    ExcelStatus,
    ExtractionSummary,
    InterpretationSummary,
    PackageClassification,
    ParseSummary,
    ReviewRound,
    StructureAnalysis,
    ValidationReport,
)
from app.models.workflow_state import StageError, StageEvent


class WorkflowState(TypedDict, total=False):
    job_id: str
    classification: PackageClassification
    parse_summary: ParseSummary
    structure: StructureAnalysis
    extraction: ExtractionSummary
    interpretation: InterpretationSummary
    validation: ValidationReport
    review_rounds: Annotated[list[ReviewRound], operator.add]
    review_finalized: bool
    excel: ExcelStatus
    failed: bool
    errors: Annotated[list[StageError], operator.add]
    history: Annotated[list[StageEvent], operator.add]


def _state_types() -> list[tuple[str, str]]:
    """Every Pydantic model / enum that can appear in checkpointed state (serializer allow-list)."""
    allowed: list[tuple[str, str]] = []
    for module in (analysis, document, mapping, package, workflow_state):
        for name, obj in vars(module).items():
            if (
                inspect.isclass(obj)
                and obj.__module__ == module.__name__
                and issubclass(obj, BaseModel | Enum)
            ):
                allowed.append((module.__name__, name))
    return sorted(allowed)


def make_serializer() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=_state_types())
