"""LLM interpretation with a mocked chat model: guardrails, caching, limits, failures."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import BaseMessage

from app.agents.guardrails import ungrounded_tokens
from app.agents.transformation_analyzer import TransformationInterpreter
from app.llm.provider_factory import OllamaProvider
from app.models.mapping import (
    AIAnnotationStatus,
    Evidence,
    FieldMapping,
    MappingAnalysisResult,
    MappingDefinition,
    MappingType,
)
from tests.conftest import make_settings

EXPR_A = "pub.string:tokenize(inString=Header/ItemID/ID, delim='-').valueList[1]"
EXPR_B = "pub.date:getCurrentDateString(pattern='MMddyyyy').value"


SEEN: list[list[BaseMessage]] = []  # prompts received by RecordingModel
CALLS = {"failing": 0}


class RecordingModel(FakeListChatModel):
    """Fake chat model that also records the prompts it receives."""

    async def ainvoke(self, messages: Any, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        SEEN.append(list(messages))
        return await super().ainvoke(messages, *args, **kwargs)


class FailingModel(FakeListChatModel):
    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        CALLS["failing"] += 1
        raise ConnectionError("ollama down")


def _row(
    target: str, expression: str, mapping_type: MappingType = MappingType.TRANSFORMATION
) -> FieldMapping:
    return FieldMapping(
        target_field=target,
        mapping_type=mapping_type,
        expression=expression,
        confidence=1.0,
        evidence=[Evidence(source_file="f.xml", extractor="t")],
        condition="Header/Type = 'C'",
    )


def _analysis(*rows: FieldMapping) -> MappingAnalysisResult:
    return MappingAnalysisResult(
        job_id="j", mappings=[MappingDefinition(name="svc", source_file="f.xml", field_mappings=list(rows))]
    )


def _answer(description: str, refs: list[str] | None = None) -> str:
    return json.dumps({"description": description, "referenced_fields": refs or []})


def _interpreter(
    responses: list[str],
    *,
    max_items: int = 10,
    cache: dict[str, Any] | None = None,
    model: FakeListChatModel | None = None,
) -> TransformationInterpreter:
    provider = OllamaProvider(make_settings(), chat_model=model or RecordingModel(responses=responses))
    return TransformationInterpreter(provider, max_items=max_items, cache=cache)


async def test_grounded_description_is_annotated_but_unreviewed() -> None:
    rows = [_row("SKU_KEY1", EXPR_A), _row("SKUA/SKU_KEY1", EXPR_A)]
    analysis = _analysis(*rows)
    summary = await _interpreter(
        [_answer("Takes the second '-' separated part of ItemID.", ["Header/ItemID/ID"])]
    ).interpret(analysis)
    assert (summary.generated, summary.annotated_mappings, summary.rejected) == (1, 2, 0)
    for row in rows:
        assert row.ai_description is not None
        assert row.ai_description.status is AIAnnotationStatus.UNREVIEWED
        assert row.ai_description.model == "llama3.1" and row.ai_description.prompt_version
        # the mapping itself is untouched
        assert row.mapping_type is MappingType.TRANSFORMATION and row.expression == EXPR_A


async def test_prompt_contains_only_the_expression() -> None:
    SEEN.clear()
    await _interpreter([_answer("Splits ItemID.")]).interpret(_analysis(_row("SKU_KEY1", EXPR_A)))
    user_prompt = str(SEEN[0][1].content)
    assert EXPR_A in user_prompt
    assert "SKU_KEY1" not in user_prompt and "Header/Type" not in user_prompt


async def test_hallucinated_fields_are_rejected_and_noted() -> None:
    row = _row("SKU_KEY1", EXPR_A)
    summary = await _interpreter(
        [_answer("Maps MATNR from E1MARAM via table 'XYZ'.", ["E1MARAM/MATNR"])]
    ).interpret(_analysis(row))
    assert summary.rejected == 1 and row.ai_description is None
    assert any("AI description rejected" in n and "MATNR" in n for n in row.notes)


async def test_invalid_json_is_retried_once() -> None:
    row = _row("SKU_KEY1", EXPR_A)
    summary = await _interpreter(["not json at all", _answer("Splits ItemID by '-'.")]).interpret(
        _analysis(row)
    )
    assert summary.generated == 1 and row.ai_description is not None
    row2 = _row("X", EXPR_B)
    summary2 = await _interpreter(["nope", '{"description": ""}']).interpret(_analysis(row2))
    assert summary2.failed == 1 and row2.ai_description is None


async def test_identical_expressions_interpreted_once_most_used_first_and_capped() -> None:
    SEEN.clear()
    rows = [_row("A", EXPR_B), _row("B", EXPR_A), _row("C", EXPR_A)]
    summary = await _interpreter([_answer("Splits ItemID.")], max_items=1).interpret(_analysis(*rows))
    assert summary.candidate_expressions == 2 and summary.skipped_over_limit == 1
    assert len(SEEN) == 1 and EXPR_A in str(SEEN[0][1].content)
    assert rows[0].ai_description is None and rows[1].ai_description is not None
    assert "LLM_MAX_INTERPRETATIONS" in summary.warnings[0]


async def test_cache_is_used_instead_of_calling_the_llm() -> None:
    cache: dict[str, Any] = {}
    await _interpreter([_answer("Splits ItemID.")], cache=cache).interpret(_analysis(_row("A", EXPR_A)))
    assert len(cache) == 1
    CALLS["failing"] = 0
    summary = await _interpreter([], cache=cache, model=FailingModel(responses=["x"])).interpret(
        _analysis(_row("A", EXPR_A))
    )
    assert summary.from_cache == 1 and CALLS["failing"] == 0


async def test_llm_outage_stops_after_three_failures_and_never_raises() -> None:
    CALLS["failing"] = 0
    rows = [_row(f"T{i}", f"svc:op{i}(x='{i}').value") for i in range(6)]
    summary = await _interpreter([], model=FailingModel(responses=["x"])).interpret(_analysis(*rows))
    assert CALLS["failing"] == 3
    assert summary.failed == 6
    assert any("consecutive LLM failures" in w for w in summary.warnings)
    assert all(r.ai_description is None for r in rows)


async def test_only_transformation_and_lookup_rows_are_interpreted() -> None:
    direct = FieldMapping(
        target_field="A",
        source_field="x",
        mapping_type=MappingType.DIRECT,
        confidence=1.0,
        evidence=[Evidence(source_file="f", extractor="t")],
        expression="x",
    )
    summary = await _interpreter([]).interpret(_analysis(direct))
    assert summary.candidate_expressions == 0


def test_grounding_tokens() -> None:
    corpus = "pub.string:lookupTable(key=Org/materialGroup1, table=[['BW', 'CC']]).value"
    assert (
        ungrounded_tokens("Looks up materialGroup1: 'BW' becomes 'CC'.", ["Org/materialGroup1"], corpus) == []
    )
    assert ungrounded_tokens("Uses SAP_MATERIAL and plantCode.", [], corpus) == ["SAP_MATERIAL", "plantCode"]
