"""Package-level webMethods parsing and deterministic mapping extraction.

``parse_package`` reads every classified artifact of an extracted package:
document types (with in-package references resolved), service signatures,
flow services and IDoc structures. ``extract_mappings`` traces each flow
service and produces the mapping analysis. Failures are collected per artifact,
never raised for the whole package.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import Field, StrictStr

from app.core.exceptions import ArtifactParseError
from app.core.logging import get_logger
from app.models.base import DomainModel
from app.models.document import DocumentDefinition, IDocDefinition
from app.models.flow import FlowService
from app.models.mapping import MappingAnalysisResult, ValidationIssue, ValidationSeverity
from app.models.package import ArtifactKind, PackageInventory, SupportStatus
from app.parsers.document_type_parser import document_from_record, document_record, parse_signature
from app.parsers.flow_lineage import trace_flow
from app.parsers.flow_parser import iter_map_operations, parse_flow_xml
from app.parsers.flow_path import parse_path
from app.parsers.is_values_parser import parse_values_file
from app.parsers.mapping_extractor import MappingExtractor
from app.parsers.mapping_rules import MappingRules, default_mapping_rules
from app.parsers.sap_idoc_parser import idocs_from_document, idocs_from_paths

logger = get_logger(__name__)


class ArtifactFailure(DomainModel):
    source_file: StrictStr
    kind: ArtifactKind
    message: StrictStr


class ParsedPackage(DomainModel):
    job_id: StrictStr
    package_names: list[StrictStr] = Field(default_factory=list)
    document_types: list[DocumentDefinition] = Field(default_factory=list)
    flow_services: list[FlowService] = Field(default_factory=list)
    idocs: list[IDocDefinition] = Field(default_factory=list)
    service_outputs: dict[StrictStr, list[StrictStr]] = Field(
        default_factory=dict, description="Output names of every service in the upload (for lineage)."
    )
    failures: list[ArtifactFailure] = Field(default_factory=list)
    unsupported_files: list[StrictStr] = Field(default_factory=list)


def parse_package(extract_root: Path, inventory: PackageInventory, *, max_bytes: int) -> ParsedPackage:
    parsed = ParsedPackage(
        job_id=inventory.job_id, package_names=[p.package_name for p in inventory.packages]
    )
    by_kind: dict[ArtifactKind, list[tuple[str, str | None, str | None]]] = {}
    for a in inventory.artifacts:
        by_kind.setdefault(a.kind, []).append((a.relative_path, a.namespace, a.package_name))
        if a.support_status in (SupportStatus.UNSUPPORTED, SupportStatus.PARSE_FAILED):
            parsed.unsupported_files.append(a.relative_path)

    def fail(path: str, kind: ArtifactKind, exc: ArtifactParseError) -> None:
        parsed.failures.append(ArtifactFailure(source_file=path, kind=kind, message=exc.message))

    # 1. Document types: raw records first, so references between them can be resolved.
    records: dict[str, tuple[dict[str, Any], str]] = {}
    for path, namespace, _ in by_kind.get(ArtifactKind.DOCUMENT_TYPE, []):
        try:
            record = document_record(
                parse_values_file(extract_root / path, source_file=path, max_bytes=max_bytes)
            )
        except ArtifactParseError as exc:
            fail(path, ArtifactKind.DOCUMENT_TYPE, exc)
            continue
        if record is not None and namespace:
            records[namespace] = (record, path)

    def resolver(ref: str) -> dict[str, Any] | None:
        found = records.get(ref)
        return found[0] if found else None

    for namespace, (record, path) in sorted(records.items()):
        doc = document_from_record(record, namespace=namespace, source_file=path, resolver=resolver)
        parsed.document_types.append(doc)
        parsed.idocs.extend(idocs_from_document(doc))

    # 2. Service signatures (flow + java) and flow definitions.
    for kind in (ArtifactKind.FLOW_SERVICE, ArtifactKind.JAVA_SERVICE):
        for path, namespace, package_name in by_kind.get(kind, []):
            if not namespace:
                continue
            try:
                data = parse_values_file(extract_root / path, source_file=path, max_bytes=max_bytes)
            except ArtifactParseError as exc:
                fail(path, kind, exc)
                continue
            signature = parse_signature(data, source_file=path, resolver=resolver)
            parsed.service_outputs[namespace] = [f.name for f in signature.outputs]
            if kind is not ArtifactKind.FLOW_SERVICE:
                continue
            flow_path = str(PurePosixPath(path).with_name("flow.xml"))
            if not (extract_root / flow_path).is_file():
                parsed.failures.append(
                    ArtifactFailure(source_file=path, kind=kind, message="Flow service has no flow.xml")
                )
                continue
            comment = data.get("node_comment")
            try:
                parsed.flow_services.append(
                    parse_flow_xml(
                        extract_root / flow_path,
                        source_file=flow_path,
                        namespace=namespace,
                        package_name=package_name,
                        node_file=path,
                        signature=signature,
                        description=comment if isinstance(comment, str) and comment.strip() else None,
                        max_bytes=max_bytes,
                    )
                )
            except ArtifactParseError as exc:
                fail(flow_path, ArtifactKind.FLOW_DEFINITION, exc)

    # 3. IDoc structures observed in mappings (when no full definition is available).
    full = {i.basic_type for i in parsed.idocs}
    observed_paths = []
    for service in parsed.flow_services:
        for op in iter_map_operations(service.steps):
            for attr in ("from_path", "to_path", "field"):
                raw = getattr(op, attr, None)
                if isinstance(raw, str):
                    observed_paths.append((parse_path(raw), service.flow_file))
    parsed.idocs.extend(i for i in idocs_from_paths(observed_paths) if i.basic_type not in full)

    logger.info(
        "package_parsed",
        job_id=parsed.job_id,
        document_types=len(parsed.document_types),
        flow_services=len(parsed.flow_services),
        idocs=len(parsed.idocs),
        failures=len(parsed.failures),
    )
    return parsed


def extract_mappings(parsed: ParsedPackage, rules: MappingRules | None = None) -> MappingAnalysisResult:
    rules = rules or default_mapping_rules()
    service_outputs = {k: frozenset(v) for k, v in parsed.service_outputs.items()}
    service_outputs.update(rules.declared_outputs())
    documents = {d.namespace: d for d in parsed.document_types if d.namespace}
    extractor = MappingExtractor(rules)
    result = MappingAnalysisResult(
        job_id=parsed.job_id,
        package_name=", ".join(parsed.package_names) or None,
        idocs=parsed.idocs,
        unsupported_files=parsed.unsupported_files,
    )
    for failure in parsed.failures:
        result.issues.append(
            ValidationIssue(
                severity=ValidationSeverity.ERROR,
                code="artifact_parse_failed",
                message=failure.message,
                source_file=failure.source_file,
            )
        )
    for service in parsed.flow_services:
        trace = trace_flow(
            service,
            service_outputs=service_outputs,
            passthrough={r.service: r for r in rules.passthrough_services},
        )
        definition = extractor.extract(service, trace, documents)
        if any(m.mapping_type.value != "unmapped" for m in definition.field_mappings):
            result.mappings.append(definition)
    result.translation_objects = extractor.translation_objects()
    logger.info(
        "mappings_extracted",
        job_id=parsed.job_id,
        services=len(result.mappings),
        field_mappings=sum(len(d.field_mappings) for d in result.mappings),
    )
    return result
