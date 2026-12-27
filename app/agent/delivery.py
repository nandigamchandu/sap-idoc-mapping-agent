"""Find the scheduled service that writes the file of an integration, and the records it adds.

A subscriber often only stages its data; a scheduled sweep service later writes the file and puts a
header and a trailer around it. No flow calls the sweep, so the link is taken from
1. a scheduler flow that names the sweep service and shares an interface id with the subscriber, or
2. as a weaker hint, the same folder and the same staging services (reported as "confirm").
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

from app.agent.project import Project
from app.models.flow import FlowService, FlowStep, InvokeStep, MapCopy, MapSet
from app.parsers.flow_parser import iter_map_operations
from app.parsers.flow_path import parse_path

_INTERFACE_ID = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)+")
_BUILT_IN = re.compile(r"^(pub|wm)\.")
_MIN_FIELDS = 2


@dataclass
class Delivery:
    service: str
    reason: str
    certain: bool
    services: list[str] = field(default_factory=list)


def _constants(service: FlowService) -> set[str]:
    return {
        op.value.strip()
        for op in iter_map_operations(service.steps)
        if isinstance(op, MapSet) and not op.disabled and op.value
    }


def _interface_ids(project: Project, service: str) -> set[str]:
    names = {service.rsplit(":", 1)[-1]}
    return {v for v in _constants(project.services[service]) if _INTERFACE_ID.fullmatch(v)} - names


def _staging_folders(project: Project, services: list[str]) -> set[str]:
    return {
        call.split(":")[0]
        for s in services
        for call in project.calls.get(s, ())
        if call not in project.known_services and not _BUILT_IN.match(call) and "." in call.split(":")[0]
    }


def find_delivery(project: Project, subscriber: str) -> Delivery | None:
    own = project.closure(subscriber)
    ids = set().union(*(_interface_ids(project, s) for s in own))
    for name in sorted(project.services):
        if name in own:
            continue
        constants = _constants(project.services[name])
        scheduled = sorted(constants & set(project.services) - {name, *own})
        shared = sorted(ids & _interface_ids(project, name))
        if scheduled and shared:
            target = scheduled[0]
            return Delivery(
                target,
                f"{name} schedules {target} for interface id '{shared[0]}', which {subscriber} also uses",
                True,
                project.closure(target),
            )
    folder = subscriber.rsplit(":", 1)[0]
    called = {c for calls in project.calls.values() for c in calls}
    started = {s.service for s in project.subscriptions} | {p.service for p in project.publications}
    staging = {s for s in _staging_folders(project, own) if "staging" in s.lower()}
    for name in sorted(project.services):
        if name.rsplit(":", 1)[0] != folder or name in own or name in called | started:
            continue
        closure = project.closure(name)
        shared_folders = sorted(staging & _staging_folders(project, closure))
        if shared_folders:
            return Delivery(
                name,
                f"{name} is in the same folder and also uses {shared_folders[0]}; confirm that it "
                f"writes the file of {subscriber}",
                False,
                closure,
            )
    return None


def handed_over_records(project: Project, service: str) -> set[str]:
    """Documents built in the input of a service that is not in the upload, such as a header record.

    Only fields inside a record of the document count (``header/TRNH/ACTION``), which leaves out the
    flat documents used for logging and notifications.
    """
    fields: dict[str, set[str]] = defaultdict(set)

    def walk(steps: list[FlowStep]) -> None:
        for step in steps:
            if step.disabled:
                continue
            if (
                isinstance(step, InvokeStep)
                and step.input_map
                and step.service not in project.known_services
                and not _BUILT_IN.match(step.service)
            ):
                for op in step.input_map.operations:
                    if op.disabled or not isinstance(op, MapCopy | MapSet):
                        continue
                    path = parse_path(op.to_path if isinstance(op, MapCopy) else op.field)
                    if len(path.segments) >= 3:
                        fields[path.root].add(path.display)
            walk(getattr(step, "children", None) or [])

    walk(project.services[service].steps)
    return {root for root, paths in fields.items() if len(paths) >= _MIN_FIELDS}
