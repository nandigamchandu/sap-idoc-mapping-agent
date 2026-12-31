"""Deterministic data-flow (lineage) tracing through a webMethods flow service.

Real mappings rarely copy a source field straight into a target. Values travel
through temporary pipeline variables, service calls (INVOKE with INPUT/OUTPUT
maps), transformers inside MAP steps (MAPINVOKE), branches and loops. This module
symbolically executes the flow and records, for every write into a *target*
(a root declared in the service's output signature), the full provenance of the
value written.

Execution model (matching Integration Server semantics):

* Within a MAP step, links and transformer inputs read the pipeline as it was
  when the step started; writes go to the step's output pipeline.
* INVOKE: the INPUT map writes to the pipeline, the service runs, then the OUTPUT
  map runs. A variable that is absent when read is attributed to the most recent
  service call that declares it as an output (in-package signatures, documented
  WmPublic outputs). If no signature is known, the most recent call with an
  unknown signature is assumed and the result is flagged as *inferred*.
* BRANCH: every child is traced under its condition; variables assigned
  differently per branch become a ``Choice``. A missing ``$default`` adds an
  implicit "no label matched" path.
* SEQUENCE EXIT-ON=SUCCESS (try/catch idiom): later children run only if the
  preceding block failed, so they are traced under that condition.
* LOOP: traced once with a "for each" context; indices are ignored when matching paths.
* Disabled steps and operations are skipped (they never run) and counted.

Nothing is guessed silently. Unresolvable origins produce ``Unresolved`` nodes or
``inferred`` flags, which the mapping extractor turns into review notes.
"""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.models.flow import (
    BranchStep,
    ExitStep,
    FlowService,
    FlowStep,
    InvokeStep,
    LoopStep,
    MapBlock,
    MapCopy,
    MapDelete,
    MapInvoke,
    MapOperation,
    MapSet,
    MapStep,
    SequenceStep,
    SourceLocation,
)
from app.parsers.flow_path import PathSegment, PipelinePath, parse_path, template_references
from app.parsers.mapping_rules import MappingRules, PassthroughServiceRule, default_mapping_rules

Key = tuple[str, ...]
_MAX_ORIGIN_TEXT = 300


@lru_cache
def wmpublic_outputs() -> dict[str, frozenset[str]]:
    data = json.loads((Path(__file__).parent / "data" / "wmpublic_outputs.json").read_text(encoding="utf-8"))
    return {k: frozenset(v) for k, v in data.items() if not k.startswith("_")}


# --- provenance -------------------------------------------------------------------------------


@dataclass(frozen=True)
class OpRef:
    """The flow element responsible for a value (evidence)."""

    location: SourceLocation
    snippet: str


@dataclass(frozen=True)
class SourceRef:
    path: PipelinePath
    declared: bool  # root is a declared service input


@dataclass(frozen=True)
class Constant:
    value: str
    op: OpRef


@dataclass(frozen=True)
class Structured:
    """A non-string MAPSET value (e.g. a lookup table); ``refs`` resolves %var% references."""

    value: Any
    refs: tuple[tuple[str, Prov], ...]
    op: OpRef


@dataclass(frozen=True)
class Template:
    """A VARIABLES=true string with %var% references."""

    text: str
    refs: tuple[tuple[str, Prov], ...]
    op: OpRef


@dataclass(frozen=True)
class Call:
    service: str
    inputs: tuple[tuple[str, Prov], ...]
    op: OpRef
    transformer: bool  # MAPINVOKE (True) or INVOKE step (False)

    def input(self, name: str) -> Prov | None:
        """Input by parameter name; list markers/indices in the recorded name are ignored."""
        return next((p for n, p in self.inputs if n == name or n.split("[", 1)[0] == name), None)


@dataclass(frozen=True)
class CallOutput:
    call: Call
    output: PipelinePath
    inferred: bool  # output attributed without a known signature


@dataclass(frozen=True)
class Copied:
    """A value passed on by a MAPCOPY (kept for evidence)."""

    inner: Prov
    op: OpRef


@dataclass(frozen=True)
class Choice:
    options: tuple[tuple[str, Prov | None], ...]  # (condition, value or None when unassigned)


