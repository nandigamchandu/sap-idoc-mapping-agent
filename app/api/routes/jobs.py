"""Upload packages, pick an integration, map it, review the rows and download the workbook."""

from __future__ import annotations

import hmac
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from pydantic import WithJsonSchema

from app.agent.jobs import JOB_ID_PATTERN, JobService, Run
from app.agent.review import Review
from app.api.schemas import ErrorResponse, JobResponse, MapRequest, RowsResponse

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": ErrorResponse}
    for code in (
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
        status.HTTP_409_CONFLICT,
        status.HTTP_413_CONTENT_TOO_LARGE,
    )
}


def _check_token(request: Request, x_api_key: Annotated[str | None, Header()] = None) -> None:
    token = request.app.state.settings.api_token
    if token is None:
        return
    if not hmac.compare_digest((x_api_key or "").encode(), token.get_secret_value().encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "A valid X-API-Key header is required")


router = APIRouter(
    prefix="/api/v1/jobs", tags=["jobs"], responses=_ERRORS, dependencies=[Depends(_check_token)]
)


def _service(request: Request) -> JobService:
    service: JobService = request.app.state.jobs
    return service


Service = Annotated[JobService, Depends(_service)]
JobId = Annotated[str, Path(pattern=JOB_ID_PATTERN, description="Returned by the upload.")]
Number = Annotated[int, Path(ge=1, description="Number of the integration in the job's list.")]
# The classic binary format makes the /docs page show a file picker.
PackageFile = Annotated[UploadFile, WithJsonSchema({"type": "string", "format": "binary"})]


@router.post("", response_model=JobResponse, status_code=status.HTTP_201_CREATED)
async def upload(
    service: Service,
    files: Annotated[list[PackageFile], File(description="Package ZIPs and target XSDs")],
) -> JobResponse:
    """Upload package ZIPs and XSDs. The answer lists the integrations found, with their numbers."""
    return JobResponse.build(await service.upload(list(files)), [])


@router.get("/{job_id}", response_model=JobResponse)
def get_job(service: Service, job_id: JobId) -> JobResponse:
    """The integrations of an upload and the state of their runs."""
    return JobResponse.build(service.job(job_id), service.runs(job_id))


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_job(service: Service, job_id: JobId) -> Response:
    """Delete the upload and every result of it."""
    await service.delete(job_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{job_id}/integrations/{number}/map", response_model=Run, status_code=status.HTTP_202_ACCEPTED)
async def map_integration(
    service: Service, job_id: JobId, number: Number, body: MapRequest | None = None
) -> Run:
    """Start the agent for one integration. It works in the background; poll the run for its state."""
    return await service.map(job_id, number, **(body or MapRequest()).model_dump())


@router.get("/{job_id}/integrations/{number}", response_model=Run)
def get_run(service: Service, job_id: JobId, number: Number) -> Run:
    """State of the run: queued, running, finished, incomplete, failed or interrupted."""
    return service.run(job_id, number)


@router.get("/{job_id}/integrations/{number}/rows", response_model=RowsResponse)
def get_rows(
    service: Service,
    job_id: JobId,
    number: Number,
    outcome: Annotated[list[str] | None, Query(description="For example needs_review.")] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=5000)] = 500,
) -> RowsResponse:
    """The mapping rows with their rule, decision, notes and evidence."""
    rows = [r for r in service.rows(job_id, number) if not outcome or r.outcome in outcome]
    return RowsResponse(total=len(rows), rows=rows[offset : offset + limit])


@router.post("/{job_id}/integrations/{number}/review", response_model=Run)
async def review(service: Service, job_id: JobId, number: Number, body: Review) -> Run:
    """Approve, reject or correct rows. The workbook is written again at once; all or nothing is saved."""
    return await service.review(job_id, number, body)


@router.get(
    "/{job_id}/integrations/{number}/workbook",
    response_class=FileResponse,
    responses={200: {"content": {XLSX: {}}}},
)
def get_workbook(service: Service, job_id: JobId, number: Number) -> FileResponse:
    """Download the mapping specification."""
    return FileResponse(
        service.workbook(job_id, number), media_type=XLSX, filename=f"Mapping_integration_{number}.xlsx"
    )
