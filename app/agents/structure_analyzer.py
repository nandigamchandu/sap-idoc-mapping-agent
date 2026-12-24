"""Structure analysis (deterministic): service roles, call graph and document chains.

* Role: from the service signature and the IDoc paths it reads or writes.
* Call graph: INVOKE / MAPINVOKE targets that are services of the uploaded packages.
* Chains: service A writes a document-typed pipeline variable that service B reads
  (e.g. IDoc → ``SyncItemMaster`` canonical → MARC). Only document-typed variables
  (IS names them after their type, ``pkg.folder:Doc``) are joined, so generic names
  like ``value`` never create false chains.
"""

from __future__ import annotations

from collections import defaultdict

from app.models.analysis import DocumentChain, ServiceProfile, ServiceRole, StructureAnalysis
from app.models.flow import FlowService, InvokeStep
from app.parsers.flow_parser import iter_map_operations
from app.parsers.flow_path import parse_path
from app.parsers.sap_idoc_parser import idoc_type_of_path
from app.parsers.webmethods_parser import ParsedPackage

_DOCUMENT_TYPES = ("record", "recref")


def _invoked_services(service: FlowService) -> set[str]:
    found: set[str] = set()
    stack = list(service.steps)
    while stack:
        step = stack.pop()
        if isinstance(step, InvokeStep) and not step.disabled:
            found.add(step.service)
        stack.extend(getattr(step, "children", None) or [])
    for op in iter_map_operations(service.steps):
        service_name = getattr(op, "service", None)
        if isinstance(service_name, str) and not op.disabled:
            found.add(service_name)
    return found


def _idoc_usage(service: FlowService) -> tuple[set[str], set[str]]:
    """IDoc basic types read and written. Reading the service's own output (e.g. to append
    segments to it) is not an IDoc input."""
    own_outputs = {f.name for f in service.signature.outputs}
    reads: set[str] = set()
    writes: set[str] = set()
    for op in iter_map_operations(service.steps):
        if op.disabled:
            continue
        for attr, bucket in (("from_path", reads), ("to_path", writes), ("field", writes)):
            raw = getattr(op, attr, None)
            if not isinstance(raw, str):
                continue
            path = parse_path(raw)
            if bucket is reads and path.root in own_outputs:
                continue
            basic_type = idoc_type_of_path(path)
            if basic_type:
                bucket.add(basic_type)
    return reads, writes


def _role(
    reads: set[str],
    writes: set[str],
    sources: list[str],
    targets: list[str],
    calls_internal: bool,
    has_outputs: bool,
) -> ServiceRole:
    if reads and targets:
        return ServiceRole.IDOC_INBOUND
    if writes:
        return ServiceRole.IDOC_OUTBOUND
    if targets and sources:
        return ServiceRole.DOCUMENT_MAP
    if calls_internal:
        return ServiceRole.PROCESS
    if has_outputs:
        return ServiceRole.UTILITY
    return ServiceRole.NO_OUTPUTS


def analyze_structure(parsed: ParsedPackage) -> StructureAnalysis:
    internal = {s.namespace for s in parsed.flow_services} | set(parsed.service_outputs)
    profiles: dict[str, ServiceProfile] = {}
    output_roots: dict[str, set[str]] = {}
    input_roots: dict[str, set[str]] = {}

    for service in parsed.flow_services:
        sig = service.signature
        sources = [f.reference or f.name for f in sig.inputs if f.data_type in _DOCUMENT_TYPES]
        targets = [f.reference or f.name for f in sig.outputs if f.data_type in _DOCUMENT_TYPES]
        invokes = sorted(_invoked_services(service) & internal - {service.namespace})
        reads, writes = _idoc_usage(service)
        profiles[service.namespace] = ServiceProfile(
            namespace=service.namespace,
            role=_role(reads, writes, sources, targets, bool(invokes), bool(sig.outputs)),
            source_documents=sources,
            target_documents=targets,
            idoc_types_read=sorted(reads),
            idoc_types_written=sorted(writes),
            invokes=invokes,
        )
        output_roots[service.namespace] = {
            f.name for f in sig.outputs if f.data_type in _DOCUMENT_TYPES and ":" in f.name
        }
        input_roots[service.namespace] = {
            f.name for f in sig.inputs if f.data_type in _DOCUMENT_TYPES and ":" in f.name
        }

    callers: dict[str, list[str]] = defaultdict(list)
    for namespace, profile in profiles.items():
        for callee in profile.invokes:
            callers[callee].append(namespace)
    for namespace, profile in profiles.items():
        profile.invoked_by = sorted(callers.get(namespace, []))

    chains = [
        DocumentChain(upstream_service=up, downstream_service=down, via_document=root)
        for up, roots_out in sorted(output_roots.items())
        for down, roots_in in sorted(input_roots.items())
        if up != down
        for root in sorted(roots_out & roots_in)
    ]
    return StructureAnalysis(services=sorted(profiles.values(), key=lambda p: p.namespace), chains=chains)