@dataclass(frozen=True)
class Unresolved:
    reason: str
    path: PipelinePath | None = None


@dataclass(frozen=True)
class Unset:
    """The field has no value on this path (e.g. absent from an initialising structure)."""


@dataclass(frozen=True)
class Record:
    """A document value: an optional whole-record origin plus fields assigned individually.

    ``fields`` holds (suffix below the record, provenance) for every descendant set in the pipeline.
    """

    base: Prov | None
    fields: tuple[tuple[tuple[PathSegment, ...], Prov], ...] = ()


Prov = (
    SourceRef | Constant | Structured | Template | CallOutput | Copied | Choice | Unresolved | Record | Unset
)


def _names(segments: tuple[PathSegment, ...]) -> tuple[str, ...]:
    return tuple(s.name for s in segments)


def derive(prov: Prov | None, suffix: tuple[PathSegment, ...]) -> Prov:
    """Provenance of ``<record>/<suffix>`` when the record as a whole has provenance ``prov``."""
    if not suffix:
        return prov if prov is not None else Unresolved("value not assigned")
    if isinstance(prov, Copied):
        return Copied(derive(prov.inner, suffix), prov.op)
    if isinstance(prov, SourceRef):
        return SourceRef(prov.path.child(suffix), prov.declared)
    if isinstance(prov, CallOutput):
        return CallOutput(prov.call, prov.output.child(suffix), prov.inferred)
    if isinstance(prov, Choice):
        return Choice(tuple((c, derive(p, suffix) if p is not None else None) for c, p in prov.options))
    if isinstance(prov, Structured):
        node: Any = prov.value
        for segment in suffix:
            node = node.get(segment.name) if isinstance(node, dict) else None
            if node is None:
                return Unset()
        return Constant(node, prov.op) if isinstance(node, str) else Structured(node, prov.refs, prov.op)
    if isinstance(prov, Unset):
        return Unset()
    if isinstance(prov, Record):
        wanted = _names(suffix)
        for field_suffix, value in reversed(prov.fields):
            names = _names(field_suffix)
            if wanted[: len(names)] == names:
                return derive(value, suffix[len(names) :])
        return derive(prov.base, suffix) if prov.base is not None else Unresolved("field not assigned", None)
    return Unresolved(f"field '{'/'.join(s.name for s in suffix)}' read from a non-document value")


# --- pipeline state ---------------------------------------------------------------------------


@dataclass
class _Entry:
    prov: Prov
    seq: int
    path: PipelinePath


@dataclass
class _InvokeEvent:
    seq: int
    call: Call
    outputs: frozenset[str] | None  # None = signature unknown


@dataclass
class _State:
    values: dict[Key, _Entry] = field(default_factory=dict)
    tombstones: dict[Key, int] = field(default_factory=dict)
    invokes: list[_InvokeEvent] = field(default_factory=list)

    def copy(self) -> _State:
        return _State(dict(self.values), dict(self.tombstones), list(self.invokes))

    def write(self, path: PipelinePath, prov: Prov, seq: int) -> None:
        key = path.key
        for k in [k for k in self.values if k[: len(key)] == key]:
            del self.values[k]
        for k in [k for k in self.tombstones if k[: len(key)] == key]:
            del self.tombstones[k]
        self.values[key] = _Entry(prov, seq, path)

    def delete(self, key: Key, seq: int) -> None:
        for k in [k for k in self.values if k[: len(key)] == key]:
            del self.values[k]
        self.tombstones[key] = seq


# --- trace output -----------------------------------------------------------------------------


@dataclass(frozen=True)
class TargetAssignment:
    target: PipelinePath
    prov: Prov
    conditions: tuple[str, ...]
    context: tuple[str, ...]
    op: OpRef


@dataclass
class TraceResult:
    service: str
    assignments: list[TargetAssignment] = field(default_factory=list)
    skipped_disabled: int = 0
    warnings: list[str] = field(default_factory=list)


# --- tracer -----------------------------------------------------------------------------------


