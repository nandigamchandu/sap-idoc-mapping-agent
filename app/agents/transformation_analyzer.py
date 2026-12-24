"""LLM interpretation of complex transformations: plain-language descriptions only.

The LLM never creates or changes a mapping. For transformation and lookup rows it
writes an explanation, which is stored as an ``AIAnnotation`` (status
``unreviewed``) beside the deterministic mapping. Guardrails:

* Output must be a JSON object validated by :class:`TransformationDescription`
  (one retry on invalid output).
* Grounding: every field-like token in the description and every
  ``referenced_fields`` entry must appear verbatim in the evidence given to the
  model. Otherwise the description is rejected and not stored. Field-like means
  paths, service names, ALL_CAPS / camelCase identifiers and quoted values.
* The prompt contains only the expression, so one description is valid for every
  row sharing it. Identical expressions are interpreted once (most frequently used
  first), capped per job, and cached on disk.
* Failures (LLM unreachable, timeouts) are recorded and never fail the workflow.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.logging import get_logger
from app.llm.prompts import load_prompt
from app.llm.provider_factory import LLMProvider
from app.models.analysis import InterpretationSummary
from app.models.mapping import AIAnnotation, FieldMapping, MappingAnalysisResult, MappingType

logger = get_logger(__name__)

SYSTEM_PROMPT = "transformation_description_system"
USER_PROMPT = "transformation_description_user"
_INTERPRETED_TYPES = (MappingType.TRANSFORMATION, MappingType.LOOKUP)
_MAX_EXPRESSION_CHARS = 1500
_MAX_CONSECUTIVE_FAILURES = 3

_PATH_TOKEN = re.compile(r"[\w.$%@*\-\[\]]+(?:[/:][\w.$%@*\-\[\]]+)+")
_CAPS_TOKEN = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b")
_CAMEL_TOKEN = re.compile(r"\b[a-zA-Z]+[a-z0-9]*[A-Z][A-Za-z0-9_]*\b")
_QUOTED = re.compile(r"'([^']{1,60})'|\"([^\"]{1,60})\"")
_SNAKE_TOKEN = re.compile(r"\b[A-Za-z]+_[A-Za-z0-9_]+\b")


class TransformationDescription(BaseModel):
    """The only shape accepted from the LLM."""

    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, max_length=600)
    referenced_fields: list[str] = Field(default_factory=list, max_length=20)


def prompt_version() -> str:
    text = load_prompt(SYSTEM_PROMPT) + "\n" + load_prompt(USER_PROMPT)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def ungrounded_tokens(text: str, referenced: list[str], corpus: str) -> list[str]:
    """Field-like tokens in the LLM output that do not occur in the evidence corpus."""
    candidates: set[str] = set(r.strip() for r in referenced if r.strip())
    for pattern in (_PATH_TOKEN, _CAPS_TOKEN, _CAMEL_TOKEN, _SNAKE_TOKEN):
        candidates.update(m.group(0).strip(".,;") for m in pattern.finditer(text))
    for match in _QUOTED.finditer(text):
        candidates.add(match.group(1) or match.group(2))
    return sorted(c for c in candidates if c and c not in corpus)


def _parse(content: Any) -> TransformationDescription:
    text = content if isinstance(content, str) else json.dumps(content)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in response")
    return TransformationDescription.model_validate_json(text[start : end + 1])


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
        self._consecutive_call_failures = 0

    def _key(self, expression: str) -> str:
        basis = f"{self.version}|{self.provider.name.value}|{self.provider.model_name}|{expression}"
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()

    async def interpret(self, analysis: MappingAnalysisResult) -> InterpretationSummary:
        summary = InterpretationSummary(
            enabled=True, provider=self.provider.name.value, model=self.provider.model_name
        )
        groups: dict[str, list[FieldMapping]] = defaultdict(list)
        for m in analysis.all_field_mappings:
            if m.mapping_type in _INTERPRETED_TYPES and m.expression and m.ai_description is None:
                groups[m.expression].append(m)
        ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
        summary.candidate_expressions = len(ordered)
        summary.skipped_over_limit = max(0, len(ordered) - self.max_items)

        for done, (expression, rows) in enumerate(ordered[: self.max_items]):
            if self._consecutive_call_failures >= _MAX_CONSECUTIVE_FAILURES:
                remaining = min(len(ordered), self.max_items) - done
                summary.failed += remaining
                summary.warnings.append(
                    f"Stopped after {_MAX_CONSECUTIVE_FAILURES} consecutive LLM failures; "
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
        for attempt in (1, 2):
            try:
                response = await model.ainvoke(messages)
                self._consecutive_call_failures = 0
                return _parse(response.content)
            except (ValidationError, ValueError) as exc:
                if attempt == 2:
                    summary.failed += 1
                    logger.warning("llm_invalid_output", error_type=type(exc).__name__)
                    return None
            except Exception as exc:  # noqa: BLE001 - provider SDKs raise heterogeneous errors
                self._consecutive_call_failures += 1
                summary.failed += 1
                message = f"LLM call failed: {type(exc).__name__}"
                if message not in summary.warnings:
                    summary.warnings.append(message)
                logger.warning("llm_call_failed", error_type=type(exc).__name__)
                return None
        return None

    @staticmethod
    def _user_prompt(row: FieldMapping) -> str:
        expression = row.expression or ""
        if len(expression) > _MAX_EXPRESSION_CHARS:
            expression = expression[:_MAX_EXPRESSION_CHARS] + "…"
        return load_prompt(USER_PROMPT).format(mapping_type=row.mapping_type.value, expression=expression)

    def _apply(
        self, row: FieldMapping, result: TransformationDescription, summary: InterpretationSummary
    ) -> bool:
        corpus = " ".join(
            [row.target_field, row.condition or "", row.expression or "", row.mapping_type.value]
        )
        unknown = ungrounded_tokens(result.description, result.referenced_fields, corpus)
        if unknown:
            summary.rejected += 1
            note = f"AI description rejected: mentions {', '.join(unknown[:5])} not present in the evidence"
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
