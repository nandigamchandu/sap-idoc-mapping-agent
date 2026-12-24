"""Conditional routing between workflow nodes."""

from __future__ import annotations

from collections.abc import Callable

from langgraph.graph import END

from app.graph.state import WorkflowState
from app.models.workflow_state import WorkflowStage


def continue_unless_failed(next_stage: WorkflowStage) -> Callable[[WorkflowState], str]:
    def route(state: WorkflowState) -> str:
        return END if state.get("failed") else next_stage.value

    route.__name__ = f"to_{next_stage.value}"
    return route


def after_validation(require_human_review: bool) -> Callable[[WorkflowState], str]:
    """Pause for a human only when validation flags something and review is required."""

    def route(state: WorkflowState) -> str:
        if state.get("failed"):
            return END
        validation = state.get("validation")
        if require_human_review and validation is not None and validation.review_required:
            return WorkflowStage.HUMAN_REVIEW.value
        return WorkflowStage.EXCEL_GENERATION.value

    return route


def after_review(state: WorkflowState) -> str:
    """Another review round until the reviewer finalizes or nothing is pending."""
    if state.get("failed"):
        return END
    if state.get("review_finalized"):
        return WorkflowStage.EXCEL_GENERATION.value
    return WorkflowStage.HUMAN_REVIEW.value