def _snippet(op: MapOperation) -> str:
    if isinstance(op, MapCopy):
        return f'MAPCOPY FROM="{op.from_path}" TO="{op.to_path}"'
    if isinstance(op, MapSet):
        value = op.value if op.value is not None else json.dumps(op.structured_value, default=str)
        return f'MAPSET FIELD="{op.field}" VARIABLES="{str(op.variables).lower()}" value={value!r}'
    if isinstance(op, MapDelete):
        return f'MAPDELETE FIELD="{op.field}"'
    return f'MAPINVOKE SERVICE="{op.service}"'


class FlowTracer:
    def __init__(
        self,
        service: FlowService,
        *,
        service_outputs: dict[str, frozenset[str]] | None = None,
        passthrough: dict[str, PassthroughServiceRule] | None = None,
        extra_targets: set[str] | None = None,
    ) -> None:
        self.service = service
        self.passthrough = passthrough or {}
        self.inputs = {f.name for f in service.signature.inputs}
        # Declared outputs, plus any pipeline roots the caller wants documented (e.g. records
        # handed to a header-building service).
        self.targets = {f.name for f in service.signature.outputs} | (extra_targets or set())
        # Variables this flow writes itself. An absent read of one of these means "not set on
        # this path", not "provided by the caller".
        self.locals = _written_roots(service)
        self.assembled = _written_roots(service, fields_only=True)
        self.known_outputs = {**wmpublic_outputs(), **(service_outputs or {})}
        self.result = TraceResult(service=service.namespace)
        self._seq = itertools.count()
        self._conditions: list[str] = []
        self._reasons: list[str | None] = []  # short form of each open condition
        self._flags: dict[Key, list[str | None]] = {}  # variable -> why it was set
        self._context: list[str] = []
        self._first_origin: dict[str, _InvokeEvent] = {}
        # (target key, conditions) -> ids of values already emitted; avoids re-documenting list
        # elements that are merely carried along (e.g. when a list is appended to).
        self._emitted: dict[tuple[Key, tuple[str, ...]], set[int]] = {}

    # --- entry point ------------------------------------------------------------------------

    def trace(self) -> TraceResult:
        if not self.targets:
            self.result.warnings.append("Service declares no outputs; no target fields to document")
        self._steps(self.service.steps, _State())
        return self.result

    # --- reads ------------------------------------------------------------------------------

    def read(self, state: _State, path: PipelinePath) -> Prov:
        key = path.key
        if not key:
            return Unresolved("empty path", path)
        n = len(key)
        descendants = sorted(
            (e for k, e in state.values.items() if len(k) > n and k[:n] == key), key=lambda e: e.seq
        )
        base = self._read_base(state, path, has_descendants=bool(descendants))
        if not descendants:
            return base if base is not None else Unresolved("value not assigned", path)
        if isinstance(base, Record):
            base = base.base
        explicit = tuple((e.path.segments[n:], e.prov) for e in descendants)
        return Record(base, _initialiser_fields(base, explicit) + explicit)

    def _read_base(self, state: _State, path: PipelinePath, *, has_descendants: bool) -> Prov | None:
        key = path.key
        tomb_seq = -1
        for i in range(len(key), 0, -1):
            prefix = key[:i]
            if prefix in state.tombstones:
                tomb_seq = state.tombstones[prefix]
                break
            entry = state.values.get(prefix)
            if entry is not None:
                return derive(entry.prov, path.segments[i:])
        if has_descendants:
            return None  # a record assembled field by field in this flow
        if tomb_seq < 0 and path.root in self.inputs:
            return SourceRef(path, declared=True)
        later = [e for e in state.invokes if e.seq > tomb_seq]
        for event in reversed(later):
            if event.outputs is not None and path.root in event.outputs:
                return CallOutput(event.call, path, inferred=False)
        if path.root in self.targets:
            return Unset()  # this service's own output, not written yet
        if tomb_seq < 0 and path.root in self.assembled:
            # A record this flow builds field by field: on a path that did not write it, it has no value.
            # Guessing an unknown call here credits, say, a logging service with every field.
            return Unset()
        # A variable first read after one unknown call keeps that origin when it is read again later.
        known = self._first_origin.get(path.root)
        if known is not None and any(e is known for e in later):
            return CallOutput(known.call, path, inferred=True)
        for event in reversed(later):
            if event.outputs is None:
                self._first_origin[path.root] = event
                return CallOutput(event.call, path, inferred=True)
        if tomb_seq >= 0:
            return Unresolved("read after the variable was dropped", path)
        if path.root in self.locals:
            return Unset()
        return SourceRef(path, declared=False)

    def _template(self, state: _State, text: str) -> tuple[tuple[str, Prov], ...]:
        return tuple((ref, self.read(state, parse_path(ref))) for ref in template_references(text))

    # --- writes -----------------------------------------------------------------------------

    def write(self, state: _State, path: PipelinePath, prov: Prov, op: OpRef) -> None:
        record, ops = _as_record(prov)
        if record is None:
            state.write(path, prov, next(self._seq))
            self._emit(path, prov, op)
            return
        # Store the record and each of its fields so later reads/copies keep field-level lineage.
        seq = next(self._seq)
        base = _rewrap(record.base, ops) if record.base is not None else None
        state.write(path, Record(base, ()), seq)
        for suffix, value in record.fields:
            child = path.child(suffix)
            state.values[child.key] = _Entry(_rewrap(value, ops), seq, child)
        if base is not None and _meaningful(base):
            self._emit(path, base, op)
        for suffix, value in record.fields:
            if isinstance(value, Record) and not value.fields and not _meaningful(value.base):
                continue  # intermediate record container
            self._emit(path.child(suffix), _rewrap(value, ops), op)

    def _emit(self, path: PipelinePath, prov: Prov | None, op: OpRef) -> None:
        if prov is None or path.root not in self.targets:
            return
        origin = prov
        while isinstance(origin, Copied):
            origin = origin.inner
        seen = self._emitted.setdefault((path.key, tuple(self._conditions)), set())
        if id(origin) in seen:
            return
        seen.add(id(origin))
        self.result.assignments.append(
            TargetAssignment(path, prov, tuple(self._conditions), tuple(self._context), op)
        )

    def _passthrough_value(self, rule: PassthroughServiceRule, inputs: dict[str, Prov]) -> Prov:
        """Output of a list-builder service: fields of the existing list plus the appended item(s)."""
        fields: list[tuple[tuple[PathSegment, ...], Prov]] = []
        bases: list[Prov] = []
        for param in rule.input_params:
            value = inputs.get(param)
            if value is None:
                continue
            record, ops = _as_record(value)
            if record is None:
                bases.append(value)
                continue
            if record.base is not None and _meaningful(record.base):
                bases.append(_rewrap(record.base, ops))
            fields.extend((suffix, _rewrap(v, ops)) for suffix, v in record.fields)
        base: Prov | None
        if not bases:
            base = None
        elif len(bases) == 1:
            base = bases[0]
        else:
            base = Choice(tuple((f"appended via {rule.service}", b) for b in bases))
        return Record(base, tuple(fields)) if fields else (base or Unresolved("empty list", None))

    # --- steps ------------------------------------------------------------------------------

    def _steps(self, steps: list[FlowStep], state: _State) -> None:
        for step in steps:
            if step.disabled:
                self.result.skipped_disabled += 1
                continue
            self._step(step, state)

    def _step(self, step: FlowStep, state: _State) -> None:
        if isinstance(step, MapStep):
            self._map(step.map, state)
        elif isinstance(step, InvokeStep):
            self._invoke(step, state)
        elif isinstance(step, BranchStep):
            self._branch(step, state)
        elif isinstance(step, LoopStep):
            label = parse_path(step.in_array).short_display if step.in_array else "?"
            self._context.append(f"for each {label}")
            self._steps(step.children, state)
            self._context.pop()
        elif isinstance(step, SequenceStep):
            self._sequence(step, state)
        elif isinstance(step, ExitStep):
            pass  # control flow only; does not move data

    def _map(self, block: MapBlock, state: _State) -> list[tuple[PipelinePath, OpRef]]:
        """Apply a MAP block. Returns the (path, op) pairs written, in order."""
        snapshot = state.copy()
        written: list[tuple[PipelinePath, OpRef]] = []
        for op in block.operations:
            if op.disabled:
                self.result.skipped_disabled += 1
                continue
            ref = OpRef(op.location, _snippet(op))
            if isinstance(op, MapCopy):
                target = parse_path(op.to_path)
                self.write(state, target, Copied(self.read(snapshot, parse_path(op.from_path)), ref), ref)
                written.append((target, ref))
            elif isinstance(op, MapSet):
                target = parse_path(op.field)
                value = self._set_value(op, snapshot, ref)
                if len(target.segments) == 1 and isinstance(value, Constant):
                    reason = self._reasons[-1] if self._reasons else None
                    self._flags.setdefault(target.key, []).append(reason)
                self.write(state, target, value, ref)
                written.append((target, ref))
            elif isinstance(op, MapDelete):
                state.delete(parse_path(op.field).key, next(self._seq))
            elif isinstance(op, MapInvoke):
                written.extend(self._transformer(op, snapshot, state, ref))
        return written

    def _set_value(self, op: MapSet, snapshot: _State, ref: OpRef) -> Prov:
        if op.value is not None:
            if op.variables and template_references(op.value):
                return Template(op.value, self._template(snapshot, op.value), ref)
            return Constant(op.value, ref)
        refs: tuple[tuple[str, Prov], ...] = ()
        if op.variables:
            refs = self._template(snapshot, json.dumps(op.structured_value, default=str))
        return Structured(op.structured_value, refs, ref)

    def _transformer(
        self, op: MapInvoke, snapshot: _State, state: _State, ref: OpRef
    ) -> list[tuple[PipelinePath, OpRef]]:
        inputs: dict[str, Prov] = {}
        local = _State()
        for in_op in op.input_ops:
            if in_op.disabled:
                self.result.skipped_disabled += 1
                continue
            in_ref = OpRef(in_op.location, _snippet(in_op))
            if isinstance(in_op, MapCopy):
                param = parse_path(in_op.to_path)
                inputs[param.display] = Copied(self.read(snapshot, parse_path(in_op.from_path)), in_ref)
            elif isinstance(in_op, MapSet):
                inputs[parse_path(in_op.field).display] = self._set_value(in_op, snapshot, in_ref)
        call = Call(op.service, tuple(inputs.items()), ref, transformer=True)
        rule = self.passthrough.get(op.service)
        passthrough = (
            self._passthrough_value(rule, {parse_path(k).root: v for k, v in inputs.items()})
            if rule
            else None
        )
        written: list[tuple[PipelinePath, OpRef]] = []
        for out_op in op.output_ops:
            if out_op.disabled:
                self.result.skipped_disabled += 1
                continue
            out_ref = OpRef(out_op.location, _snippet(out_op))
            if isinstance(out_op, MapCopy):
                target = parse_path(out_op.to_path)
                source = parse_path(out_op.from_path)
                value: Prov
                if rule is not None and passthrough is not None and source.root == rule.output_param:
                    value = derive(passthrough, source.segments[1:])
                else:
                    value = CallOutput(call, source, inferred=False)
                self.write(state, target, Copied(value, out_ref), out_ref)
                written.append((target, out_ref))
            elif isinstance(out_op, MapSet):
                target = parse_path(out_op.field)
                self.write(state, target, self._set_value(out_op, local, out_ref), out_ref)
                written.append((target, out_ref))
            elif isinstance(out_op, MapDelete):
                state.delete(parse_path(out_op.field).key, next(self._seq))
        return written

    def _invoke(self, step: InvokeStep, state: _State) -> None:
        ref = OpRef(step.location, f'INVOKE SERVICE="{step.service}"')
        written = self._map(step.input_map, state) if step.input_map else []
        inputs: dict[str, Prov] = {}
        for path, _ in written:
            inputs[path.display] = self.read(state, path)
        call = Call(step.service, tuple(inputs.items()), ref, transformer=False)
        rule = self.passthrough.get(step.service)
        if rule is not None:
            by_root = {path.root: self.read(state, parse_path(path.root)) for path, _ in written}
            state.invokes.append(_InvokeEvent(next(self._seq), call, frozenset({rule.output_param})))
            self.write(state, parse_path(rule.output_param), self._passthrough_value(rule, by_root), ref)
            if step.output_map:
                self._map(step.output_map, state)
            return
        outputs = self.known_outputs.get(step.service)
        state.invokes.append(_InvokeEvent(next(self._seq), call, outputs))
        if outputs:
            for name in sorted(outputs & self.targets):
                # The invoked service writes a target document directly (e.g. a nested map service).
                path = parse_path(name)
                self.write(state, path, CallOutput(call, path, inferred=False), ref)
        if step.output_map:
            self._map(step.output_map, state)

    def _branch(self, step: BranchStep, state: _State) -> None:
        children = [c for c in step.children if not c.disabled]
        self.result.skipped_disabled += len(step.children) - len(children)
        switch = parse_path(step.switch) if step.switch else None
        labels = [c.label for c in children if c.label is not None and c.label not in ("$default", "$null")]
        has_null = any(c.label == "$null" for c in children)
        switch_desc = self._describe_switch(state, switch, flag=has_null) if switch else None
        # A "$default" after "x is blank" tests means just "x has a value".
        filled = _filled_variable(labels) if step.label_expressions else None

        outcomes: list[tuple[str, _State]] = []
        for child in children:
            condition = self._branch_condition(step, child.label, switch_desc, labels, has_null)
            if filled and child.label == "$default":
                condition = f"%{filled}% is not blank"
                reason: str | None = f"{parse_path(filled).short_display} has a value"
            elif child.label in (None, "$default", "$null"):
                reason = None
            elif step.label_expressions or switch is None:
                reason = _shorten_refs(child.label).replace("%", "")
            else:
                reason = f"{switch.short_display} = {child.label!r}"
            if step.label_expressions:
                condition = self._explain_references(state, condition)
            branch_state = state.copy()
            self._conditions.append(condition)
            self._reasons.append(reason)
            self._step(child, branch_state)
            self._reasons.pop()
            self._conditions.pop()
            outcomes.append((condition, branch_state))
        if not any(c.label == "$default" for c in children):
            outcomes.append(("no branch label matched", state.copy()))
        self._merge(state, outcomes)

    def _describe_switch(self, state: _State, switch: PipelinePath, *, flag: bool = False) -> str:
        from app.parsers.logic_text import describe, describe_tested  # imports this module

        reasons = self._flags.get(switch.key, []) if flag else []
        if reasons and None not in reasons:
            when = " or ".join(dict.fromkeys(r for r in reasons if r))
            if len(when) <= _MAX_ORIGIN_TEXT:
                return f"{switch.short_display} (set when {when})"
        value = self.read(state, switch)
        origin = _single_source(value)
        if origin is not None and origin.short_display != switch.short_display:
            return f"{switch.short_display} (from {origin.short_display})"
        while isinstance(value, Copied):
            value = value.inner
        if isinstance(value, CallOutput):
            text = describe_tested(value, default_mapping_rules())
            if len(text) > _MAX_ORIGIN_TEXT:
                text = describe(value, default_mapping_rules(), depth=1)
            if len(text) <= _MAX_ORIGIN_TEXT:
                return f"{switch.short_display} (= {text})"
        return switch.short_display

    def _explain_references(self, state: _State, expression: str) -> str:
        """Name the source field behind each temporary variable: ``%x%`` -> ``%x% (from A/B)``."""
        from app.parsers.logic_text import describe, describe_tested  # imports this module

        for ref in template_references(expression):
            path = parse_path(ref)
            value = self.read(state, path)
            origin = _single_source(value) or _only_source(value)
            choice = _alternatives(value)
            if choice and len(choice) <= _MAX_ORIGIN_TEXT:
                expression = expression.replace(f"%{ref}%", f"%{ref}% (= {choice})", 1)
            elif origin is not None:
                if origin.key != path.key and origin.short_display != ref:
                    expression = expression.replace(f"%{ref}%", f"%{ref}% (from {origin.short_display})", 1)
            elif not isinstance(value, Unset | Unresolved):
                text = describe_tested(value, MappingRules())
                if len(text) > _MAX_ORIGIN_TEXT:
                    text = describe(value, MappingRules(), depth=1)
                if len(text) <= _MAX_ORIGIN_TEXT:
                    # "x (= 'US' followed by x)" reads in circles: say what x holds instead.
                    circular = re.search(rf"(?<![\w/'\"]){re.escape(ref)}(?![\w/'\"])", text)
                    shown = text if circular else f"%{ref}% (= {text})"
                    expression = expression.replace(f"%{ref}%", shown, 1)
        return expression

    @staticmethod
    def _branch_condition(
        step: BranchStep, label: str | None, switch: str | None, labels: Sequence[str], has_null: bool = False
    ) -> str:
        if step.label_expressions or switch is None:
            exprs = ", ".join(_shorten_refs(x) for x in labels if x)
            if label == "$default":
                return f"none of the preceding conditions hold ({exprs})" if exprs else "default"
            return _shorten_refs(label) if label else "<unlabelled branch>"
        others = ", ".join(repr(x) for x in labels)
        if label == "$null":
            return f"{switch} is null"
        if label == "$default":
            if others:
                return f"{switch} not in ({others})"
            return f"{switch} is not null" if has_null else f"{switch} (any value)"
        if label is None:
            return f"{switch} matches the branch that has no label"
        return f"{switch} = {label!r}"

    def _sequence(self, step: SequenceStep, state: _State) -> None:
        children = [c for c in step.children if not c.disabled]
        self.result.skipped_disabled += len(step.children) - len(children)
        if step.exit_on != "SUCCESS" or len(children) < 2:
            for child in children:
                self._step(child, state)
            return
        # try/catch idiom: the first child runs; later children run only if it failed.
        self._step(children[0], state)
        handler_state = state.copy()
        condition = "only if the preceding block failed (error handler)"
        self._conditions.append(condition)
        for child in children[1:]:
            self._step(child, handler_state)
        self._conditions.pop()
        self._merge(state, [(condition, handler_state), ("preceding block succeeded", state.copy())])

    def _merge(self, state: _State, outcomes: list[tuple[str, _State]]) -> None:
        changed: dict[Key, PipelinePath | None] = {}
        for _, outcome in outcomes:
            for key, entry in outcome.values.items():
                if state.values.get(key) is not entry:
                    changed[key] = entry.path
            for key, seq in outcome.tombstones.items():
                if state.tombstones.get(key) != seq:
                    changed.setdefault(key, None)
            for event in outcome.invokes:
                if event not in state.invokes:
                    state.invokes.append(event)
        state.invokes.sort(key=lambda e: e.seq)
        for key in sorted(changed):
            path = changed[key]
            options: list[tuple[str, Prov | None]] = []
            for condition, outcome in outcomes:
                found = outcome.values.get(key)
                if found is not None:
                    options.append((condition, found.prov))
                elif key in outcome.tombstones or path is None:
                    options.append((condition, None))  # dropped on this path
                else:
                    # Not touched on this path: the value is whatever it was before.
                    options.append((condition, self.read(outcome, path)))
            if all(p is None for _, p in options):
                state.delete(key, next(self._seq))
            elif len({id(p) for _, p in options}) == 1 and options[0][1] is not None:
                state.write(path or parse_path("/".join(key)), options[0][1], next(self._seq))
            else:
                state.write(path or parse_path("/".join(key)), Choice(tuple(options)), next(self._seq))


