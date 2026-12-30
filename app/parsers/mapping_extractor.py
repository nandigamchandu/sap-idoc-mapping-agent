"""Turn traced lineage into :class:`FieldMapping` records with evidence.

Classification (deterministic):

=====================  ===========================================================
mapping_type           when
=====================  ===========================================================
direct                 the value is a source field passed through copies
constant               a literal MAPSET value
translation            a configured translation service with a constant object name
lookup                 a configured lookup service (e.g. ``pub.string:lookupTable``)
transformation         any other service call, or a %var% template
conditional            a direct/constant value written under a branch condition
unmapped               a target document field that no step writes
=====================  ===========================================================

Each assignment produces its own FieldMapping, including repeated assignments
of the same target (they are noted, never merged away). Every mapping cites
the write operation and every operation in its provenance as evidence.
Confidence starts at 1.0 and drops for inferred service outputs, undeclared
pipeline inputs and unresolved origins, with a note explaining each reduction.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from app.models.document import DocumentDefinition, TranslationEntry, TranslationObject
from app.models.flow import FlowService
from app.models.mapping import (
    Evidence,
    FieldMapping,
    MappingDefinition,
    MappingType,
    TransformationDefinition,
)
from app.parsers.document_type_parser import iter_fields
from app.parsers.flow_lineage import (
    CallOutput,
    Choice,
    Constant,
    Copied,
    OpRef,
    Prov,
    Record,
    SourceRef,
    Structured,
    TargetAssignment,
    Template,
    TraceResult,
    Unresolved,
    Unset,
)
from app.parsers.flow_path import PipelinePath, template_references
from app.parsers.logic_text import describe
from app.parsers.mapping_rules import MappingRules

EXTRACTOR = "flow_lineage"
_MAX_RENDER = 600
_SECOND_VARIABLE = re.compile(r"(\w+)\([1-9]\d*\);")
_INDEX = re.compile(r"\[\d*\]")


@dataclass
class _Analysis:
    """Facts gathered from one provenance tree."""

    sources: list[PipelinePath] = field(default_factory=list)
    ops: list[OpRef] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    confidence: float = 1.0

    def add_source(self, path: PipelinePath) -> None:
        if path.key not in [p.key for p in self.sources]:
            self.sources.append(path)

    def add_note(self, note: str, confidence: float) -> None:
        if note not in self.notes:
            self.notes.append(note)
        self.confidence = min(self.confidence, confidence)


class MappingExtractor:
    def __init__(self, rules: MappingRules) -> None:
        self.rules = rules
        self.translation_usage: dict[str, list[tuple[str, str]]] = defaultdict(
            list
        )  # object -> [(svc, file)]
        self.inline_tables: list[TranslationObject] = []

    # --- public -------------------------------------------------------------------------------

    def extract(
        self, service: FlowService, trace: TraceResult, target_documents: dict[str, DocumentDefinition]
    ) -> MappingDefinition:
        mappings: list[FieldMapping] = []
        for assignment in trace.assignments:
            mappings.extend(self._mappings_for(service, assignment))
        mappings.extend(self._unmapped(service, mappings, target_documents))
        assign_mapping_ids(service.namespace, mappings)

        inputs = [
            f.reference or f.name for f in service.signature.inputs if f.data_type in ("record", "recref")
        ]
        outputs = [f.reference or f.name for f in service.signature.outputs]
        return MappingDefinition(
            name=service.namespace,
            flow_service=service.namespace,
            source_document="; ".join(inputs) or None,
            target_document="; ".join(outputs) or None,
            field_mappings=mappings,
            source_file=service.flow_file,
        )

    def translation_objects(self) -> list[TranslationObject]:
        objects = []
        for name, usages in sorted(self.translation_usage.items()):
            services = sorted({svc for svc, _ in usages})
            rule_pkgs = sorted(
                {r.defined_in_package for r in self.rules.translation_services if r.defined_in_package}
            )
            where = f" Values are maintained in package {', '.join(rule_pkgs)}." if rule_pkgs else ""
            objects.append(
                TranslationObject(
                    name=name,
                    description=(
                        f"Referenced by {', '.join(services)}.{where} Entries not available in this upload."
                    ),
                    entries=[],
                    source_file=usages[0][1],
                )
            )
        return objects + self.inline_tables

    # --- per assignment -----------------------------------------------------------------------

    def _mappings_for(self, service: FlowService, assignment: TargetAssignment) -> list[FieldMapping]:
        prov = assignment.prov
        write_ops = [assignment.op]
        while isinstance(prov, Copied):
            write_ops.append(prov.op)
            prov = prov.inner
        options: list[tuple[tuple[str, ...], Prov | None]]
        if isinstance(prov, Choice):
            options = [((*assignment.conditions, cond), p) for cond, p in prov.options]
        else:
            options = [(assignment.conditions, prov)]

        result = []
        for conditions, option in options:
            if option is None or isinstance(_unwrap(option), Unset):
                continue  # this path leaves the target unset: nothing is mapped on it
            result.append(self._build(service, assignment, conditions, option, write_ops))
        return result

    def _build(
        self,
        service: FlowService,
        assignment: TargetAssignment,
        conditions: tuple[str, ...],
        prov: Prov,
        write_ops: list[OpRef],
    ) -> FieldMapping:
        analysis = _Analysis(ops=list(write_ops))
        self._analyse(prov, analysis)
        for op in analysis.ops:
            for name in _SECOND_VARIABLE.findall(op.snippet):
                analysis.add_note(
                    f"The flow writes a second variable also named '{name}'; it is read as the same variable",
                    0.8,
                )
        base = _unwrap(prov)
        mapping_type, extra = self._classify(service, base, analysis)

        if conditions and mapping_type in (MappingType.DIRECT, MappingType.CONSTANT):
            mapping_type = MappingType.CONDITIONAL
        target = assignment.target
        sources = analysis.sources
        source_docs = sorted({p.root for p in sources if p.root_is_document})
        return FieldMapping(
            source_field="; ".join(p.short_display for p in sources) or None,
            target_field=target.display_below_root or target.display,
            source_document="; ".join(source_docs) or None,
            target_document=target.root,
            mapping_type=mapping_type,
            expression=extra.get("expression"),
            constant_value=extra.get("constant_value"),
            condition=_all_of(conditions),
            logic=describe(prov, self.rules),
            transformation=extra.get("transformation"),
            translation_object=extra.get("translation_object"),
            confidence=round(analysis.confidence, 2),
            evidence=_evidence(analysis.ops),
            source_file=service.flow_file,
            context=list(assignment.context),
            notes=analysis.notes,
        )

    def _classify(
        self, service: FlowService, base: Prov | None, analysis: _Analysis
    ) -> tuple[MappingType, dict[str, Any]]:
        if isinstance(base, Record) and base.base is not None:
            return self._classify(service, _unwrap(base.base), analysis)
        if isinstance(base, Template) and len(base.refs) == 1 and base.text.strip() == f"%{base.refs[0][0]}%":
            # '%var%' alone is a plain copy of var
            return self._classify(service, _unwrap(base.refs[0][1]), analysis)
        if isinstance(base, SourceRef):
            return MappingType.DIRECT, {}
        if isinstance(base, Constant):
            return MappingType.CONSTANT, {"constant_value": base.value}
        if isinstance(base, Structured) and not base.refs:
            return MappingType.CONSTANT, {"constant_value": json.dumps(base.value, default=str)}
        if isinstance(base, CallOutput):
            call = base.call
            translation = self.rules.translation_rule(call.service)
            if translation is not None:
                object_name = _constant(call.input(translation.object_param))
                if object_name is not None:
                    self.translation_usage[object_name].append((service.namespace, service.flow_file))
                    return MappingType.TRANSLATION, {
                        "translation_object": object_name,
                        "expression": render(base),
                    }
                analysis.add_note("Translation object name is not a constant; needs review", 0.6)
            lookup = self.rules.lookup_rule(call.service)
            if lookup is not None:
                table = _unwrap(call.input(lookup.table_param))
                if isinstance(table, Structured):
                    self._register_inline_table(service, table)
                return MappingType.LOOKUP, {"expression": render(base)}
            return MappingType.TRANSFORMATION, {
                "expression": render(base),
                "transformation": TransformationDefinition(
                    service=call.service,
                    inputs={name: _short(render(p)) for name, p in call.inputs},
                    expression=_short(render(base)),
                ),
            }
        if isinstance(base, Template | Structured):
            return MappingType.TRANSFORMATION, {
                "expression": render(base),
                "transformation": TransformationDefinition(expression=_short(render(base))),
            }
        # Unresolved (or an unexpected nested choice)
        return MappingType.TRANSFORMATION, {
            "expression": render(base),
            "transformation": TransformationDefinition(expression=_short(render(base))),
        }

    def _analyse(self, prov: Prov | None, analysis: _Analysis) -> None:
        if prov is None:
            return
        if isinstance(prov, Copied):
            analysis.ops.append(prov.op)
            self._analyse(prov.inner, analysis)
        elif isinstance(prov, SourceRef):
            analysis.add_source(prov.path)
            if not prov.declared:
                analysis.add_note(
                    f"'{prov.path.short_display}' is not declared in the service signature; "
                    "its origin is the caller's pipeline",
                    0.7,
                )
        elif isinstance(prov, Constant):
            analysis.ops.append(prov.op)
        elif isinstance(prov, Template | Structured):
            analysis.ops.append(prov.op)
            for _, ref in prov.refs:
                self._analyse(ref, analysis)
        elif isinstance(prov, CallOutput):
            analysis.ops.append(prov.call.op)
            if prov.inferred:
                analysis.add_note(
                    f"Output '{prov.output.display}' attributed to {prov.call.service} without a known "
                    "signature (inferred)",
                    0.7,
                )
            for _, value in prov.call.inputs:
                self._analyse(value, analysis)
        elif isinstance(prov, Choice):
            for _, option in prov.options:
                self._analyse(option, analysis)
        elif isinstance(prov, Record):
            self._analyse(prov.base, analysis)
            for _, value in prov.fields:
                self._analyse(value, analysis)
        elif isinstance(prov, Unresolved):
            analysis.add_note(f"Origin unresolved: {prov.reason}", 0.4)

    def _register_inline_table(self, service: FlowService, table: Structured) -> None:
        rows = table.value if isinstance(table.value, list) else []
        entries: list[TranslationEntry] = []
        notes: list[str] = []
        for row in rows:
            if isinstance(row, list) and len(row) >= 2 and all(isinstance(c, str) for c in row[:2]):
                if template_references(row[0]) or template_references(row[1]):
                    notes.append(f"{row[0]} -> {row[1]}")
                else:
                    entries.append(TranslationEntry(in_value=row[0], out_value=row[1]))
        line = table.op.location.line
        name = f"{service.namespace} lookupTable (line {line})"
        if any(t.name == name for t in self.inline_tables):
            return
        description = "Inline pub.string:lookupTable defined in the flow."
        if notes:
            description += " Variable rows: " + "; ".join(notes)
        self.inline_tables.append(
            TranslationObject(
                name=name, description=description, entries=entries, source_file=service.flow_file
            )
        )

    # --- post-processing ----------------------------------------------------------------------

    def _unmapped(
        self,
        service: FlowService,
        mappings: list[FieldMapping],
        target_documents: dict[str, DocumentDefinition],
    ) -> list[FieldMapping]:
        """Leaf fields of resolvable target document types that no step writes (directly or via a parent)."""
        written = {(m.target_document, _norm(m.target_field)) for m in mappings}
        result: list[FieldMapping] = []
        for output in service.signature.outputs:
            doc = target_documents.get(output.reference or "")
            if doc is None:
                continue
            for f in iter_fields(doc.fields):
                if f.children or f.name in self.rules.flat_file_system_fields:
                    continue
                path = _norm(f.path)
                if any((output.name, p) in written for p in (path, *_ancestors(path))):
                    continue
                result.append(
                    FieldMapping(
                        target_field=f.path,
                        target_document=output.name,
                        mapping_type=MappingType.UNMAPPED,
                        confidence=1.0,
                        source_file=doc.source_file,
                        notes=["No flow step in this service writes this field"],
                    )
                )
        return result


# --- rendering & helpers --------------------------------------------------------------------------


def _all_of(conditions: tuple[str, ...]) -> str | None:
    """Join nested conditions with AND, bracketing any that holds an OR of its own."""
    if len(conditions) > 1:
        conditions = tuple(f"({c})" if _has_open_or(c) else c for c in conditions)
    return " AND ".join(conditions) or None


def _has_open_or(condition: str) -> bool:
    """An "or" / "||" outside every bracket and quote."""
    bare = re.sub(r"'[^']*'|\"[^\"]*\"|/\^[^/]*\$/", "", condition)
    while "(" in bare:
        bare, count = re.subn(r"\([^()]*\)", "", bare)
        if not count:
            break
    return bool(re.search(r"\|\||\bor\b", bare))


def assign_mapping_ids(service: str, mappings: list[FieldMapping]) -> None:
    """Stable IDs: a hash of what identifies the row, so re-running extraction keeps the same IDs."""
    seen: Counter[str] = Counter()
    for m in mappings:
        first = m.evidence[0].location if m.evidence else ""
        basis = "|".join(
            [
                service,
                m.target_document or "",
                m.target_field,
                m.mapping_type.value,
                m.condition or "",
                m.source_field or "",
                m.constant_value or "",
                first or "",
            ]
        )
        digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]
        seen[digest] += 1
        m.mapping_id = digest if seen[digest] == 1 else f"{digest}-{seen[digest]}"


def _unwrap(prov: Prov | None) -> Prov | None:
    while isinstance(prov, Copied):
        prov = prov.inner
    return prov


def _constant(prov: Prov | None) -> str | None:
    base = _unwrap(prov)
    return base.value if isinstance(base, Constant) else None


def _short(text: str) -> str:
    return text if len(text) <= _MAX_RENDER else text[: _MAX_RENDER - 1] + "…"


def render(prov: Prov | None, depth: int = 0) -> str:
    """Deterministic, human-readable rendering of a provenance tree."""
    prov = _unwrap(prov)
    if prov is None:
        return "<unset>"
    if depth > 8:
        return "…"
    if isinstance(prov, SourceRef):
        return prov.path.short_display
    if isinstance(prov, Constant):
        return repr(prov.value)
    if isinstance(prov, Template):
        if not prov.refs:
            return repr(prov.text)
        subs = ", ".join(f"%{name}%={render(p, depth + 1)}" for name, p in prov.refs)
        return f"{prov.text!r} with {subs}"
    if isinstance(prov, Structured):
        text = json.dumps(prov.value, default=str)
        return _short(text)
    if isinstance(prov, CallOutput):
        args = ", ".join(f"{name}={render(p, depth + 1)}" for name, p in prov.call.inputs)
        return f"{prov.call.service}({args}).{prov.output.display}"
    if isinstance(prov, Choice):
        return "one of: " + "; ".join(f"[{cond}] {render(p, depth + 1)}" for cond, p in prov.options)
    if isinstance(prov, Record):
        return (
            render(prov.base, depth + 1) if prov.base is not None else "<document assembled field by field>"
        )
    if isinstance(prov, Unset):
        return "<unset>"
    if isinstance(prov, Unresolved):
        return f"<unresolved: {prov.reason}>"
    return "<unknown>"


def _evidence(ops: list[OpRef]) -> list[Evidence]:
    seen: set[str] = set()
    evidence = []
    for op in sorted(ops, key=lambda o: o.location.line or 0):
        if op.location.xpath in seen:
            continue
        seen.add(op.location.xpath)
        line = f"line {op.location.line}: " if op.location.line else ""
        evidence.append(
            Evidence(
                source_file=op.location.source_file,
                location=f"{line}{op.location.xpath}",
                snippet=op.snippet,
                extractor=EXTRACTOR,
            )
        )
    return evidence


def _norm(field_path: str) -> str:
    """Compare target paths without list markers/indices."""
    return _INDEX.sub("", field_path)


def _ancestors(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]
