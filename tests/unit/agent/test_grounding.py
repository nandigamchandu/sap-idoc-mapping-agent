from __future__ import annotations

from app.agent.grounding import ungrounded_tokens


def test_names_and_values_must_come_from_the_evidence() -> None:
    corpus = "pub.string:lookupTable(key=Org/materialGroup1, table=[['BW', 'CC']]).value"
    assert ungrounded_tokens("Looks up materialGroup1: 'BW' becomes 'CC'.", corpus) == []
    assert ungrounded_tokens("Uses SAP_MATERIAL and plantCode.", corpus) == ["SAP_MATERIAL", "plantCode"]
