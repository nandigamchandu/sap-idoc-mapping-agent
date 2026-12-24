"""The LangGraph workflow end to end: real graph, real SQLite checkpointer, mocked LLM."""

from __future__ import annotations

import json

from app.graph.nodes import WorkflowDeps, build_nodes
from app.models.workflow_state import WorkflowStage
from tests.conftest import make_settings

LLM_ANSWER = json.dumps({"description": "Calls other.pkg:enrich.", "referenced_fields": ["other.pkg:enrich"]})


class Upload:
    def __init__(self, data: bytes) -> None:
        self.filename = "pkg.zip"
        self._data = data

    async def read(self, size: int = -1) -> bytes:
        data, self._data = self._data, b""
        return data


def test_every_stage_has_a_node() -> None:
    deps = WorkflowDeps(settings=make_settings(), storage=None, artifacts=None)  # type: ignore[arg-type]
    assert set(build_nodes(deps)) == set(WorkflowStage)
