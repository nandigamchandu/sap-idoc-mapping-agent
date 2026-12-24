"""Apply human review decisions to the mapping analysis.

* approve / reject: sets the status and records reviewer, time and comment.
* correct: applies the corrected fields, marks origin ``human`` and status
  ``approved``, and appends evidence pointing to the review itself, so the
  correction stays traceable. Invalid corrections (failing model validation)
  are reported and not applied.
* Decisions on unknown mapping IDs are reported, never silently ignored.
"""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import ValidationError

from app.models.analysis import ReviewRound, ReviewSubmission
from app.models.mapping import (
    AIAnnotationStatus,
    Evidence,
    FieldMapping,
    MappingAnalysisResult,
    MappingOrigin,
    MappingType,
    ReviewStatus,
)

REVIEW_SOURCE = "(human review)"


def pending_review(analysis: MappingAnalysisResult) -> list[FieldMapping]:
    """Mapped rows still waiting for a human (unmapped fields are reported separately)."""
    return [
        m
        for m in analysis.all_field_mappings
        if m.mapping_type is not MappingType.UNMAPPED and m.requires_review
    ]


def apply_review(analysis: MappingAnalysisResult, submission: ReviewSubmission) -> ReviewRound:
    now = datetime.now(UTC)
    applied = 0
    errors: list[str] = []
    for decision in submission.decisions:
        found = analysis.find(decision.mapping_id)
        if found is None:
            errors.append(f"{decision.mapping_id}: unknown mapping id")
            continue
        definition, mapping = found
        index = definition.field_mappings.index(mapping)
        data = mapping.model_dump()
        data.update(reviewed_by=submission.reviewer, reviewed_at=now, review_comment=decision.comment)

        if decision.action == "correct":
            assert decision.correction is not None
            changes = decision.correction.model_dump(exclude_none=True)
            data.update(changes)
            data["origin"] = MappingOrigin.HUMAN
            data["review_status"] = ReviewStatus.APPROVED
            data["confidence"] = 1.0
            data["evidence"] = [
                *data["evidence"],
                Evidence(
                    source_file=REVIEW_SOURCE,
                    location=f"{submission.reviewer} at {now.isoformat()}",
                    snippet=decision.comment or f"corrected: {', '.join(sorted(changes))}",
                    extractor="human_review",
                ).model_dump(),
            ]
            data["notes"] = [
                *data["notes"],
                f"Corrected by {submission.reviewer}: {', '.join(sorted(changes))}",
            ]
        else:
            data["review_status"] = (
                ReviewStatus.APPROVED if decision.action == "approve" else ReviewStatus.REJECTED
            )

        if decision.ai_description is not None and data.get("ai_description"):
            data["ai_description"]["status"] = (
                AIAnnotationStatus.ACCEPTED
                if decision.ai_description == "accept"
                else AIAnnotationStatus.REJECTED
            )
        try:
            definition.field_mappings[index] = FieldMapping.model_validate(data)
        except ValidationError as exc:
            first = exc.errors()[0]
            errors.append(
                f"{decision.mapping_id}: invalid {decision.action}: {first.get('msg', 'validation error')}"
            )
            continue
        applied += 1

    return ReviewRound(
        reviewer=submission.reviewer,
        submitted_at=now,
        applied=applied,
        errors=errors,
        pending_after=len(pending_review(analysis)),
        finalized=submission.finalize,
    )
