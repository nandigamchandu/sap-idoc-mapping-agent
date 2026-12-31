"""Load an upload (package ZIPs, folders, nested ZIPs, XSDs) into one analysed project."""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from app.config import Settings
from app.core.exceptions import AppError, ArtifactParseError, InvalidUploadError, UnsafeArchiveError
from app.models.document import DocumentDefinition
from app.models.flow import FlowService, FlowStep, InvokeStep, MapCopy, MapInvoke, MapOperation
from app.models.mapping import FieldMapping, MappingDefinition, MappingType
from app.models.package import ArtifactKind, PackageInventory
from app.parsers.flat_file_schema import FlatFileSchema, read_flat_file_schemas
from app.parsers.flow_lineage import trace_flow
from app.parsers.flow_parser import iter_map_operations
from app.parsers.flow_path import parse_path
from app.parsers.inventory import build_inventory
from app.parsers.mapping_extractor import MappingExtractor
from app.parsers.mapping_rules import MappingRules, load_mapping_rules
from app.parsers.message_parser import Publication, Subscription, read_publications, read_subscriptions
from app.parsers.webmethods_parser import ParsedPackage, parse_package
from app.parsers.xsd_parser import parse_xsd_file
from app.parsers.zip_parser import ArchiveLimits, extract_zip_safely

_MAX_NESTING = 4
# Calls that hand a finished document over, and the input that carries it.
_DELIVERY_INPUTS = {
    "pub.flatFile:convertToString": "ffValues",
    "pub.xml:documentToXMLString": "document",
    "pub.json:documentToJSONString": "document",
}


class InputError(AppError):
    code = "invalid_input"
    status_code = 422


