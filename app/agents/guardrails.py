"""Guardrails for LLM use. Every rule that limits what the LLM may do or say lives here.

The LLM only writes plain-language descriptions of deterministic mappings. It never
creates, changes or validates a mapping. These guardrails enforce that:

1. **Scope**: only ``transformation`` and ``lookup`` rows with an expression are sent,
   and never rows that already have a description (:func:`is_eligible`).
2. **Input**: the prompt holds only the expression, truncated to
   :data:`MAX_EXPRESSION_CHARS` (:func:`bounded_expression`), so the model cannot borrow
   names from row context and one description is valid for every row sharing it.
3. **Output shape**: the reply must be a single JSON object matching
   :class:`TransformationDescription` (:func:`parse_llm_output`). Invalid output gets
   :data:`MAX_OUTPUT_ATTEMPTS` tries in total, then nothing is stored.
4. **Grounding**: every field-like token in the description and every
   ``referenced_fields`` entry must appear verbatim in the evidence
   (:func:`check_grounding`). Otherwise the description is rejected and the row gets a
   note (:func:`rejection_note`). Field-like means paths, service names, ALL_CAPS,
   camelCase and snake_case identifiers, and quoted values.
5. **Robustness**: after :data:`MAX_CONSECUTIVE_FAILURES` failed calls in a row, no more
   calls are made for the job (:class:`FailureBreaker`). An LLM outage never fails the
   workflow.
6. **Status**: accepted descriptions are stored as ``unreviewed`` AI annotations;
   only a person can accept them. Whether a *mapping* is auto-verified is decided
   deterministically in ``validation_agent`` (AI output never auto-verifies anything).
"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.mapping import FieldMapping, MappingType

# --- limits ------------------------------------------------------------------------------------

INTERPRETED_TYPES = (MappingType.TRANSFORMATION, MappingType.LOOKUP)
MAX_EXPRESSION_CHARS = 1500
MAX_OUTPUT_ATTEMPTS = 2
MAX_CONSECUTIVE_FAILURES = 3

# --- 1. scope ----------------------------------------------------------------------------------


def is_eligible(row: FieldMapping) -> bool:
    """Whether a mapping row may be sent to the LLM at all."""
    return row.mapping_type in INTERPRETED_TYPES and bool(row.expression) and row.ai_description is None


# --- 2. input ----------------------------------------------------------------------------------


def bounded_expression(expression: str | None) -> str:
    """The expression as sent to the model: nothing else from the row, length-capped."""
    text = expression or ""
    return text if len(text) <= MAX_EXPRESSION_CHARS else text[:MAX_EXPRESSION_CHARS] + "…"


# --- 3. output shape ---------------------------------------------------------------------------


class TransformationDescription(BaseModel):
    """The only shape accepted from the LLM."""

    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, max_length=600)
    referenced_fields: list[str] = Field(default_factory=list, max_length=20)


def parse_llm_output(content: Any) -> TransformationDescription:
    """Validate the model reply. Raises ``ValueError`` / ``ValidationError`` if it doesn't fit."""
    text = content if isinstance(content, str) else json.dumps(content)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in response")
    return TransformationDescription.model_validate_json(text[start : end + 1])


# --- 4. grounding ------------------------------------------------------------------------------

_PATH_TOKEN = re.compile(r"[\w.$%@*\-\[\]]+(?:[/:][\w.$%@*\-\[\]]+)+")
_CAPS_TOKEN = re.compile(r"\b[A-Z][A-Z0-9_]{2,}\b")
_CAMEL_TOKEN = re.compile(r"\b[a-zA-Z]+[a-z0-9]*[A-Z][A-Za-z0-9_]*\b")
_SNAKE_TOKEN = re.compile(r"\b[A-Za-z]+_[A-Za-z0-9_]+\b")
_QUOTED = re.compile(r"'([^']{1,60})'|\"([^\"]{1,60})\"")


def ungrounded_tokens(text: str, referenced: list[str], corpus: str) -> list[str]:
    """Field-like tokens in the LLM output that do not occur in the evidence corpus."""
    candidates: set[str] = {r.strip() for r in referenced if r.strip()}
    for pattern in (_PATH_TOKEN, _CAPS_TOKEN, _CAMEL_TOKEN, _SNAKE_TOKEN):
        candidates.update(m.group(0).strip(".,;") for m in pattern.finditer(text))
    for match in _QUOTED.finditer(text):
        candidates.add(match.group(1) or match.group(2))
    return sorted(c for c in candidates if c and c not in corpus)


def evidence_corpus(row: FieldMapping) -> str:
    """What a description of this row may mention."""
    return " ".join([row.target_field, row.condition or "", row.expression or "", row.mapping_type.value])


def check_grounding(row: FieldMapping, result: TransformationDescription) -> list[str]:
    """Tokens the description invents for this row; empty means it is grounded."""
    return ungrounded_tokens(result.description, result.referenced_fields, evidence_corpus(row))


def rejection_note(unknown: list[str]) -> str:
    return f"AI description rejected: mentions {', '.join(unknown[:5])} not present in the evidence"


# --- 5. robustness -----------------------------------------------------------------------------


class FailureBreaker:
    """Stops calling the LLM after too many failed calls in a row (outage, timeouts)."""

    def __init__(self, limit: int = MAX_CONSECUTIVE_FAILURES) -> None:
        self.limit = limit
        self._consecutive = 0

    @property
    def open(self) -> bool:
        return self._consecutive >= self.limit

    def record_success(self) -> None:
        self._consecutive = 0

    def record_failure(self) -> None:
        self._consecutive += 1
