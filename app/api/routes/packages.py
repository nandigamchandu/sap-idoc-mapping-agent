"""Package upload and inventory endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Path, Query, Response, UploadFile, status

from app.api.dependencies import MappingServiceDep, PackageServiceDep
from app.api.schemas.health import ErrorResponse
from app.api.schemas.packages import PackageInventoryResponse, PackageUploadResponse
from app.models.package import ArtifactKind, SupportStatus
from app.services.package_service import JOB_ID_PATTERN

router = APIRouter(prefix="/api/v1/packages", tags=["packages"])

JobId = Annotated[str, Path(pattern=JOB_ID_PATTERN, description="Processing ID returned by the upload.")]

_ERRORS: dict[int | str, dict[str, object]] = {
    status.HTTP_400_BAD_REQUEST: {"model": ErrorResponse},
    status.HTTP_413_CONTENT_TOO_LARGE: {"model": ErrorResponse},
}


@router.post(
    "/upload",
    response_model=PackageUploadResponse,
    status_code=status.HTTP_201_CREATED,
    responses=_ERRORS,
)
async def upload_package(
    service: PackageServiceDep,
    file: Annotated[UploadFile, File(description="webMethods package export (.zip)")],
) -> PackageUploadResponse:
    """Validate, safely extract and inventory a webMethods package ZIP. Returns the processing ID."""
    inventory = await service.ingest_upload(file)
    return PackageUploadResponse.from_inventory(inventory)


@router.get(
    "/{job_id}/inventory",
    response_model=PackageInventoryResponse,
    responses={status.HTTP_404_NOT_FOUND: {"model": ErrorResponse}},
)
async def get_inventory(
    service: PackageServiceDep,
    job_id: JobId,
    kind: Annotated[ArtifactKind | None, Query(description="Only artifacts of this kind.")] = None,
    support_status: Annotated[
        SupportStatus | None, Query(description="Only artifacts with this status.")
    ] = None,
) -> PackageInventoryResponse:
    """Full file inventory for a job, optionally filtered."""
    inventory = service.get_inventory(job_id)
    response = PackageInventoryResponse.from_inventory(inventory)
    response.artifacts = [
        a
        for a in response.artifacts
        if (kind is None or a.kind is kind) and (support_status is None or a.support_status is support_status)
    ]
    return response


@router.delete(
    "/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_404_NOT_FOUND: {"model": ErrorResponse},
        status.HTTP_409_CONFLICT: {"model": ErrorResponse},
    },
)
async def delete_job(mapping_service: MappingServiceDep, job_id: JobId) -> Response:
    """Delete everything stored for a job: extracted files, analysis, workbook and workflow state."""
    await mapping_service.delete_job(job_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
