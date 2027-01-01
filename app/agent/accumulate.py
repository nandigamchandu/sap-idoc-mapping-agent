"""Recognise a value a loop builds up: taken as it is the first time, then added to itself.

The flow shape is ``LOOP { BRANCH on v { $null: item -> v; $default: v = service(v, ..., item) } }``.
Only this structure is read; no service, variable or field names are assumed.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from app.models.flow import (
    BranchStep,
    FlowStep,
    InvokeStep,
    LoopStep,
    MapCopy,
    MapInvoke,
    MapOperation,
    MapSet,
    MapStep,
)
from app.parsers.flow_path import parse_path

_SO_FAR = "the value so far"


@dataclass(frozen=True)
class Accumulation:
    variable: str
    item: str
    service: str
    arguments: tuple[tuple[str, str], ...]

    @property
    def wording(self) -> str:
        arguments = ", ".join(f"{name} = {value}" for name, value in self.arguments)
        return (
            f"built up over the loop: the first {self.item} as it is, each next one added by "
            f"{self.service.rsplit(':', 1)[-1]} ({arguments})"
        )


def find_accumulations(steps: list[FlowStep], in_loop: bool = False) -> Iterator[Accumulation]:
    for step in steps:
        if step.disabled:
            continue
        if in_loop and isinstance(step, BranchStep) and step.switch and not step.label_expressions:
            found = _accumulation(step)
            if found:
                yield found
        yield from find_accumulations(
            getattr(step, "children", None) or [], in_loop or isinstance(step, LoopStep)
        )


def _accumulation(branch: BranchStep) -> Accumulation | None:
    cases = {c.label: c for c in branch.children if not c.disabled}
    if set(cases) != {"$null", "$default"} or not branch.switch:
        return None
    variable = parse_path(branch.switch).key
    first = [
        op
        for op in _operations([cases["$null"]])
        if isinstance(op, MapCopy) and parse_path(op.to_path).key == variable
    ]
    if len(first) != 1:
        return None
    item = parse_path(first[0].from_path).key
    for service, inputs, outputs in _calls([cases["$default"]]):
        if not any(isinstance(o, MapCopy) and parse_path(o.to_path).key == variable for o in outputs):
            continue
        arguments: list[tuple[str, str]] = []
        used: set[tuple[str, ...]] = set()
        for op in inputs:
            if isinstance(op, MapCopy):
                source = parse_path(op.from_path).key
                used.add(source)
                arguments.append((parse_path(op.to_path).root, _name(source, variable)))
            elif isinstance(op, MapSet) and op.value is not None:
                arguments.append((parse_path(op.field).root, f"'{op.value}'"))
        if {variable, item} <= used:
            return Accumulation(_join(variable), _name(item, variable), service, tuple(arguments))
    return None


def _join(key: Iterable[str]) -> str:
    return "/".join(part.strip() for part in key)


def _name(key: tuple[str, ...], variable: tuple[str, ...]) -> str:
    return _SO_FAR if key == variable else _join(key[-2:])


def _operations(steps: list[FlowStep]) -> Iterator[MapOperation]:
    for step in steps:
        if step.disabled:
            continue
        if isinstance(step, MapStep):
            yield from (op for op in step.map.operations if not op.disabled)
        yield from _operations(getattr(step, "children", None) or [])


def _calls(steps: list[FlowStep]) -> Iterator[tuple[str, list[MapOperation], list[MapOperation]]]:
    """Every service call in a step tree as (service, input operations, output operations)."""
    for step in steps:
        if step.disabled:
            continue
        if isinstance(step, InvokeStep):
            inputs = step.input_map.operations if step.input_map else []
            outputs = step.output_map.operations if step.output_map else []
            yield step.service, inputs, outputs
        elif isinstance(step, MapStep):
            for op in step.map.operations:
                if isinstance(op, MapInvoke) and not op.disabled:
                    yield op.service, op.input_ops, op.output_ops
        yield from _calls(getattr(step, "children", None) or [])