def _initialiser_fields(
    base: Prov | None, explicit: tuple[tuple[tuple[PathSegment, ...], Prov], ...]
) -> tuple[tuple[tuple[PathSegment, ...], Prov], ...]:
    """String leaves of an initialising structure (MAPSET of a record), unless set explicitly later."""
    origin = base
    while isinstance(origin, Copied):
        origin = origin.inner
    if not isinstance(origin, Structured) or not isinstance(origin.value, dict):
        return ()
    shadowed = {_names(suffix) for suffix, _ in explicit}
    leaves: list[tuple[tuple[PathSegment, ...], Prov]] = []

    def walk(node: dict[str, Any], prefix: tuple[PathSegment, ...]) -> None:
        for name, value in node.items():
            suffix = (*prefix, PathSegment(name=name))
            if isinstance(value, dict):
                walk(value, suffix)
            elif isinstance(value, str) and _names(suffix) not in shadowed:
                leaves.append((suffix, Constant(value, origin.op)))

    walk(origin.value, ())
    return tuple(leaves)


def _written_roots(service: FlowService, *, fields_only: bool = False) -> set[str]:
    from app.parsers.flow_parser import iter_map_operations

    roots: set[str] = set()
    for op in iter_map_operations(service.steps):
        for attr in ("to_path", "field"):
            raw = getattr(op, attr, None)
            if isinstance(raw, str) and not isinstance(op, MapDelete):
                path = parse_path(raw)
                if not fields_only or len(path.segments) > 1:
                    roots.add(path.root)
    return roots


