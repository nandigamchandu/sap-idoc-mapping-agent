"""Find the integrations of an upload, so the user can pick one.

* publisher -> document -> subscriber, when a trigger subscribes to what a flow publishes and the
  trigger's filter does not rule the publisher out;
* one service that subscribes to a document and publishes its result (subscribe -> map -> publish);
* a publisher or a subscriber alone, when the other half is not in the upload;
* a flow nothing in the upload starts (invoked from outside: REST, SOAP, scheduler, another package).

Copies of the same flow in several packages are offered once and named in ``notes``.
"""

from __future__ import annotations

import re
from collections import Counter

from pydantic import Field, StrictStr

from app.agent.delivery import find_delivery
from app.agent.project import Project
from app.models.base import DomainModel
from app.models.mapping import FieldMapping, MappingDefinition, MappingType
from app.parsers.flow_path import parse_path
from app.parsers.message_parser import Subscription, normalise
from app.parsers.sap_idoc_parser import idoc_type_of_path

BUILT_IN = re.compile(r"^(pub|wm)\.")


class Integration(DomainModel):
    id: StrictStr
    name: StrictStr
    style: StrictStr
    publisher: StrictStr | None = None
    subscriber: StrictStr | None = None
    entry: StrictStr
    via_document: StrictStr | None = None
    source: StrictStr
    targets: list[StrictStr]
    services: list[StrictStr]
    upstream: list[StrictStr] = Field(description="Services whose rows feed the intermediate document.")
    final: list[StrictStr] = Field(description="Services whose rows are the target rows.")
    delivery: list[StrictStr] = Field(
        default_factory=list, description="Scheduled services that write the file, with header and trailer."
    )
    delivery_note: StrictStr | None = Field(default=None, description="Set when the link must be confirmed.")
    missing_services: list[StrictStr] = Field(default_factory=list)
    notes: list[StrictStr] = Field(default_factory=list)


def document_targets(project: Project, service: str) -> list[str]:
    """Document-typed outputs a service writes (scalars such as counters are not mapping targets)."""
    definition = project.definitions.get(service)
    if definition is None:
        return []
    flow = project.services[service]
    records = {f.name for f in flow.signature.outputs if f.data_type in ("record", "recref")}
    scalars = {f.name for f in flow.signature.outputs} - records
    written = Counter(
        m.target_document
        for m in definition.field_mappings
        if m.target_document and m.mapping_type is not MappingType.UNMAPPED
    )
    return [d for d in written if d not in scalars]


def find_integrations(project: Project) -> list[Integration]:
    subscribers = {s.service for s in project.subscriptions}
    published: dict[str, list[str]] = {}
    for p in project.publications:
        published.setdefault(p.document_type, []).append(p.service)
    copies: dict[str, list[str]] = {}
    keep_publisher = _without_copies(project, [p.service for p in project.publications], copies)
    keep_subscriber = _without_copies(project, [s.service for s in project.subscriptions], copies)

    found: list[Integration] = []
    paired: set[str] = set()
    for document, publishers in published.items():
        for publisher in publishers:
            matching = [
                s
                for s in project.subscriptions
                if s.document_type == document and _filter_allows(project, publisher, s)
            ]
            if matching:
                paired.add(publisher)
            for s in {s.service: s for s in matching}.values():
                paired.add(s.service)
                if publisher in keep_publisher and s.service in keep_subscriber:
                    item = _build(project, publisher, s.service, document, "publish/subscribe")
                    if item:
                        found.append(item)
            if not matching and publisher in keep_publisher:
                item = _build(project, publisher, None, document, "publisher only")
                if item:
                    item.notes.append(f"No subscriber of {document} is in the upload")
                    found.append(item)
    for s in {s.service: s for s in project.subscriptions}.values():
        if s.service in paired or s.service not in keep_subscriber:
            continue
        item = _build(project, None, s.service, s.document_type, "subscriber only")
        if item:
            item.notes.append(f"The publisher of {s.document_type} is not in the upload")
            found.append(item)

    found = _join_own_publications(found)
    for item in found:
        _attach_delivery(project, item)
    called = {c for name, calls in project.calls.items() for c in calls if c != name}
    publishers_all = {p.service for p in project.publications}
    covered = {name for i in found for name in i.services}
    for name in sorted(project.services):
        if name in called | subscribers | publishers_all | covered:
            continue
        item = _build(project, None, name, None, "direct call")
        if item:
            item.notes.append("Nothing in the upload starts this flow; confirm how it is started")
            found.append(item)

    for item in found:
        for service in (item.publisher, item.subscriber):
            if service and copies.get(service):
                item.notes.append(f"Same logic also in: {', '.join(copies[service])}")
    return _unique(found)


