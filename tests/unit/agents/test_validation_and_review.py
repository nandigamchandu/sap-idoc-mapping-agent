from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.agents.review_handler import REVIEW_SOURCE, apply_review, pending_review
from app.agents.validation_agent import NOTE_OVERWRITTEN, validate_mappings
from app.models.analysis import (
    MappingCorrection,
    PackageClassification,
    PackageSummary,
    ReviewDecision,
    ReviewSubmission,
)
from app.models.mapping import (
    AIAnnotation,
    AIAnnotationStatus,
    Evidence,
    FieldMapping,
    MappingAnalysisResult,
    MappingDefinition,
    MappingOrigin,
    MappingType,
    ReviewStatus,
)
from app.parsers.mapping_extractor import assign_mapping_ids
from tests.analysed_package import Analysed

FILE = "ns/p/maps/m/flow.xml"


def _m(target: str, **kw: object) -> FieldMapping:
    base: dict[str, object] = {
        "target_field": target,
        "target_document": "out",
        "source_field": "src",
        "mapping_type": MappingType.DIRECT,
        "confidence": 1.0,
        "evidence": [Evidence(source_file=FILE, location="line 1", extractor="t")],
    }
    base.update(kw)
    return FieldMapping(**base)  # type: ignore[arg-type]


def _analysis(*rows: FieldMapping) -> MappingAnalysisResult:
    rows_list = list(rows)
    assign_mapping_ids("svc", rows_list)
    return MappingAnalysisResult(
        job_id="j", mappings=[MappingDefinition(name="svc", source_file=FILE, field_mappings=rows_list)]
    )


def _validate(analysis: MappingAnalysisResult, **kw: object):  # type: ignore[no-untyped-def]
    return validate_mappings(
        analysis,
        inventory_files={FILE},
        classification=kw.get("classification"),  # type: ignore[arg-type]
        min_confidence=1.0,
    )


# --- validation -----------------------------------------------------------------------------------


def test_clean_deterministic_rows_are_auto_verified() -> None:
    analysis = _analysis(
        _m("A"), _m("B", mapping_type=MappingType.CONSTANT, source_field=None, constant_value="N")
    )
    report = _validate(analysis)
    assert all(m.review_status is ReviewStatus.AUTO_VERIFIED for m in analysis.all_field_mappings)
    assert report.review_required is False and report.mapped_needing_review == 0


def test_low_confidence_needs_review_and_blocks() -> None:
    analysis = _analysis(_m("A", confidence=0.7))
    report = _validate(analysis)
    (row,) = analysis.all_field_mappings
    assert row.review_status is ReviewStatus.NEEDS_REVIEW
    assert "Confidence below" in row.notes[-1]
    assert report.review_required and report.blocking_reasons == ["1 mapping(s) need review"]


def test_overwrite_under_same_condition_flagged_but_branch_alternatives_are_not() -> None:
    analysis = _analysis(
        _m("A"),
        _m("A", source_field="other"),  # same target, same (no) condition -> overwrite
        _m("B", condition="x = '1'"),
        _m("B", condition="x = '2'", source_field="y"),  # alternatives
    )
    report = _validate(analysis)
    status = {(m.target_field, m.source_field): m.review_status for m in analysis.all_field_mappings}
    assert (
        status[("A", "src")] is ReviewStatus.NEEDS_REVIEW
        and status[("A", "other")] is ReviewStatus.NEEDS_REVIEW
    )
    assert (
        status[("B", "src")] is ReviewStatus.AUTO_VERIFIED
        and status[("B", "y")] is ReviewStatus.AUTO_VERIFIED
    )
    assert [i.code for i in report.issues] == ["target_overwritten"]
    assert NOTE_OVERWRITTEN in analysis.all_field_mappings[0].notes


def test_evidence_outside_inventory_is_an_error() -> None:
    analysis = _analysis(_m("A", evidence=[Evidence(source_file="ghost.xml", extractor="t")]))
    report = _validate(analysis)
    assert analysis.all_field_mappings[0].review_status is ReviewStatus.NEEDS_REVIEW
    assert report.issues[0].code == "evidence_missing" and report.review_required


def test_unmapped_needs_review_but_does_not_block() -> None:
    analysis = _analysis(
        _m("A"),
        FieldMapping(
            target_field="Z", target_document="out", mapping_type=MappingType.UNMAPPED, confidence=1.0
        ),
    )
    report = _validate(analysis)
    assert analysis.all_field_mappings[1].review_status is ReviewStatus.NEEDS_REVIEW
    assert report.unmapped_fields == 1 and report.review_required is False
    assert [i.code for i in report.issues] == ["unmapped_target_fields"]


def test_human_decisions_are_never_overridden() -> None:
    analysis = _analysis(_m("A", confidence=0.5, review_status=ReviewStatus.APPROVED, reviewed_by="r"))
    _validate(analysis)
    assert analysis.all_field_mappings[0].review_status is ReviewStatus.APPROVED


