"""Who takes the decisions: the configured LLM, or fixed rules when no LLM may be used."""

from __future__ import annotations

import json
from typing import Any, Protocol

from langchain_core.messages import AIMessage, BaseMessage, SystemMessage, ToolMessage

from app.agent.tools import MAX_TRACE, TOOL_SCHEMAS
from app.config import Settings
from app.core.exceptions import AppError
from app.llm.provider_factory import LLMProvider, create_llm_provider


class ApprovalNeededError(AppError):
    code = "llm_approval_needed"
    status_code = 403


def require_approval(settings: Settings) -> None:
    if not settings.llm_allow_package_data:
        raise ApprovalNeededError(
            "LLM_ALLOW_PACKAGE_DATA is not true. The agent sends flow steps and field names to the LLM; "
            "set it in .env once that is approved, or run without an LLM."
        )


class DecisionModel(Protocol):
    label: str

    async def next(self, system: str, messages: list[BaseMessage]) -> AIMessage: ...


class LLMModel:
    """Azure OpenAI or Ollama with native tool calling."""

    label = "agent"
    guided = True  # the runner does the fixed opening steps

    def __init__(self, provider: LLMProvider) -> None:
        self._model = provider.get_chat_model().bind_tools(TOOL_SCHEMAS)
        self.name = f"{provider.name.value}/{provider.model_name}"

    async def next(self, system: str, messages: list[BaseMessage]) -> AIMessage:
        reply = await self._model.ainvoke([SystemMessage(system), *messages])
        if not isinstance(reply, AIMessage):
            raise TypeError(f"Unexpected reply type {type(reply).__name__}")
        return reply


class RulesModel:
    """No LLM: walks the same tools and accepts what the flows prove; anything doubtful goes to review.

    It exists to test the loop and to give a baseline. It understands nothing.
    """

    label = "rules (no LLM)"
    name = "none"

    def __init__(self) -> None:
        self._step = 0
        self._packages: list[str] = []
        self._rows: list[str] = []

    async def next(self, system: str, messages: list[BaseMessage]) -> AIMessage:
        self._step += 1
        last = messages[-1]
        data = _payload(str(last.content)) if isinstance(last, ToolMessage) else {}
        if self._step == 1:
            return self._call("activate_skill", name="mapping-workflow")
        if self._step == 2:
            return self._call("analyze_rows")
        if self._step == 3:
            self._rows = [r["row"] for r in data.get("open_rows", [])]
            return self._call("activate_skill", name="field-lineage")
        if self._step == 4:
            return self._call("activate_skill", name="decision-rules")
        if self._step == 5:
            return self._call("activate_skill", name="dependencies")
        if self._step == 6:
            return self._call("find_missing")
        if "missing_packages" in data:
            self._packages = [p for p, s in data["missing_packages"].items() if any(s.values())]
        if "traced" in data:
            return self._call("save_decisions", decisions=[self._decide(t) for t in data["traced"]])
        if "next" in data:
            self._rows = data["next"]
        if self._rows:
            batch, self._rows = self._rows[:MAX_TRACE], []
            return self._call("trace_field", rows=batch)
        if "Workbook written" in str(last.content):
            missing = f" Missing packages: {', '.join(self._packages)}." if self._packages else ""
            return self._call("finish", summary=f"All rows decided by fixed rules, without an LLM.{missing}")
        return self._call("build_workbook")

    def _call(self, tool: str, /, **args: Any) -> AIMessage:
        return AIMessage("", tool_calls=[{"name": tool, "args": args, "id": f"call_{self._step}"}])

    @staticmethod
    def _decide(row: dict[str, Any]) -> dict[str, Any]:
        base = {"row": row["row"]}
        if row.get("missing_services"):
            names = ", ".join(row["missing_services"])
            return {**base, "outcome": "missing_dependency", "reason": f"The value comes from {names}"}
        notes = [n for c in row["candidates"] for n in c.get("notes", [])]
        doubts = [f for f in row.get("flags", []) if "disabled step" not in f] + notes
        if doubts:
            return {**base, "outcome": "needs_review", "reason": "; ".join(doubts)[:600]}
        if not row["candidates"]:
            return {**base, "outcome": "not_mapped", "reason": "No active step writes this field"}
        return {**base, "outcome": "accept_code", "reason": "Traced to the flow steps"}


def create_model(settings: Settings, use_llm: bool) -> DecisionModel:
    if not use_llm:
        return RulesModel()
    require_approval(settings)
    return LLMModel(create_llm_provider(settings))


def _payload(text: str) -> dict[str, Any]:
    start = text.find("{")
    if start < 0:
        return {}
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}
