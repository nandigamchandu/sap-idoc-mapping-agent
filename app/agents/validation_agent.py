"""Mapping validation (deterministic): decide what is auto-verified and what needs a human.

Per mapping (human decisions, approved or rejected, are never overridden):

* ``auto_verified`` only if ALL hold: origin is deterministic, confidence ≥ threshold,
  every evidence file exists in the package inventory, and the target is not
  overwritten by another row under the same condition.
* Otherwise ``needs_review``, with the reason recorded as a note.
* Unmapped target fields are ``needs_review`` (the document must say "requires
  review" rather than invent a source) but do not, on their own, pause the workflow.

Package-level issues (parse failures, missing dependency packages, translation
objects without values, partial IDoc definitions) are reported in the report.
Human review is required when mapped rows need review or errors exist.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from app.models.analysis import PackageClassification, ValidationReport
from app.models.document import IDocCompleteness
from app.models.mapping import (
    FieldMapping,
    MappingAnalysisResult,
    MappingOrigin,
    MappingType,
    ReviewStatus,
    ValidationIssue,
    ValidationSeverity,
)

_INDEX = re.compile(r"\[\d*\]")
_HUMAN = (ReviewStatus.APPROVED, ReviewStatus.REJECTED)
NOTE_OVERWRITTEN = "Target is written by several rows under the same condition; confirm which value applies"
NOTE_LOW_CONFIDENCE = "Confidence below the auto-verification threshold"
NOTE_EVIDENCE_MISSING = "Evidence file not found in the package inventory"
NOTE_NOT_DETERMINISTIC = "Not extracted deterministically"


def _add_note(m: FieldMapping, note: str) -> None:
    if note not in m.notes:
        m.notes = [*m.notes, note]


def validate_mappings(
    analysis: MappingAnalysisResult,
    *,
    inventory_files: set[str],
    classification: PackageClassification | None,
    min_confidence: float,
) -> ValidationReport:
    issues: list[ValidationIssue] = [i for i in analysis.issues if i.code == "artifact_parse_failed"]
    overwritten_ids: set[str] = set()

    for definition in analysis.mappings:
        groups: dict[tuple[str, str, str], list[FieldMapping]] = defaultdict(list)
        for m in definition.field_mappings:
            if m.mapping_type is not MappingType.UNMAPPED and m.review_status is not ReviewStatus.REJECTED:
                key = (m.target_document or "", _INDEX.sub("", m.target_field), m.condition or "")
                groups[key].append(m)
        for (_, target, condition), rows in groups.items():
            if len(rows) > 1:
                overwritten_ids.update(r.mapping_id or "" for r in rows)
                issues.append(
                    ValidationIssue(
                        severity=ValidationSeverity.WARNING,
                        code="target_overwritten",
                        message=f"{definition.name}: '{target}' written {len(rows)} times"
                        + (f" when {condition}" if condition else ""),
                        target_field=target,
                        source_file=definition.source_file,
                    )
                )

        unmapped = 0
        for m in definition.field_mappings:
            if m.review_status in _HUMAN:
                continue
            if m.mapping_type is MappingType.UNMAPPED:
                m.review_status = ReviewStatus.NEEDS_REVIEW
                unmapped += 1
                continue
            reasons: list[str] = []
            if m.origin is not MappingOrigin.DETERMINISTIC:
                reasons.append(NOTE_NOT_DETERMINISTIC)
            if m.confidence < min_confidence:
                reasons.append(NOTE_LOW_CONFIDENCE)
            missing = [e.source_file for e in m.evidence if e.source_file not in inventory_files]
            if missing:
                reasons.append(NOTE_EVIDENCE_MISSING)
                issues.append(
                    ValidationIssue(
                        severity=ValidationSeverity.ERROR,
                        code="evidence_missing",
                        message=f"Evidence file(s) not in inventory: {', '.join(sorted(set(missing)))}",
                        target_field=m.target_field,
                        source_file=definition.source_file,
                    )
                )
            if m.mapping_id in overwritten_ids:
                reasons.append(NOTE_OVERWRITTEN)
            if reasons:
                m.review_status = ReviewStatus.NEEDS_REVIEW
                for reason in reasons:
                    _add_note(m, reason)
            else:
                m.review_status = ReviewStatus.AUTO_VERIFIED
        if unmapped:
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.INFO,
                    code="unmapped_target_fields",
                    message=f"{definition.name}: {unmapped} target field(s) not written by the flow",
                    source_file=definition.source_file,
                )
            )

    for obj in analysis.translation_objects:
        if not obj.entries:
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.WARNING,
                    code="translation_values_missing",
                    message=f"Translation object '{obj.name}': values are not in the upload",
                    source_file=obj.source_file,
                )
            )
    for idoc in analysis.idocs:
        if idoc.completeness is IDocCompleteness.OBSERVED_USAGE:
            issues.append(
                ValidationIssue(
                    severity=ValidationSeverity.INFO,
                    code="idoc_definition_partial",
                    message=f"IDoc {idoc.basic_type}: only fields used by mappings are known; "
                    "types and lengths need the IDoc definition",
                    source_file=idoc.source_file,
                )
            )
    if classification is not None:
        for package in classification.packages:
            if package.missing_dependencies:
                issues.append(
                    ValidationIssue(
                        severity=ValidationSeverity.WARNING,
                        code="dependencies_missing",
                        message=f"Package '{package.name}' depends on packages not uploaded: "
                        + ", ".join(package.missing_dependencies),
                    )
                )

    rows = analysis.all_field_mappings
    counts = Counter(m.review_status.value for m in rows)
    mapped_review = sum(1 for m in rows if m.mapping_type is not MappingType.UNMAPPED and m.requires_review)
    errors = [i for i in issues if i.severity is ValidationSeverity.ERROR]
    reasons = []
    if mapped_review:
        reasons.append(f"{mapped_review} mapping(s) need review")
    if errors:
        reasons.append(f"{len(errors)} error(s) reported")
    return ValidationReport(
        status_counts=dict(sorted(counts.items())),
        mapped_needing_review=mapped_review,
        unmapped_fields=sum(1 for m in rows if m.mapping_type is MappingType.UNMAPPED),
        issues=issues,
        review_required=bool(reasons),
        blocking_reasons=reasons,
    )