def test_package_level_issues(analysed: Analysed) -> None:
    classification = PackageClassification(packages=[PackageSummary(name="P", missing_dependencies=["X_v1"])])
    report = validate_mappings(
        analysed.analysis,
        inventory_files=analysed.inventory_files,
        classification=classification,
        min_confidence=1.0,
    )
    codes = {i.code for i in report.issues}
    assert {
        "artifact_parse_failed",
        "translation_values_missing",
        "idoc_definition_partial",
        "dependencies_missing",
        "unmapped_target_fields",
    } <= codes
    assert report.review_required  # parse error + inferred NOTE2
    note2 = next(m for m in analysed.analysis.all_field_mappings if m.target_field == "NOTE2")
    assert note2.review_status is ReviewStatus.NEEDS_REVIEW
    sku = next(m for m in analysed.analysis.all_field_mappings if m.target_field == "SKU")
    assert sku.review_status is ReviewStatus.AUTO_VERIFIED


# --- review ---------------------------------------------------------------------------------------


def _flagged() -> MappingAnalysisResult:
    ai = AIAnnotation(description="d", provider="ollama", model="m", prompt_version="v")
    analysis = _analysis(
        _m("A", confidence=0.7),
        _m("B", confidence=0.7, ai_description=ai),
        FieldMapping(
            target_field="Z", target_document="out", mapping_type=MappingType.UNMAPPED, confidence=1.0
        ),
    )
    _validate(analysis)
    return analysis


def test_approve_reject_and_ai_verdict() -> None:
    analysis = _flagged()
    a, b, _ = analysis.all_field_mappings
    assert len(pending_review(analysis)) == 2
    round_ = apply_review(
        analysis,
        ReviewSubmission(
            reviewer="ana",
            decisions=[
                ReviewDecision(mapping_id=a.mapping_id or "", action="approve", comment="ok"),
                ReviewDecision(mapping_id=b.mapping_id or "", action="reject", ai_description="reject"),
            ],
        ),
    )
    a2, b2, _ = analysis.all_field_mappings
    assert (a2.review_status, a2.reviewed_by, a2.review_comment) == (ReviewStatus.APPROVED, "ana", "ok")
    assert a2.reviewed_at is not None
    assert b2.review_status is ReviewStatus.REJECTED
    assert b2.ai_description is not None and b2.ai_description.status is AIAnnotationStatus.REJECTED
    assert (round_.applied, round_.errors, round_.pending_after) == (2, [], 0)


def test_correction_is_traceable_and_marks_human_origin() -> None:
    analysis = _flagged()
    unmapped = analysis.all_field_mappings[2]
    round_ = apply_review(
        analysis,
        ReviewSubmission(
            reviewer="ana",
            decisions=[
                ReviewDecision(
                    mapping_id=unmapped.mapping_id or "",
                    action="correct",
                    comment="per functional spec v3",
                    correction=MappingCorrection(mapping_type=MappingType.CONSTANT, constant_value="X"),
                ),
            ],
        ),
    )
    corrected = analysis.all_field_mappings[2]
    assert round_.applied == 1
    assert corrected.mapping_type is MappingType.CONSTANT and corrected.constant_value == "X"
    assert corrected.origin is MappingOrigin.HUMAN and corrected.review_status is ReviewStatus.APPROVED
    assert corrected.evidence[-1].source_file == REVIEW_SOURCE
    assert corrected.evidence[-1].snippet == "per functional spec v3"
    assert "Corrected by ana" in corrected.notes[-1]


def test_invalid_correction_and_unknown_ids_are_reported_not_applied() -> None:
    analysis = _flagged()
    a = analysis.all_field_mappings[0]
    round_ = apply_review(
        analysis,
        ReviewSubmission(
            reviewer="ana",
            decisions=[
                ReviewDecision(
                    mapping_id=a.mapping_id or "",
                    action="correct",
                    correction=MappingCorrection(mapping_type=MappingType.TRANSLATION),
                ),  # no object name
                ReviewDecision(mapping_id="nope", action="approve"),
            ],
        ),
    )
    assert round_.applied == 0
    assert any("translation mapping requires translation_object" in e for e in round_.errors)
    assert any("nope: unknown mapping id" in e for e in round_.errors)
    assert analysis.all_field_mappings[0].review_status is ReviewStatus.NEEDS_REVIEW


def test_decision_shape_rules() -> None:
    with pytest.raises(ValidationError):
        ReviewDecision(mapping_id="x", action="correct")
    with pytest.raises(ValidationError):
        ReviewDecision(mapping_id="x", action="approve", correction=MappingCorrection(constant_value="1"))
    with pytest.raises(ValidationError):
        ReviewSubmission(reviewer="")