def _join_own_publications(items: list[Integration]) -> list[Integration]:
    """Drop a "publisher only" entry whose rows an entry started by a trigger already holds.

    A service that a trigger starts and that publishes its result is one integration, not two.
    """
    result = list(items)
    for published in items:
        if published.style != "publisher only":
            continue
        started = [
            i
            for i in result
            if i.subscriber == published.publisher and set(published.targets) <= set(i.targets)
        ]
        if not started:
            continue
        result.remove(published)
        for item in started:
            if item.style == "subscriber only":
                item.style = "subscribe/publish"
            item.notes += [n for n in published.notes if n not in item.notes]
    return result


def _unique(items: list[Integration]) -> list[Integration]:
    seen: Counter[str] = Counter()
    for item in items:
        seen[item.id] += 1
        if seen[item.id] > 1:
            item.id = f"{item.id}-{seen[item.id]}"
    return items


def _signature(project: Project, service: str) -> frozenset[tuple[str, ...]] | None:
    rows: set[tuple[str, ...]] = set()
    package = service.split(":")[0].split(".")[0]
    for name in project.closure(service):
        definition = project.definitions.get(name)
        for m in definition.field_mappings if definition else []:
            if m.mapping_type is not MappingType.UNMAPPED:
                parts = (
                    m.target_field,
                    m.mapping_type.value,
                    m.source_field or "",
                    m.constant_value or "",
                    m.condition or "",
                    m.logic or "",
                )
                rows.add(tuple(p.replace(package, "") for p in parts))
    return frozenset(rows) or None


def _without_copies(project: Project, services: list[str], copies: dict[str, list[str]]) -> set[str]:
    """One representative per identical logic: the one a trigger starts, then the largest package."""
    started = {s.service for s in project.subscriptions}
    size = Counter(s.split(":")[0].split(".")[0] for s in project.services)
    groups: dict[object, list[str]] = {}
    for name in dict.fromkeys(services):
        groups.setdefault(_signature(project, name) or name, []).append(name)
    kept = set()
    for names in groups.values():
        names.sort(key=lambda n: (n not in started, -size[n.split(":")[0].split(".")[0]], n))
        kept.add(names[0])
        if len(names) > 1:
            copies[names[0]] = names[1:]
    return kept


def _filter_allows(project: Project, publisher: str, subscription: Subscription) -> bool:
    """False only when the values the publisher sets are all known and none passes the filter."""
    own: dict[str, set[str]] = {}
    for s in project.subscriptions:
        if s.service == publisher:
            for path, allowed in s.filter_values().items():
                own.setdefault(path, set()).update(allowed)
    for path, wanted in subscription.filter_values().items():
        rows = [
            m
            for name in project.closure(publisher)
            for m in _rows_to(
                project.definitions.get(name),
                document_names(project, publisher, subscription.document_type),
            )
            if normalise(m.target_field) == path
        ]
        if not rows:
            continue
        values: set[str] = set()
        known = True
        for m in rows:
            if m.constant_value is not None:
                values.add(m.constant_value)
                continue
            source = normalise(m.source_field or "")
            match = next((v for p, v in own.items() if source == p or source.endswith("/" + p)), None)
            if match and m.mapping_type in (MappingType.DIRECT, MappingType.CONDITIONAL):
                values |= match
            else:
                known = False
        if known and not values & wanted:
            return False
    return True


def _rows_to(definition: MappingDefinition | None, names: set[str]) -> list[FieldMapping]:
    if definition is None:
        return []
    return [
        m
        for m in definition.field_mappings
        if m.target_document in names and m.mapping_type is not MappingType.UNMAPPED
    ]


def document_names(project: Project, publisher: str | None, document: str | None) -> set[str]:
    """The published document type and the pipeline variables the publisher published it from."""
    names: set[str] = {document} if document else set()
    for p in project.publications:
        if p.service == publisher and p.document_type == document:
            names.update(p.variables)
    return names


