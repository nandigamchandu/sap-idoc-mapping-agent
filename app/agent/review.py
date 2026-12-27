"""A person's decisions on the rows of a run. They are final: a later run never changes them."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agent.decisions import PERSON, Outcome, SavedDecision
from app.agent.rows import Row
from app.agent.tools import RunState
from app.core.exceptions import ValidationFailedError


class Action(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    CORRECT = "correct"
    NOT_MAPPED = "not_mapped"


class PersonDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row: str = Field(description="Row id, e.g. r12")
    action: Action
    logic: str = Field(default="", max_length=1500, description="Only for correct: the rule in plain English")
    condition: str = Field(default="", max_length=800, description="Only for correct: when the rule applies")
    sources: list[str] = Field(
        default_factory=list, max_length=10, description="Only for correct: source fields as SEGMENT/FIELD"
    )
    comment: str = Field(default="", max_length=600)


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewer: str = Field(min_length=1, max_length=100)
    decisions: list[PersonDecision] = Field(min_length=1, max_length=5000)

    @field_validator("reviewer")
    @classmethod
    def _named(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a reviewer name is required")
        return value.strip()


class ReviewEntry(Review):
    """One submitted review, kept as history."""

    submitted_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


def _decide(item: PersonDecision, row: Row, current: SavedDecision | None) -> tuple[Outcome, str]:
    """The outcome of one decision, or the reason it cannot be taken."""
    if item.action is not Action.CORRECT and (item.logic or item.condition or item.sources):
        return Outcome.NEEDS_REVIEW, "logic, condition and sources belong to the action 'correct'"
    if item.action is Action.CORRECT:
        return Outcome.CORRECT, "" if item.logic.strip() else "'correct' needs the logic"
    if item.action is Action.NOT_MAPPED:
        return Outcome.NOT_MAPPED, ""
    if item.action is Action.REJECT:
        return Outcome.NEEDS_REVIEW, "" if item.comment.strip() else "'reject' needs a comment saying why"
    if current and current.outcome in (Outcome.NOT_MAPPED, Outcome.CORRECT):
        return current.outcome, ""
    if row.candidates:
        return Outcome.ACCEPT_CODE, ""
    return Outcome.NEEDS_REVIEW, "there is no rule to approve; use 'correct' or 'not_mapped'"


def apply_review(state: RunState, review: Review) -> None:
    """Apply every decision, or none when one of them is not valid."""
    accepted: dict[str, SavedDecision] = {}
    problems: dict[str, str] = {}
    for item in review.decisions:
        row = state.by_id.get(item.row)
        if row is None:
            problems[item.row] = "unknown row"
            continue
        if item.row in accepted or item.row in problems:
            problems[item.row] = "decided twice in this review"
            continue
        current = state.decisions.get(item.row)
        outcome, problem = _decide(item, row, current)
        if problem:
            problems[item.row] = problem
            continue
        rule = item if item.action is Action.CORRECT else current if outcome is Outcome.CORRECT else None
        accepted[item.row] = SavedDecision(
            row=item.row,
            key=row.key,
            basis=row.basis,
            outcome=outcome,
            logic=rule.logic if rule else "",
            condition=rule.condition if rule else "",
            sources=rule.sources if rule else [],
            evidence=current.evidence if current else [],
            reason=item.comment.strip() or f"{item.action.value.replace('_', ' ')} by {review.reviewer}",
            decided_by=PERSON + review.reviewer,
        )
    if problems:
        raise ValidationFailedError("The review was not saved", details={"rows": problems})
    state.decisions.update(accepted)
