"""Models describing an uploaded webMethods package and its file inventory.

Kinds and formats reflect what real Integration Server package exports contain
(verified against sample packages): ``manifest.v3``, ``node.idf`` and ``node.ndf``
are all the IS "Values" XML serialization; ``flow.xml`` holds flow steps;
``*.bak`` are older revisions and are not authoritative.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import PurePosixPath

from pydantic import Field, StrictStr, field_validator

from app.models.base import DomainModel


class FileFormat(StrEnum):
    """Physical file format, detected from extension and content sniffing."""

    IS_VALUES = (
        "is_values"  # webMethods <Values version="2.0"> XML (node.ndf, node.idf, manifest.v3, java.frag)
    )
    XML = "xml"
    XSD = "xsd"
    JSON = "json"
    EXCEL = "excel"
    TEXT = "text"
    BINARY = "binary"
    UNKNOWN = "unknown"


class ArtifactKind(StrEnum):
    """Logical role of a file. Assigned deterministically by the inventory classifier."""

    PACKAGE_MANIFEST = "package_manifest"
    NAMESPACE_FOLDER = "namespace_folder"  # node.idf
    FLOW_SERVICE = "flow_service"  # node.ndf with svc_type=flow
    FLOW_DEFINITION = "flow_definition"  # flow.xml (steps/maps of a flow service)
    JAVA_SERVICE = "java_service"  # node.ndf with svc_type=java
    JAVA_SOURCE = "java_source"  # java.frag, *.java
    COMPILED_CODE = "compiled_code"  # *.class, *.jar
    DOCUMENT_TYPE = "document_type"  # node.ndf whose root is a 'record'
    FLAT_FILE_SCHEMA = "flat_file_schema"
    TRIGGER = "trigger"
    ADAPTER_SERVICE = "adapter_service"
    SCHEMA = "schema"  # XSD / JSON Schema
    IDOC_DEFINITION = "idoc_definition"
    TRANSLATION_TABLE = "translation_table"
    WEB_RESOURCE = "web_resource"  # pub/*, web/*
    BACKUP = "backup"  # *.bak: previous revisions, never parsed
    DATA_FILE = "data_file"  # generic XML / JSON / Excel without a known webMethods role
    OTHER = "other"
    UNCLASSIFIED = "unclassified"


class SupportStatus(StrEnum):
    SUPPORTED = "supported"  # a parser exists and the file parsed
    UNSUPPORTED = "unsupported"  # kept in inventory and reported, never silently dropped
    EXCLUDED = "excluded"  # deliberately not parsed (e.g. backups); reported with reason
    PARSE_FAILED = "parse_failed"


class ArtifactMetadata(DomainModel):
    """One file inside the extracted package."""

    relative_path: StrictStr = Field(description="POSIX path relative to the extraction root.")
    size_bytes: int = Field(ge=0)
    sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    file_format: FileFormat = FileFormat.UNKNOWN
    kind: ArtifactKind = ArtifactKind.UNCLASSIFIED
    package_name: StrictStr | None = None
    namespace: StrictStr | None = Field(
        default=None, description="webMethods namespace, e.g. 'pkg.folder:serviceName'."
    )
    support_status: SupportStatus = SupportStatus.UNSUPPORTED
    notes: list[StrictStr] = Field(default_factory=list)

    @field_validator("relative_path")
    @classmethod
    def _safe_relative_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts or "\\" in value:
            raise ValueError("relative_path must be a normalized relative POSIX path")
        return value


class PackageMetadata(DomainModel):
    """Package-level facts read from ``manifest.v3``."""

    package_name: StrictStr = Field(min_length=1)
    root_path: StrictStr = Field(
        description="Package root relative to the extraction root ('.' if top level)."
    )
    version: StrictStr | None = None
    build: StrictStr | None = None
    description: StrictStr | None = None
    dependencies: list[StrictStr] = Field(default_factory=list, description="Packages listed in 'requires'.")
    startup_services: list[StrictStr] = Field(default_factory=list)
    manifest_file: StrictStr | None = None
    notes: list[StrictStr] = Field(default_factory=list)


class PackageInventory(DomainModel):
    """Everything found in the uploaded archive(s), including what could not be handled."""

    job_id: StrictStr
    source_archive: StrictStr = Field(
        description="Original upload filename (display only); the first one when several were uploaded."
    )
    source_archives: list[StrictStr] = Field(
        default_factory=list, description="All uploaded filenames, in upload order (display only)."
    )
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    packages: list[PackageMetadata] = Field(default_factory=list)
    artifacts: list[ArtifactMetadata] = Field(default_factory=list)
    warnings: list[StrictStr] = Field(default_factory=list)

    @property
    def unsupported_artifacts(self) -> list[ArtifactMetadata]:
        return [a for a in self.artifacts if a.support_status is not SupportStatus.SUPPORTED]

    def count_by_kind(self) -> dict[str, int]:
        return dict(sorted(Counter(a.kind.value for a in self.artifacts).items()))

    def count_by_status(self) -> dict[str, int]:
        return dict(sorted(Counter(a.support_status.value for a in self.artifacts).items()))
