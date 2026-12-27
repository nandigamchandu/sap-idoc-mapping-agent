"""Request/response schemas for package endpoints."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from app.models.package import ArtifactMetadata, PackageInventory, PackageMetadata


class PackageUploadResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str
    source_archive: str
    source_archives: list[str]
    packages: list[PackageMetadata]
    artifact_count: int
    counts_by_kind: dict[str, int]
    counts_by_status: dict[str, int]
    warnings: list[str]

    @classmethod
    def from_inventory(cls, inventory: PackageInventory) -> PackageUploadResponse:
        return cls(
            job_id=inventory.job_id,
            source_archive=inventory.source_archive,
            source_archives=inventory.source_archives or [inventory.source_archive],
            packages=inventory.packages,
            artifact_count=len(inventory.artifacts),
            counts_by_kind=inventory.count_by_kind(),
            counts_by_status=inventory.count_by_status(),
            warnings=inventory.warnings,
        )


class PackageInventoryResponse(PackageUploadResponse):
    artifacts: list[ArtifactMetadata]

    @classmethod
    def from_inventory(cls, inventory: PackageInventory) -> PackageInventoryResponse:
        summary = PackageUploadResponse.from_inventory(inventory).model_dump()
        return cls(**summary, artifacts=inventory.artifacts)
