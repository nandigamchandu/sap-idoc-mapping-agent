"""Mapping analysis endpoints: start the workflow, read results, submit human review."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, status
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from app.api.dependencies import ExcelServiceDep, MappingServiceDep
from app.api.routes.packages import JobId
from app.api.schemas.health import ErrorResponse
from app.api.schemas.mappings import AnalysisStatusResponse, MappingResultsResponse, MappingRow
from app.core.exceptions import ConflictError
from app.models.analysis import ReviewSubmission
from app.models.mapping import MappingType, ReviewStatus
from app.models.workflow_state import JobStatus

router = APIRouter(prefix="/api/v1/mappings", tags=["mappings"])

_ERRORS: dict[int | str, dict[str, object]] = {
    status.HTTP_404_NOT_FOUND: {"model": ErrorResponse},
    status.HTTP_409_CONFLICT: {"model": ErrorResponse},
}


@router.post(
    "/analyze/{job_id}",
    response_model=AnalysisStatusResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_ERRORS,
)
async def analyze(service: MappingServiceDep, job_id: JobId) -> AnalysisStatusResponse:
    """Start the analysis workflow in the background. Poll ``GET /api/v1/mappings/{job_id}``."""
    return AnalysisStatusResponse.from_record(await service.analyze(job_id))


@router.get("/{job_id}", response_model=MappingResultsResponse, responses=_ERRORS)
async def get_mappings(
    service: MappingServiceDep,
    job_id: JobId,
    review_status: Annotated[ReviewStatus | None, Query()] = None,
    mapping_type: Annotated[MappingType | None, Query()] = None,
    service_name: Annotated[
        str | None, Query(alias="service", description="Substring of the service name")
    ] = None,
    include_unmapped: bool = False,
    include_chains: bool = False,
    limit: Annotated[int, Query(ge=1, le=5000)] = 500,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> MappingResultsResponse:
    """Workflow status, stage summaries, validation results and (filtered, paged) mappings."""
    record = service.storage.load_record(job_id)
    state = await service.workflow_state(job_id)
    analysis = service.mappings(job_id)
    structure = state.get("structure")
    response = MappingResultsResponse(
        job=AnalysisStatusResponse.from_record(record),
        classification=state.get("classification"),
        parse_summary=state.get("parse_summary"),
        services=structure.services if structure else [],
        extraction=state.get("extraction"),
        interpretation=state.get("interpretation"),
        validation=state.get("validation"),
        review_rounds=state.get("review_rounds", []),
        excel=state.get("excel"),
        history=state.get("history", []),
        offset=offset,
        limit=limit,
    )
    if analysis is None:
        return response
    rows = [
        MappingRow(service=definition.name, mapping=m)
        for definition in analysis.mappings
        if service_name is None or service_name in definition.name
        for m in definition.field_mappings
        if (
            include_unmapped
            or m.mapping_type is not MappingType.UNMAPPED
            or mapping_type is MappingType.UNMAPPED
        )
        and (review_status is None or m.review_status is review_status)
        and (mapping_type is None or m.mapping_type is mapping_type)
    ]
    response.total = len(rows)
    response.mappings = rows[offset : offset + limit]
    response.translation_objects = analysis.translation_objects
    if include_chains:
        response.chains = analysis.chains
    return response


@router.post(
    "/{job_id}/review",
    response_model=AnalysisStatusResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={**_ERRORS, status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ErrorResponse}},
)
async def submit_review(
    service: MappingServiceDep, job_id: JobId, submission: ReviewSubmission
) -> AnalysisStatusResponse:
    """Apply approvals, rejections and corrections, then resume the workflow.

    Set ``finalize`` to continue to Excel generation while some mappings still need review.
    """
    return AnalysisStatusResponse.from_record(await service.submit_review(job_id, submission))


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.get(
    "/{job_id}/export",
    response_class=FileResponse,
    responses={200: {"content": {XLSX: {}}}, **_ERRORS},
)
async def export_workbook(service: MappingServiceDep, excel: ExcelServiceDep, job_id: JobId) -> FileResponse:
    """Download the generated mapping specification (Excel).

    The workbook is produced by the workflow's final stage. Rows that still need review are
    marked "REQUIRES REVIEW". If the job's analysis finished before a workbook existed,
    it is generated on demand.
    """
    record = service.storage.load_record(job_id)
    path = excel.output_path(job_id)
    if not path.is_file():
        if record.status is not JobStatus.COMPLETED:
            raise ConflictError(
                f"Job '{job_id}' has no workbook yet (status: {record.status.value}); "
                "finish the analysis and review first"
            )
        analysis = service.mappings(job_id)
        if analysis is None:
            raise ConflictError(f"Job '{job_id}' has no mapping analysis")
        state = await service.workflow_state(job_id)
        await run_in_threadpool(
            excel.generate,
            job_id,
            analysis,
            structure=state.get("structure"),
            reviews=state.get("review_rounds", []),
        )
    name = f"{(record.source_archive or 'package').rsplit('.', 1)[0]}_mapping_specification.xlsx"
    return FileResponse(excel.existing_output(job_id), media_type=XLSX, filename=name)