def _build(
    project: Project, publisher: str | None, subscriber: str | None, document: str | None, style: str
) -> Integration | None:
    up = [
        n
        for n in (project.closure(publisher) if publisher else [])
        if _rows_to(project.definitions.get(n), document_names(project, publisher, document))
    ]
    down_closure = project.closure(subscriber) if subscriber else []
    down = [n for n in down_closure if document_targets(project, n)]
    if subscriber:
        # A map whose document another map of the same run reads is an intermediate step.
        read = {
            f.name
            for n in down
            for f in project.services[n].signature.inputs
            if f.data_type in ("record", "recref") and ":" in f.name
        }
        inner = [n for n in down if set(document_targets(project, n)) <= read]
        final = [n for n in down if n not in inner] or down
        upstream = [*up, *(n for n in down if n not in final)]
    else:
        final, upstream = up, []
    if not final:
        return None
    entry = publisher or subscriber
    assert entry is not None
    services = list(dict.fromkeys([*(project.closure(publisher) if publisher else []), *down_closure]))
    targets = (
        [document]
        if not subscriber and document
        else list(dict.fromkeys(t for n in final for t in document_targets(project, n)))
    )
    source = _source_name(project, upstream or final) or document or "input"
    names = [_target_name(project, final, t) for t in targets[:3]]
    if subscriber and not publisher and document:
        # The trigger's document is the input. A field inside it, such as "data" above data/IDOC/...,
        # would otherwise be taken for the name of the source.
        source = _short(document)
        if source in names:  # same name in two packages: say which is which
            source = f"{_package(document)}:{source}"
            names = [f"{_package(t)}:{n}" if ":" in t else n for t, n in zip(targets, names, strict=False)]
    missing = _missing(project, services)
    shown = ", ".join(names)
    shown += f" +{len(targets) - 3}" if len(targets) > 3 else ""
    route = " → ".join(_short(n) for n in (publisher, subscriber) if n)
    return Integration(
        id=re.sub(r"[^a-z0-9]+", "-", f"{route} {document or ''}".lower()).strip("-")[:90],
        name=f"{source} → {shown} ({route})",
        style=style,
        publisher=publisher,
        subscriber=subscriber,
        entry=entry,
        via_document=document,
        source=source,
        targets=targets,
        services=services,
        upstream=upstream,
        final=final,
        missing_services=missing,
    )


def _missing(project: Project, services: list[str]) -> list[str]:
    called = {c for n in services for c in project.calls.get(n, ()) if not BUILT_IN.match(c)}
    return sorted(called - project.known_services)


def _attach_delivery(project: Project, item: Integration) -> None:
    delivery = find_delivery(project, item.subscriber) if item.subscriber else None
    if delivery is None:
        return
    item.delivery = delivery.services
    item.services = list(dict.fromkeys([*item.services, *delivery.services]))
    item.missing_services = _missing(project, item.services)
    item.notes.append(f"File is written by a scheduled service: {delivery.reason}")
    if not delivery.certain:
        item.delivery_note = delivery.reason


def _short(name: str) -> str:
    return name.rsplit(":", 1)[-1]


def _package(name: str) -> str:
    return name.split(":")[0].split(".")[0]


def _target_name(project: Project, final: list[str], target: str) -> str:
    """The document type behind an output variable, which says more than the variable's name."""
    for service in final:
        for f in project.services[service].signature.outputs:
            if f.name == target and f.reference:
                return _short(f.reference)
    return _short(target)


def _source_name(project: Project, services: list[str]) -> str | None:
    idocs: Counter[str] = Counter()
    documents: Counter[str] = Counter()
    for name in services:
        for m in project.definitions[name].field_mappings:
            for source in (m.source_field or "").split("; "):
                idoc = idoc_type_of_path(parse_path(source)) if source else None
                if idoc:
                    idocs[idoc] += 1
            for source in (m.source_document or "").split("; "):
                if source:
                    documents[_short(source)] += 1
    best = idocs or documents
    return best.most_common(1)[0][0] if best else None


def pick(integrations: list[Integration], choice: str) -> Integration | None:
    """By number, id, or a name only one integration has."""
    if choice.isdigit() and 1 <= int(choice) <= len(integrations):
        return integrations[int(choice) - 1]
    exact = [i for i in integrations if i.id == choice]
    if exact:
        return exact[0]
    named = [i for i in integrations if choice.casefold() in i.name.casefold()]
    return named[0] if len(named) == 1 else None
