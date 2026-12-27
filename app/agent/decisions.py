"""The decision the agent takes for each target row."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class Outcome(StrEnum):
    ACCEPT_CODE = "accept_code"
    CORRECT = "correct"
    NOT_MAPPED = "not_mapped"
    MISSING_DEPENDENCY = "missing_dependency"
    NEEDS_REVIEW = "needs_review"


OPEN_OUTCOMES = (Outcome.NEEDS_REVIEW, Outcome.MISSING_DEPENDENCY)
PERSON = "person: "


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row: str = Field(description="Row id, e.g. r12")
    outcome: Outcome
    logic: str = Field(default="", max_length=1500, description="Only for correct: the rule in plain English")
    condition: str = Field(default="", max_length=800, description="Only for correct: when the rule applies")
    sources: list[str] = Field(
        default_factory=list, max_length=10, description="Only for correct: source fields as SEGMENT/FIELD"
    )
    evidence: list[str] = Field(default_factory=list, max_length=30, description="Step ids from the trace")
    reason: str = Field(default="", max_length=600)


class SavedDecision(Decision):
    key: str
    decided_by: str = Field(description="code, the model's label, runner (closed by a limit), or a person")
    basis: str = Field(default="", description="Fingerprint of the traced rule the decision was made on")

    @property
    def by_person(self) -> bool:
        return self.decided_by.startswith(PERSON)