def _shorten_refs(expression: str) -> str:
    """Rewrite %pkg.folder:Doc/a/b% references in label expressions to %a/b% for readability."""
    for ref in template_references(expression):
        short = parse_path(ref).short_display
        if short != ref:
            expression = expression.replace(f"%{ref}%", f"%{short}%")
    return expression


def _as_record(prov: Prov | None) -> tuple[Record | None, list[OpRef]]:
    """Unwrap copies; return the Record underneath (if any) and the copy ops passed through."""
    ops: list[OpRef] = []
    while isinstance(prov, Copied):
        ops.append(prov.op)
        prov = prov.inner
    return (prov if isinstance(prov, Record) else None), ops


def _rewrap(prov: Prov, ops: list[OpRef]) -> Prov:
    for op in reversed(ops):
        prov = Copied(prov, op)
    return prov


def _meaningful(prov: Prov | None) -> bool:
    """A record origin worth documenting (not an empty initialiser or placeholder)."""
    base = prov
    while isinstance(base, Copied):
        base = base.inner
    return base is not None and not isinstance(base, Structured | Constant | Record | Unresolved | Unset)


def _single_source(prov: Prov) -> PipelinePath | None:
    """The source path if ``prov`` is a plain chain of copies of one source field."""
    while isinstance(prov, Copied):
        prov = prov.inner
    return prov.path if isinstance(prov, SourceRef) else None


