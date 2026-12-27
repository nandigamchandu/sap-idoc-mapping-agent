"""LLM guardrails in isolation (no model involved)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.agents.guardrails import (
    MAX_CONSECUTIVE_FAILURES,
    MAX_EXPRESSION_CHARS,
    FailureBreaker,
    TransformationDescription,
    bounded_expression,
    check_grounding,
    is_eligible,
    parse_llm_output,
    rejection_note,
)
from app.models.mapping import AIAnnotation, Evidence, FieldMapping, MappingType

EXPR = "pub.string:tokenize(inString=Header/ItemID/ID, delim='-').valueList[1]"


def _row(mapping_type: MappingType = MappingType.TRANSFORMATION, expression: str = EXPR) -> FieldMapping:
    return FieldMapping(
        target_field="MARC/SKU",
        mapping_type=mapping_type,
        expression=expression,
        confidence=1.0,
        evidence=[Evidence(source_file="f.xml", extractor="t")],
        # satisfy each type's required fields so every type can be built
        source_field="Header/ItemID/ID",
        constant_value="N",
        translation_object="UOM",
    )


def test_scope_only_transformations_and_lookups_with_an_expression() -> None:
    assert is_eligible(_row())
    assert is_eligible(_row(MappingType.LOOKUP))
    for other in (MappingType.DIRECT, MappingType.CONSTANT, MappingType.TRANSLATION, MappingType.UNMAPPED):
        assert not is_eligible(_row(other))
    assert not is_eligible(_row().model_copy(update={"expression": None}))
    described = _row()
    described.ai_description = AIAnnotation(description="x", provider="p", model="m", prompt_version="v")
    assert not is_eligible(described)


def test_input_is_length_capped() -> None:
    assert bounded_expression(EXPR) == EXPR
    long = "x" * (MAX_EXPRESSION_CHARS + 10)
    assert bounded_expression(long) == "x" * MAX_EXPRESSION_CHARS + "…"
    assert bounded_expression(None) == ""


def test_output_must_be_the_expected_json_object() -> None:
    reply = 'Sure! {"description": "Splits the ID.", "referenced_fields": ["Header/ItemID/ID"]}'
    expected = TransformationDescription(description="Splits the ID.", referenced_fields=["Header/ItemID/ID"])
    assert parse_llm_output(reply) == expected
    with pytest.raises(ValueError, match="no JSON"):
        parse_llm_output("no json here")
    with pytest.raises(ValidationError):
        parse_llm_output('{"description": "x", "invented_extra_key": 1}')
    with pytest.raises(ValidationError):
        parse_llm_output('{"description": ""}')


def test_grounding_rejects_invented_names() -> None:
    row = _row()
    grounded = TransformationDescription(
        description="Takes the second part of Header/ItemID/ID split on '-'.",
        referenced_fields=["Header/ItemID/ID"],
    )
    assert check_grounding(row, grounded) == []
    invented = TransformationDescription(
        description="Looks up MATNR in the MaterialMaster table.", referenced_fields=["Header/Plant"]
    )
    unknown = check_grounding(row, invented)
    assert set(unknown) == {"Header/Plant", "MATNR", "MaterialMaster"}
    assert rejection_note(unknown).startswith("AI description rejected: mentions ")


def test_failure_breaker_opens_after_consecutive_failures_only() -> None:
    breaker = FailureBreaker()
    for _ in range(MAX_CONSECUTIVE_FAILURES - 1):
        breaker.record_failure()
    breaker.record_success()  # a success resets the count
    for _ in range(MAX_CONSECUTIVE_FAILURES - 1):
        breaker.record_failure()
    assert not breaker.open
    breaker.record_failure()
    assert breaker.open
