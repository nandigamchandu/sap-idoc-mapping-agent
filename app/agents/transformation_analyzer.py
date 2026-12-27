"""LLM interpretation of complex transformations: plain-language descriptions only.

The LLM never creates or changes a mapping. For transformation and lookup rows it
writes an explanation, stored as an ``AIAnnotation`` (status ``unreviewed``) beside the
deterministic mapping. Identical expressions are interpreted once (most frequently used
first), capped per job, and cached on disk.

All guardrails (scope, input, output shape, grounding, failure breaker) are in
:mod:`app.agents.guardrails`.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import ValidationError

from app.agents.guardrails import (
    MAX_OUTPUT_ATTEMPTS,
    FailureBreaker,
    TransformationDescription,
    bounded_expression,
    check_grounding,
    is_eligible,
    parse_llm_output,
    rejection_note,
)
from app.core.logging import get_logger
from app.llm.prompts import load_prompt
from app.llm.provider_factory import LLMProvider
from app.models.analysis import InterpretationSummary
from app.models.mapping import AIAnnotation, FieldMapping, MappingAnalysisResult

logger = get_logger(__name__)

SYSTEM_PROMPT = "transformation_description_system"
USER_PROMPT = "transformation_description_user"


def prompt_version() -> str:
    text = load_prompt(SYSTEM_PROMPT) + "\n" + load_prompt(USER_PROMPT)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


class TransformationInterpreter:
    def __init__(
        self,
        provider: LLMProvider,
        *,
        max_items: int,
        cache: dict[str, dict[str, Any]] | None = None,
        on_cache_update: Callable[[dict[str, dict[str, Any]]], None] | None = None,
    ) -> None:
        self.provider = provider
        self.max_items = max_items
        self.cache = cache if cache is not None else {}
        self.on_cache_update = on_cache_update
        self.version = prompt_version()
        self._breaker = FailureBreaker()

    def _key(self, expression: str) -> str:
        basis = f"{self.version}|{self.provider.name.value}|{self.provider.model_name}|{expression}"
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()

    async def interpret(self, analysis: MappingAnalysisResult) -> InterpretationSummary:
        summary = InterpretationSummary(
            enabled=True, provider=self.provider.name.value, model=self.provider.model_name
        )
        groups: dict[str, list[FieldMapping]] = defaultdict(list)
        for m in analysis.all_field_mappings:
            if is_eligible(m) and m.expression:
                groups[m.expression].append(m)
        ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
        summary.candidate_expressions = len(ordered)
        summary.skipped_over_limit = max(0, len(ordered) - self.max_items)

        for done, (expression, rows) in enumerate(ordered[: self.max_items]):
            if self._breaker.open:
                remaining = min(len(ordered), self.max_items) - done
                summary.failed += remaining
                summary.warnings.append(
                    f"Stopped after {self._breaker.limit} consecutive LLM failures; "
                    f"{remaining} expression(s) not interpreted"
                )
                break
            key = self._key(expression)
            cached = self.cache.get(key)
            result: TransformationDescription | None
            if cached is not None:
                result = TransformationDescription.model_validate(cached)
                summary.from_cache += 1
            else:
                result = await self._ask(rows[0], summary)
                if result is None:
                    continue
                self.cache[key] = result.model_dump()
                if self.on_cache_update is not None:
                    self.on_cache_update(self.cache)
                summary.generated += 1
            for row in rows:
                if self._apply(row, result, summary):
                    summary.annotated_mappings += 1
        if summary.skipped_over_limit:
            summary.warnings.append(
                f"{summary.skipped_over_limit} distinct expressions not interpreted (LLM_MAX_INTERPRETATIONS)"
            )
        return summary

    async def _ask(
        self, row: FieldMapping, summary: InterpretationSummary
    ) -> TransformationDescription | None:
        model = self.provider.get_chat_model(json_mode=True)
        messages = [SystemMessage(load_prompt(SYSTEM_PROMPT)), HumanMessage(self._user_prompt(row))]
        for attempt in range(1, MAX_OUTPUT_ATTEMPTS + 1):
            try:
                response = await model.ainvoke(messages)
                self._breaker.record_success()
                return parse_llm_output(response.content)
            except (ValidationError, ValueError) as exc:
                if attempt == MAX_OUTPUT_ATTEMPTS:
                    summary.failed += 1
                    logger.warning("llm_invalid_output", error_type=type(exc).__name__)
                    return None
            except Exception as exc:  # noqa: BLE001 - provider SDKs raise heterogeneous errors
                self._breaker.record_failure()
                summary.failed += 1
                message = f"LLM call failed: {type(exc).__name__}"
                if message not in summary.warnings:
                    summary.warnings.append(message)
                logger.warning("llm_call_failed", error_type=type(exc).__name__)
                return None
        return None

    @staticmethod
    def _user_prompt(row: FieldMapping) -> str:
        return load_prompt(USER_PROMPT).format(
            mapping_type=row.mapping_type.value, expression=bounded_expression(row.expression)
        )

    def _apply(
        self, row: FieldMapping, result: TransformationDescription, summary: InterpretationSummary
    ) -> bool:
        unknown = check_grounding(row, result)
        if unknown:
            summary.rejected += 1
            note = rejection_note(unknown)
            if note not in row.notes:
                row.notes = [*row.notes, note]
            return False
        row.ai_description = AIAnnotation(
            description=result.description.strip(),
            provider=self.provider.name.value,
            model=self.provider.model_name,
            prompt_version=self.version,
        )
        return True