_BLANK_TEST = re.compile(r"%([^%]+)%\s*==\s*(?:/\^\\s\*\$/|\$null)")


def _filled_variable(labels: Sequence[str]) -> str | None:
    """``x`` when every label only tests whether the one variable ``x`` is blank or null."""
    names = set()
    for label in labels:
        for part in label.split("||"):
            found = _BLANK_TEST.fullmatch(part.strip())
            if not found:
                return None
            names.add(found.group(1))
    return names.pop() if len(names) == 1 else None


def _only_source(prov: Prov) -> PipelinePath | None:
    """The source field of a variable that holds that field on some paths and nothing on the rest."""
    found: dict[Key, PipelinePath] = {}

    def walk(value: Prov | None) -> bool:
        while isinstance(value, Copied):
            value = value.inner
        if isinstance(value, Choice):
            return all(walk(option) for _, option in value.options)
        if isinstance(value, SourceRef):
            found[value.path.key] = value.path
            return True
        return value is None or isinstance(value, Unset) or (isinstance(value, Constant) and not value.value)

    return next(iter(found.values())) if walk(prov) and len(found) == 1 else None


def _alternatives(prov: Prov) -> str | None:
    """``'X' when f = "1", otherwise g`` for a variable a branch fills with a fixed code or a field."""
    from app.parsers.logic_text import describe  # imports this module

    while isinstance(prov, Copied):
        prov = prov.inner
    if not isinstance(prov, Choice) or not 2 <= len(prov.options) <= 3:
        return None
    options = [(condition, option) for condition, option in prov.options if option is not None]
    plain = [_as_plain(option) for _, option in options]
    if len(options) != len(prov.options) or not any(isinstance(p, Constant) for p in plain):
        return None
    if not all(isinstance(p, Constant | SourceRef) for p in plain):
        return None
    parts = []
    for condition, option in options:
        value = describe(option, MappingRules(), depth=1)
        if condition.startswith("none of the preceding conditions"):
            parts.append(f"otherwise {value}")
        else:
            short = re.sub(r"%(?:[^%]*/)?([^%/]+)%", r"\1", condition)
            parts.append(f"{value} when {short}")
    return ", ".join(parts)


def _as_plain(prov: Prov) -> Prov:
    while isinstance(prov, Copied):
        prov = prov.inner
    return prov


def trace_flow(
    service: FlowService,
    *,
    service_outputs: dict[str, frozenset[str]] | None = None,
    passthrough: dict[str, PassthroughServiceRule] | None = None,
    extra_targets: set[str] | None = None,
) -> TraceResult:
    return FlowTracer(
        service, service_outputs=service_outputs, passthrough=passthrough, extra_targets=extra_targets
    ).trace()
