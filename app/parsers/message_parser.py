"""Publish/subscribe wiring: triggers (``node.ndf``) and ``pub.publish:*`` calls in flows."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import Field, StrictStr

from app.core.exceptions import ArtifactParseError
from app.models.base import DomainModel
from app.models.flow import FlowService, FlowStep, InvokeStep, MapCopy, MapSet
from app.models.package import ArtifactKind, PackageInventory
from app.parsers.flow_path import parse_path
from app.parsers.is_values_parser import parse_values_file

_EQUALS = re.compile(r'%([^%]+)%\s*(?:L_EQUALS|==?)\s*"([^"]*)"')


class Subscription(DomainModel):
    trigger: StrictStr
    document_type: StrictStr
    service: StrictStr
    filter: StrictStr | None = None
    source_file: StrictStr

    def filter_values(self) -> dict[str, set[str]]:
        """Values each path is compared with. Several values for one path are alternatives."""
        values: dict[str, set[str]] = {}
        for path, value in _EQUALS.findall(self.filter or ""):
            values.setdefault(normalise(path), set()).add(value)
        return values


class Publication(DomainModel):
    service: StrictStr
    document_type: StrictStr
    variables: list[StrictStr] = Field(default_factory=list, description="Pipeline variables published.")


def normalise(path: str) -> str:
    return "/".join(p.strip() for p in re.sub(r"\[\d*\]", "", path).strip("/").split("/"))


def read_subscriptions(
    root: Path, inventory: PackageInventory, *, max_bytes: int
) -> tuple[list[Subscription], list[str]]:
    found: list[Subscription] = []
    warnings: list[str] = []
    for artifact in inventory.artifacts:
        if artifact.kind is not ArtifactKind.TRIGGER or not artifact.namespace:
            continue
        path = artifact.relative_path
        try:
            data = parse_values_file(root / path, source_file=path, max_bytes=max_bytes)
        except ArtifactParseError as exc:
            warnings.append(f"Trigger {artifact.namespace} could not be read: {exc.message}")
            continue
        trigger = data.get("trigger")
        conditions = trigger.get("conditions") if isinstance(trigger, dict) else None
        before = len(found)
        for condition in conditions if isinstance(conditions, list) else []:
            body = condition.get("data") if isinstance(condition, dict) else None
            service = body.get("serviceName") if isinstance(body, dict) else None
            if not isinstance(service, str):
                continue
            for pair in _message_types(body):
                filter_text = pair.get("filter")
                found.append(
                    Subscription(
                        trigger=artifact.namespace,
                        document_type=pair["messageType"],
                        service=service,
                        filter=filter_text.strip() if isinstance(filter_text, str) else None,
                        source_file=path,
                    )
                )
        if len(found) == before:
            warnings.append(
                f"Trigger {artifact.namespace} has no readable document subscription "
                f"(type {data.get('trigger_type', '?')}); JMS triggers are not supported yet"
            )
    return found, warnings


def _message_types(node: Any) -> list[dict[str, Any]]:
    """Every (messageType, filter) pair below a trigger condition (one, or several for a join)."""
    if isinstance(node, dict):
        if isinstance(node.get("messageType"), str):
            return [node]
        return [pair for value in node.values() for pair in _message_types(value)]
    if isinstance(node, list):
        return [pair for value in node for pair in _message_types(value)]
    return []


def read_publications(service: FlowService) -> list[Publication]:
    by_type: dict[str, set[str]] = {}

    def walk(steps: list[FlowStep]) -> None:
        for step in steps:
            if step.disabled:
                continue
            if (
                isinstance(step, InvokeStep)
                and step.service.startswith("pub.publish:")
                and step.input_map is not None
            ):
                doc_type, variable = None, None
                for op in step.input_map.operations:
                    if op.disabled:
                        continue
                    if isinstance(op, MapSet) and parse_path(op.field).root == "documentTypeName":
                        doc_type = op.value
                    if isinstance(op, MapCopy) and parse_path(op.to_path).root == "document":
                        variable = parse_path(op.from_path).root
                if doc_type or (variable and ":" in variable):
                    variables = by_type.setdefault(doc_type or variable or "", set())
                    if variable:
                        variables.add(variable)
            walk(getattr(step, "children", None) or [])

    walk(service.steps)
    return [
        Publication(service=service.namespace, document_type=t, variables=sorted(v))
        for t, v in sorted(by_type.items())
    ]
