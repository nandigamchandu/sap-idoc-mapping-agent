"""Workflow assembly.

    START → zip_extraction → package_classification → artifact_parsing → structure_analysis
          → mapping_extraction → mapping_interpretation → mapping_validation
          → [human_review ⟲] → excel_generation → END

Any failed stage routes to END. ``human_review`` pauses the graph with
``interrupt()``; the checkpointer persists the paused state so review can resume
after a restart.
"""

from __future__ import annotations

from itertools import pairwise

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.graph.edges import after_review, after_validation, continue_unless_failed
from app.graph.nodes import WorkflowDeps, build_nodes
from app.graph.state import WorkflowState
from app.models.workflow_state import WorkflowStage as S

LINEAR = [
    S.ZIP_EXTRACTION,
    S.PACKAGE_CLASSIFICATION,
    S.ARTIFACT_PARSING,
    S.STRUCTURE_ANALYSIS,
    S.MAPPING_EXTRACTION,
    S.MAPPING_INTERPRETATION,
    S.MAPPING_VALIDATION,
]


def build_workflow(
    deps: WorkflowDeps, checkpointer: BaseCheckpointSaver[str] | None = None
) -> CompiledStateGraph[WorkflowState, None, WorkflowState, WorkflowState]:
    graph: StateGraph[WorkflowState, None, WorkflowState, WorkflowState] = StateGraph(WorkflowState)
    for stage, node in build_nodes(deps).items():
        graph.add_node(stage.value, node)  # type: ignore[call-overload]

    graph.add_edge(START, S.ZIP_EXTRACTION.value)
    for current, nxt in pairwise(LINEAR):
        graph.add_conditional_edges(current.value, continue_unless_failed(nxt), [nxt.value, END])
    graph.add_conditional_edges(
        S.MAPPING_VALIDATION.value,
        after_validation(deps.settings.require_human_review),
        [S.HUMAN_REVIEW.value, S.EXCEL_GENERATION.value, END],
    )
    graph.add_conditional_edges(
        S.HUMAN_REVIEW.value, after_review, [S.HUMAN_REVIEW.value, S.EXCEL_GENERATION.value, END]
    )
    graph.add_edge(S.EXCEL_GENERATION.value, END)
    return graph.compile(checkpointer=checkpointer)