@dataclass
class Project:
    root: Path
    inventory: PackageInventory
    parsed: ParsedPackage
    rules: MappingRules
    definitions: dict[str, MappingDefinition]
    subscriptions: list[Subscription]
    publications: list[Publication]
    schemas: list[DocumentDefinition]
    flat_files: list[FlatFileSchema] = field(default_factory=list)
    calls: dict[str, set[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def services(self) -> dict[str, FlowService]:
        return {s.namespace: s for s in self.parsed.flow_services}

    @property
    def known_services(self) -> set[str]:
        return set(self.parsed.service_outputs) | set(self.services)

    @property
    def java_services(self) -> set[str]:
        return {
            a.namespace
            for a in self.inventory.artifacts
            if a.kind is ArtifactKind.JAVA_SERVICE and a.namespace
        }

    @property
    def documents(self) -> dict[str, DocumentDefinition]:
        return {d.namespace: d for d in self.parsed.document_types if d.namespace}

    def closure(self, service: str) -> list[str]:
        """The service and every flow of the upload it runs, directly or indirectly."""
        seen, stack = [], [service]
        while stack:
            name = stack.pop()
            if name in seen or name not in self.services:
                continue
            seen.append(name)
            stack.extend(sorted(self.calls.get(name, ()), reverse=True))
        return seen


def _limits(settings: Settings) -> ArchiveLimits:
    return ArchiveLimits(
        max_extracted_bytes=settings.max_extracted_size_bytes,
        max_entries=settings.max_archive_entries,
        max_compression_ratio=settings.max_compression_ratio,
    )


def _folder_name(path: Path, taken: set[str]) -> str:
    base = re.sub(r"[^\w.-]", "_", path.stem) or "input"
    name, n = base, 2
    while name.casefold() in taken:
        name, n = f"{base}_{n}", n + 1
    taken.add(name.casefold())
    return name


def stage_inputs(inputs: list[Path], staging: Path, settings: Settings) -> list[str]:
    """Copy or extract every input below ``staging``; ZIPs inside ZIPs are opened too."""
    warnings: list[str] = []
    taken: set[str] = set()
    limits = _limits(settings)
    for item in inputs:
        if not item.exists():
            raise InputError(f"Input not found: {item}")
        if item.is_dir():
            shutil.copytree(item, staging / _folder_name(item, taken), symlinks=False)
        elif item.suffix.lower() == ".zip":
            extract_zip_safely(item, staging / _folder_name(item, taken), limits)
        else:
            target = staging / "files" / item.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, target)
    for _ in range(_MAX_NESTING):
        nested = sorted(p for p in staging.rglob("*") if p.is_file() and p.suffix.lower() == ".zip")
        if not nested:
            return warnings
        for archive in nested:
            target = archive.with_name(archive.name + ".content")
            try:
                extract_zip_safely(archive, target, limits)
            except (InvalidUploadError, UnsafeArchiveError) as exc:
                warnings.append(f"ZIP inside the upload was not opened: {archive.name}: {exc.message}")
            archive.unlink()
    warnings.append(f"ZIPs nested deeper than {_MAX_NESTING} levels were not opened")
    return warnings


def _tmf_values(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise InputError(f"TMF values file could not be read: {path.name}") from exc
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise InputError('TMF values file must be a JSON object of name to text, e.g. {"IDOCType": "X"}')
    return data


def load_project(inputs: list[Path], staging: Path, settings: Settings) -> Project:
    warnings = stage_inputs(inputs, staging, settings)
    max_bytes = settings.max_parse_file_size_bytes
    inventory = build_inventory(
        staging, job_id="0" * 32, source_archive=", ".join(p.name for p in inputs), max_parse_bytes=max_bytes
    )
    parsed = parse_package(staging, inventory, max_bytes=max_bytes)
    if not parsed.flow_services:
        raise InputError("No webMethods flow services found in the input")
    rules = load_mapping_rules(settings.mapping_rules_path)
    if settings.tmf_values_path:
        rules = rules.model_copy(update={"setting_values": _tmf_values(settings.tmf_values_path)})
    subscriptions, trigger_warnings = read_subscriptions(staging, inventory, max_bytes=max_bytes)
    publications = [p for s in parsed.flow_services for p in read_publications(s)]
    schemas: list[DocumentDefinition] = []
    for path in sorted(staging.rglob("*.xsd")):
        name = path.relative_to(staging).as_posix()
        try:
            result = parse_xsd_file(path, source_file=name, max_bytes=max_bytes)
        except ArtifactParseError as exc:
            warnings.append(f"XSD {name} could not be read: {exc.message}")
            continue
        schemas += [*result.type_documents, *result.documents]
    flat_files, schema_warnings = read_flat_file_schemas(staging, inventory, max_bytes=max_bytes)
    warnings += [*trigger_warnings, *schema_warnings]
    warnings += [f"{f.source_file} could not be read: {f.message}" for f in parsed.failures]
    project = Project(
        root=staging,
        inventory=inventory,
        parsed=parsed,
        rules=rules,
        definitions={},
        subscriptions=subscriptions,
        publications=publications,
        schemas=schemas,
        flat_files=flat_files,
        calls={s.namespace: invoked_services(s) for s in parsed.flow_services},
        warnings=warnings,
    )
    project.definitions = _extract(project)
    return project


def invoked_services(service: FlowService) -> set[str]:
    found: set[str] = set()

    def walk(steps: list[FlowStep]) -> None:
        for step in steps:
            if step.disabled:
                continue
            if isinstance(step, InvokeStep):
                found.add(step.service)
            walk(getattr(step, "children", None) or [])

    walk(service.steps)
    for op in iter_map_operations(service.steps):
        name = getattr(op, "service", None)
        if isinstance(name, str) and not op.disabled:
            found.add(name)
    return found


def _delivered_variables(service: FlowService, publications: list[Publication]) -> dict[str, str]:
    """Documents this flow hands over without declaring them as outputs: variable -> document name."""
    declared = {f.name for f in service.signature.outputs}
    found = {
        variable: p.document_type
        for p in publications
        if p.service == service.namespace
        for variable in p.variables
    }

    def walk(steps: list[FlowStep]) -> None:
        for step in steps:
            if step.disabled:
                continue
            if (
                isinstance(step, InvokeStep)
                and (wanted := _DELIVERY_INPUTS.get(step.service))
                and step.input_map is not None
            ):
                for op in step.input_map.operations:
                    if isinstance(op, MapCopy) and not op.disabled and parse_path(op.to_path).root == wanted:
                        root = parse_path(op.from_path).root
                        found.setdefault(root, root)
            walk(getattr(step, "children", None) or [])

    walk(service.steps)
    return {v: d for v, d in found.items() if v not in declared}


def _taken_outputs(services: list[FlowService]) -> dict[str, set[str]]:
    """What callers copy out of a flow that declares no outputs: flow -> variable names.

    Designer does not require a signature, so the callers are the only statement of what such a
    flow returns.
    """
    undeclared = {
        s.namespace: {f.name for f in s.signature.inputs} for s in services if not s.signature.outputs
    }
    found: dict[str, set[str]] = {}

    def take(callee: str, operations: list[MapOperation]) -> None:
        if callee not in undeclared:
            return
        for op in operations:
            if isinstance(op, MapCopy) and not op.disabled:
                root = parse_path(op.from_path).root
                if root not in undeclared[callee]:
                    found.setdefault(callee, set()).add(root)

    def walk(steps: list[FlowStep]) -> None:
        for step in steps:
            if step.disabled:
                continue
            if isinstance(step, InvokeStep) and step.output_map is not None:
                take(step.service, step.output_map.operations)
            walk(getattr(step, "children", None) or [])

    for service in services:
        walk(service.steps)
        for op in iter_map_operations(service.steps):
            if isinstance(op, MapInvoke) and not op.disabled:
                take(op.service, op.output_ops)
    return found


def trace_into(project: Project, service: str, variables: set[str]) -> list[FieldMapping]:
    """Rows for pipeline variables a flow fills without declaring them as outputs."""
    rules = project.rules
    outputs = {k: frozenset(v) for k, v in project.parsed.service_outputs.items()}
    outputs.update(rules.declared_outputs())
    trace = trace_flow(
        project.services[service],
        service_outputs=outputs,
        passthrough={r.service: r for r in rules.passthrough_services},
        extra_targets=variables,
    )
    definition = MappingExtractor(rules).extract(project.services[service], trace, {})
    return [
        m
        for m in definition.field_mappings
        if m.target_document in variables and m.mapping_type is not MappingType.UNMAPPED
    ]


def _extract(project: Project) -> dict[str, MappingDefinition]:
    rules = project.rules
    outputs = {k: frozenset(v) for k, v in project.parsed.service_outputs.items()}
    outputs.update(rules.declared_outputs())
    passthrough = {r.service: r for r in rules.passthrough_services}
    taken = _taken_outputs(project.parsed.flow_services)
    for name, variables in sorted(taken.items()):
        project.warnings.append(
            f"{name} declares no outputs; taken from what its callers copy: {', '.join(sorted(variables))}"
        )
        outputs[name] = outputs.get(name, frozenset()) | variables
    extractor = MappingExtractor(rules)
    result: dict[str, MappingDefinition] = {}
    for service in project.parsed.flow_services:
        delivered = _delivered_variables(service, project.publications)
        returned = taken.get(service.namespace, set())
        trace = trace_flow(
            service,
            service_outputs=outputs,
            passthrough=passthrough,
            extra_targets=set(delivered) | returned,
        )
        definition = extractor.extract(service, trace, project.documents)
        kept = []
        for m in definition.field_mappings:
            called = m.transformation.service if m.transformation else None
            if m.target_document in delivered:
                if called in project.services:
                    continue  # the called map's own rows document this
                m.target_document = delivered[m.target_document]
            elif m.target_document in returned and m.target_field == m.target_document:
                continue  # a plain value handed back to the caller is not a document field
            kept.append(m)
        definition.field_mappings = kept
        if any(m.mapping_type is not MappingType.UNMAPPED for m in kept):
            result[service.namespace] = definition
    return result
