"""Target rows of one integration, with end-to-end candidates (source field -> target field).

A candidate is what the flows say: the target map's rule with every intermediate (canonical)
field replaced by the source-side rule that fills it. Where that join is impossible, the
candidate keeps the intermediate field and says why.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace

from app.agent.accumulate import find_accumulations
from app.agent.delivery import handed_over_records
from app.agent.integrations import BUILT_IN, Integration, document_names, document_targets
from app.agent.project import Project, trace_into
from app.models.document import Cardinality, FieldDefinition
from app.models.flow import FlowStep, InvokeStep, MapCopy
from app.models.mapping import Evidence, FieldMapping, MappingType
from app.parsers.document_type_parser import iter_fields
from app.parsers.flat_file_schema import FlatField, FlatFileSchema, FlatRecord
from app.parsers.flow_parser import iter_map_operations
from app.parsers.flow_path import parse_path
from app.parsers.logic_text import plain_path
from app.parsers.sap_idoc_parser import is_segment_name

# Flat-file bookkeeping fields: filled by the flat file schema, never part of a mapping.
_SYSTEM_FIELDS = {
    "@record-id",
    "@segment-id",
    "@area",
    "@position",
    "@record-count",
    "unDefData",
    "segmentCount",
}
_PASSED_ON = (MappingType.DIRECT, MappingType.CONDITIONAL)
_SERVICE_NAME = re.compile(r"\b[A-Za-z_][\w.]*:[A-Za-z_]\w*")
_OTHERWISE = "none of the preceding conditions hold"
_MAX_HOPS = 4
_MAX_INLINE = 60  # a longer value of a variable goes to the notes
_MAX_ALTERNATIVES = 6
_MAX_LABEL = 40
_ASSEMBLED = "record built field by field"
_NOTHING = "no value"
_EXISTS = re.compile(r"^([\w@*./:-]+)(?: \(from [\w@*./:-]+\))? is not null$")


def _without_parent_checks(condition: str, paths: list[str]) -> str:
    """Drop "segment is not null" for a segment that holds the field itself: it is not a rule."""
    kept = []
    for part in condition.split(" AND "):
        found = _EXISTS.match(part)
        if not found or not any(f"/{found.group(1)}/" in f"/{p}" for p in paths):
            kept.append(part)
    return " AND ".join(kept)


def _copy_kind(m: FieldMapping, text: str, sources: list[str], condition: str) -> MappingType:
    """A value that arrives unchanged is a copy, however many temporary records it passed."""
    if m.mapping_type is not MappingType.TRANSFORMATION or len(sources) != 1:
        return m.mapping_type
    if text not in (sources[0], _brief(sources[0])):
        return m.mapping_type
    return MappingType.CONDITIONAL if condition else MappingType.DIRECT


@dataclass
class FieldInfo:
    record: str = ""
    name: str = ""
    path: str = ""
    description: str = ""
    repeating: str = ""
    type: str = ""
    length: str = ""
    mandatory: str = ""


@dataclass
class Candidate:
    logic: str
    condition: str
    sources: list[FieldInfo]
    kind: MappingType
    constant: str | None
    evidence: list[str]
    notes: list[str]
    settled: bool
    via: list[str] = field(default_factory=list)
    from_schema: bool = False  # written by the flat file conversion, not by a flow step
    used: list[FieldInfo] = field(default_factory=list)  # source fields only the rule or condition reads


@dataclass
class Row:
    id: str
    key: str
    target_document: str
    target: FieldInfo
    occurrence: str
    candidates: list[Candidate]
    flags: list[str] = field(default_factory=list)
    missing_services: list[str] = field(default_factory=list)
    part: str = "main"  # or "envelope": header and trailer records

    @property
    def settled(self) -> bool:
        """Nothing to decide: one unconditional, fully traced rule, or no step touching the field."""
        if self.flags:
            return False
        return not self.candidates or (len(self.candidates) == 1 and self.candidates[0].settled)

    @property
    def basis(self) -> str:
        """Changes when the traced rule changes."""
        rule = repr([(c.logic, c.condition, c.constant) for c in self.candidates])
        return hashlib.sha256(rule.encode()).hexdigest()[:16]


class EvidenceBook:
    """Short ids for flow elements (``service:line``), so the model can cite them."""

    def __init__(self) -> None:
        self.items: dict[str, Evidence] = {}
        self._ids: dict[tuple[str, str], str] = {}

    def add(self, item: Evidence) -> str:
        key = (item.source_file, item.location or "")
        if key in self._ids:
            return self._ids[key]
        parts = item.source_file.split("/")
        service = parts[-2] if len(parts) > 1 else item.source_file
        line = re.match(r"line (\d+)", item.location or "")
        base = f"{service}:{line.group(1) if line else 'schema'}"
        name, n = base, 2
        while name in self.items:
            name, n = f"{base}.{n}", n + 1
        self.items[name] = item
        self._ids[key] = name
        return name


class SchemaIndex:
    """Field attributes from the uploaded XSDs, matched by the longest common path ending."""

    def __init__(self, project: Project) -> None:
        self.by_tail: dict[tuple[str, str], list[tuple[tuple[str, ...], FieldDefinition, bool]]] = (
            defaultdict(list)
        )
        for doc in project.schemas:
            lists: dict[tuple[str, ...], bool] = {}
            for f in iter_fields(doc.fields):
                path = _segments(f.path)
                lists[path] = f.is_list
                if len(path) >= 2:
                    self.by_tail[(path[-2], path[-1])].append((path, f, lists.get(path[:-1], False)))

    def find(self, path: tuple[str, ...]) -> tuple[FieldDefinition, bool] | None:
        best: tuple[FieldDefinition, bool] | None = None
        score = 1
        tail = self.by_tail.get((path[-2], path[-1]), []) if len(path) > 1 else []
        for candidate, definition, parent_is_list in tail:
            common = 0
            for a, b in zip(reversed(candidate), reversed(path), strict=False):
                if a != b:
                    break
                common += 1
            if common > score or (common == score and best and parent_is_list and not best[1]):
                best, score = (definition, parent_is_list), max(score, common)
        return best


def _segments(path: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in re.sub(r"\[[^\]]*\]", "", path).split("/") if p)


def field_info(path: str, schemas: SchemaIndex, declared: FieldDefinition | None = None) -> FieldInfo:
    parts = _segments(path)
    shown = parts[:-1] if parts and parts[-1] in ("*body", "body") and len(parts) > 1 else parts
    record = shown[-2] if len(shown) > 1 else ""
    if shown and not is_segment_name(record) and len(shown) > 2:
        record = "/".join(shown[:-1])
    info = FieldInfo(record=record, name=shown[-1] if shown else path, path="/".join(parts))
    match = schemas.find(parts)
    if match:
        definition, parent_is_list = match
        info.repeating = "Y" if parent_is_list or definition.is_list else "N"
        info.mandatory = {Cardinality.MANDATORY: "Y", Cardinality.OPTIONAL: "N"}.get(
            definition.cardinality, ""
        )
    else:
        definition = declared  # type: ignore[assignment]
        if declared is not None:
            info.repeating = "Y" if declared.is_list else ""
    if definition is not None:
        info.type = definition.data_type or ""
        info.length = str(definition.length) if definition.length is not None else ""
        info.description = definition.description or ""
    return info


@dataclass
class _Joined:
    """A downstream rule, or one alternative of a source-side rule, resolved to source fields."""

    text: str
    sources: list[str]
    evidence: list[Evidence]
    notes: list[str]
    clean: bool
    via: list[str] = field(default_factory=list)  # middleware fields the value passes through


class RowBuilder:
    def __init__(self, project: Project, integration: Integration) -> None:
        self.project = project
        self.integration = integration
        self.schemas = SchemaIndex(project)
        self.evidence = EvidenceBook()
        self.via = document_names(project, integration.publisher, integration.via_document)
        self.writers: dict[tuple[str, str], list[tuple[str, FieldMapping]]] = defaultdict(list)
        for service in integration.upstream:
            for m in project.definitions[service].field_mappings:
                if m.mapping_type is not MappingType.UNMAPPED:
                    key = (self._document(m.target_document or ""), plain_path(m.target_field))
                    self.writers[key].append((service, m))
        self.bindings = self._bindings()
        self.accumulations = {
            a.variable: a
            for name in integration.services
            for a in find_accumulations(project.services[name].steps)
        }
        self._parameters: dict[tuple[str, str], list[tuple[str, FieldMapping]]] = {}

    def _document(self, name: str) -> str:
        return self.integration.via_document or name if name in self.via else name

    # --- joining ------------------------------------------------------------------------------

    def _bindings(self) -> dict[tuple[str, str], tuple[str, ...]]:
        """Record inputs of called maps: (callee, input) -> the caller's path copied into it."""
        found: dict[tuple[str, str], tuple[str, ...]] = {}

        def walk(steps: list[FlowStep]) -> None:
            for step in steps:
                if step.disabled:
                    continue
                if isinstance(step, InvokeStep) and step.service in self.project.services and step.input_map:
                    for op in step.input_map.operations:
                        target = (
                            parse_path(op.to_path) if isinstance(op, MapCopy) and not op.disabled else None
                        )
                        if target is not None and len(target.segments) == 1 and isinstance(op, MapCopy):
                            source = parse_path(op.from_path)
                            found.setdefault((step.service, target.root), source.key)
                walk(getattr(step, "children", None) or [])

        for name in self.integration.services:
            walk(self.project.services[name].steps)
        return found

    def _locate(self, service: str, m: FieldMapping, source: str) -> list[tuple[str, str]]:
        """(document, path) places where the writer of ``source`` may be found."""
        plain = plain_path(source)
        places = [(self._document(d), plain) for d in (m.source_document or "").split("; ") if d]
        root, _, rest = plain.partition("/")
        bound = self.bindings.get((service, root))
        if bound:
            path = "/".join([*(s.strip() for s in bound[1:]), *([rest] if rest else [])])
            places.append((self._document(bound[0]), path))
        places.append((self._document(root), rest))
        return places

    def _writers_of(self, service: str, m: FieldMapping, source: str) -> list[tuple[str, FieldMapping]]:
        for place in self._locate(service, m, source):
            if self.writers.get(place):
                return [w for w in self.writers[place] if w[1] is not m]
        if "/" not in source:
            return self._parameter(service, plain_path(source))
        return []

    def _parameter(self, service: str, name: str) -> list[tuple[str, FieldMapping]]:
        """What the calling flow puts into a plain input such as ``plantCode``."""
        flow = self.project.services[service]
        if name not in {f.name for f in flow.signature.inputs if f.data_type == "string"}:
            return []
        if (service, name) in self._parameters:
            return self._parameters[(service, name)]
        found: list[tuple[str, FieldMapping]] = []
        for caller in self.integration.services:
            if service not in self.project.calls.get(caller, ()):
                continue
            found += [(caller, r) for r in trace_into(self.project, caller, {name})]
        self._parameters[(service, name)] = found
        return found

    def _join(self, service: str, m: FieldMapping, hops: int = 0) -> tuple[_Joined, str]:
        """The rule of ``m`` in terms of source fields, and its condition in the same terms."""
        text = m.logic or m.expression or ""
        condition = plain_path_text(m.condition or "")
        sources: list[str] = []
        evidence = list(m.evidence)
        notes = list(m.notes)
        clean = m.confidence >= 1.0
        via: list[str] = []
        for source in sorted((m.source_field or "").split("; "), key=len, reverse=True):
            if not source:
                continue
            plain = plain_path(source)
            writers = self._writers_of(service, m, source) if hops < _MAX_HOPS else []
            if not writers:
                sources.append(plain)
                if self.integration.upstream and self._is_intermediate(service, m, source):
                    notes.append(f"'{plain}' is not written by the source side in this upload")
                    clean = False
                text, condition = text.replace(plain, _brief(plain)), condition.replace(plain, _brief(plain))
                continue
            via.append(plain)
            parts = []
            for writer_service, w in writers[:_MAX_ALTERNATIVES]:
                joined, when = self._join(writer_service, w, hops + 1)
                parts.append((joined, when, w))
                evidence += joined.evidence
                notes += joined.notes
                clean = clean and joined.clean
                for s in joined.sources or _idoc_paths(w.condition):
                    if s not in sources:
                        sources.append(s)
            if len(writers) > _MAX_ALTERNATIVES:
                notes.append(
                    f"'{plain}' has {len(writers)} source-side writers; {_MAX_ALTERNATIVES} are shown"
                )
                clean = False
            distinct = {j.text for j, _, _ in parts}
            if len(distinct) == 1 and all(w.mapping_type in _PASSED_ON for _, _, w in parts):
                replacement = parts[0][0].text
                gates = sorted({when for _, when, _ in parts if when})
                complete = any(g.startswith(_OTHERWISE) for g in gates) and len(gates) > 1
                if gates and len(gates) == len(parts) and not complete:
                    clean = False
                    notes.append(f"Source side fills it only when {' or '.join(gates)}")
            elif len(parts) == 1 and not parts[0][1]:
                replacement = parts[0][0].text
            else:
                clean = False
                cases = [(j.text, when) for j, when, _ in parts]
                if len(writers) <= _MAX_ALTERNATIVES:
                    cases = _one_exception(cases)
                replacement = "[" + "; ".join(t + _when(when, len(cases)) for t, when in cases) + "]"
            if "/" in plain:
                text, condition = text.replace(plain, replacement), condition.replace(plain, replacement)
            elif len(replacement) > _MAX_INLINE and text.strip() != plain:
                notes.append(f"'{plain}' is set by the calling flow: {replacement}")
            else:
                text = _replace_value(text, plain, replacement)
                condition = _replace_value(condition, plain, replacement)
        condition = self._name_sources(m, condition)
        for path in sorted(set(_long_paths(f"{text} {condition}")), key=len, reverse=True):
            # Fields only a condition reads: name the source field too when the join is unambiguous.
            shown = _brief(path)
            for document in [*(d for d in (m.source_document or "").split("; ") if d), *self.via]:
                writers = self.writers.get((self._document(document), path), [])
                direct = {
                    plain_path(w.source_field or "") for _, w in writers if w.mapping_type in _PASSED_ON
                }
                if len(direct) == 1 and "" not in direct:
                    shown = _brief(direct.pop())
                    break
            text, condition = text.replace(path, shown), condition.replace(path, shown)
        return _Joined(text, sources, evidence, list(dict.fromkeys(notes)), clean, via), condition

    def _name_sources(self, m: FieldMapping, condition: str) -> str:
        """Replace intermediate fields that only the condition reads by the source field behind them."""
        if not condition:
            return condition
        documents = {self._document(d) for d in [*(m.source_document or "").split("; "), *self.via] if d}
        for (document, path), writers in sorted(self.writers.items(), key=lambda kv: -len(kv[0][1])):
            if document not in documents or path not in condition:
                continue
            direct = {plain_path(w.source_field or "") for _, w in writers if w.mapping_type in _PASSED_ON}
            if len(direct) == 1 and "" not in direct:
                whole = rf"(?<![\w/@*'\"]){re.escape(path)}(?![\w/'\"])"
                shown = _brief(direct.pop())
                condition = re.sub(whole, lambda _, text=shown: text, condition)  # type: ignore[misc]
        return condition

    def _is_intermediate(self, service: str, m: FieldMapping, source: str) -> bool:
        written = {document for document, _ in self.writers}
        return any(document in written for document, _ in self._locate(service, m, source))

    # --- rows ---------------------------------------------------------------------------------

    def build(self) -> list[Row]:
        rows: list[Row] = []
        for target in self.integration.targets:
            names = self.via if self.integration.final == self.integration.upstream else {target}
            if not self.integration.subscriber:
                names = names | self.via
            rows += self._target_rows(target, names, self.integration.final)
        rows += self._envelope_rows()
        for n, row in enumerate(rows, 1):
            row.id = f"r{n}"
        return rows

    def _envelope_rows(self) -> list[Row]:
        """Header and trailer records: maps of the scheduled service, or records it hands to others."""
        rows: list[Row] = []
        for service in self.integration.delivery:
            for target in document_targets(self.project, service):
                rows += self._target_rows(target, {target}, [service])
            for target in sorted(handed_over_records(self.project, service)):
                items = trace_into(self.project, service, {target})
                rows += self._target_rows(target, {target}, [service], items)
        for row in rows:
            row.part = "envelope"
            root = row.target_document.rsplit(":", 1)[-1]
            if row.target.record != root:
                row.target.record = f"{root}/{row.target.record}".strip("/")
        if rows and self.integration.delivery_note:
            rows[0].flags.append(self.integration.delivery_note)  # one question, asked once
        return rows

    def _target_rows(
        self, target: str, names: set[str], services: list[str], traced: list[FieldMapping] | None = None
    ) -> list[Row]:
        written: dict[str, list[tuple[str, FieldMapping]]] = defaultdict(list)
        for service in services:
            source = self.project.definitions[service].field_mappings if traced is None else traced
            for m in source:
                if m.mapping_type is MappingType.UNMAPPED or m.target_field == m.target_document:
                    continue  # the second case only creates the empty document
                if m.target_document in names:
                    written[plain_path(m.target_field)].append((service, m))
        declared = self._declared_fields(target, set(written), services)
        disabled = self._disabled_writes(names, services)
        layout = self._layout(target, set(written) | set(declared), services)
        rows: list[Row] = []
        records: dict[str, list[str]] = {}
        every = [*declared, *(p for p in written if p not in declared)]
        parents = {p.rpartition("/")[0] for p in every}
        for path in every:
            # A record whose fields have their own rows says nothing when it is only assembled.
            if path in parents and all(
                m.logic in (_ASSEMBLED, _NOTHING) and not m.source_field for _, m in written.get(path, [])
            ):
                continue
            records.setdefault(path.rpartition("/")[0], []).append(path)
        for record_path, paths in records.items():
            if not any(p in declared for p in paths):
                paths = self._defined_order(record_path, paths)
            identifier = self._implicit_identifier(target, record_path, paths, written, layout)
            if identifier:
                rows.append(identifier)
            groups = self._occurrences({p: written.get(p, []) for p in paths})
            for number, (label, content) in enumerate(groups):
                for path in paths:
                    items = content.get(path, [])
                    if number and not items and not _in_every_record(layout, path):
                        continue  # a field no occurrence fills is listed once
                    row = self._row(target, path, label, items, declared.get(path), disabled, layout)
                    if not any(written.get(p) for p in paths):
                        _drop_identifier(row)  # no line is written for a record nothing fills
                    rows.append(row)
        return rows

    def _defined_order(self, record_path: str, paths: list[str]) -> list[str]:
        """Order a record's fields as the uploaded definition that matches it best lists them."""
        record = record_path.rpartition("/")[2]
        names = {p.rpartition("/")[2] for p in paths}
        if not record or len(names) < 2:
            return paths
        best: list[str] = []
        score = 0.8 * len(names)
        for _, document in sorted(self.project.documents.items()):
            for item in iter_fields(document.fields):
                if item.name == record and item.children:
                    order = [child.name for child in item.children]
                    if len(names & set(order)) > score:
                        best, score = order, len(names & set(order))
        place = {name: n for n, name in enumerate(best)}
        return sorted(paths, key=lambda p: place.get(p.rpartition("/")[2], len(place)))

    @staticmethod
    def _occurrences(
        content: dict[str, list[tuple[str, FieldMapping]]],
    ) -> list[tuple[str, dict[str, list[tuple[str, FieldMapping]]]]]:
        """Split a record built several times (one entry per attribute, say) into its occurrences."""
        by_condition: dict[str, dict[str, list[tuple[str, FieldMapping]]]] = {}
        for path, items in content.items():
            for service, m in items:
                by_condition.setdefault(m.condition or "", {}).setdefault(path, []).append((service, m))
        sets = [set(g) for g in by_condition.values()]
        common = set.intersection(*sets) if sets else set()
        union = set.union(*sets) if sets else set()
        if len(by_condition) < 2 or "" in by_condition or len(common) < 0.7 * len(union) or len(union) < 2:
            return [("", content)]
        groups = list(by_condition.values())
        labels = _telling_values(list(content), groups) or [
            f"{n} of {len(groups)}" for n in range(1, len(groups) + 1)
        ]
        return list(zip(labels, groups, strict=True))

    def _layout(self, target: str, paths: set[str], services: list[str]) -> FlatFileSchema | None:
        """The flat file schema of a target: by document type name (``X`` + ``DT``), else by fields."""
        references = {
            f.reference
            for s in services
            for f in self.project.services[s].signature.outputs
            if f.name == target and f.reference
        } | {target}
        for schema in self.project.flat_files:
            if f"{schema.namespace.rsplit(':', 1)[-1]}DT" in {r.rsplit(":", 1)[-1] for r in references} and (
                schema.namespace.split(".")[0] in {s.split(".")[0] for s in services}
            ):
                return schema
        best, score = None, 0.8 * len(paths)
        for schema in self.project.flat_files:
            fields = {f"{r.path}/{f.name.strip()}" for r in schema.records for f in r.fields}
            if len(fields & paths) > score:
                best, score = schema, len(fields & paths)
        return best

    def _implicit_identifier(
        self,
        target: str,
        record_path: str,
        paths: list[str],
        written: dict[str, list[tuple[str, FieldMapping]]],
        layout: FlatFileSchema | None,
    ) -> Row | None:
        """A record whose identifier is not one of its fields: the file still starts with it."""
        record = layout.record(record_path) if layout else None
        if layout is None or record is None or not any(written.get(p) for p in paths):
            return None
        has_place = layout.identifier_position is not None or layout.identifier_offset is not None
        if not has_place or any(layout.is_identifier(f) for f in record.fields):
            return None
        info = FieldInfo(record=record_path, name="record-id", path=f"{record_path}/record-id", type="string")
        info.repeating, info.mandatory = "Y" if record.repeats else "N", "Y"
        info.description = (
            f"Position {layout.identifier_position}" if layout.identifier_position is not None else ""
        )
        return Row(
            id="",
            key="|".join([target, info.path, ""]),
            target_document=target,
            target=info,
            occurrence="",
            candidates=[self._from_schema(layout, record, record.name, "record identifier")],
        )

    def _from_schema(self, layout: FlatFileSchema, record: FlatRecord, value: str, what: str) -> Candidate:
        name = layout.namespace.rsplit(":", 1)[-1]
        notes = [f"The {what}: written by the flat file conversion as schema {name} defines it"]
        if value != value.strip():
            notes.append("The value contains a leading or trailing space")
        item = Evidence(
            source_file=layout.source_file,
            location=f"record {record.path}, {what}",
            snippet=f"{what} '{value}'",
            extractor="flat_file_schema",
        )
        return Candidate(
            logic=f"'{value}'",
            condition="",
            sources=[],
            kind=MappingType.CONSTANT,
            constant=value,
            evidence=[self.evidence.add(item)],
            notes=notes,
            settled=True,
            from_schema=True,
        )

    def _declared_fields(
        self, target: str, written: set[str], services: list[str]
    ) -> dict[str, FieldDefinition | None]:
        fields: dict[str, FieldDefinition | None] = {}
        for service in services:
            for output in self.project.services[service].signature.outputs:
                if output.name != target:
                    continue
                doc = self.project.documents.get(output.reference or "")
                for f in iter_fields(doc.fields if doc else output.children):
                    if not f.children and f.name not in _SYSTEM_FIELDS:
                        path = plain_path(f.path)
                        if not doc:
                            path = path.partition("/")[2] or path
                        fields.setdefault(path, f)
        if fields:
            return fields
        # The document type is not in the upload: use an XSD whose fields cover what is written.
        best: dict[str, FieldDefinition | None] = {}
        for schema in self.project.schemas:
            found: dict[str, FieldDefinition | None] = {}
            for f in iter_fields(schema.fields):
                if not f.children and f.name not in _SYSTEM_FIELDS and "@" not in f.name:
                    found[plain_path(f.path)] = f
            for strip in (0, 1):
                shaped = {"/".join(p.split("/")[strip:]): f for p, f in found.items()}
                covered = len(written & set(shaped))
                if covered >= 0.5 * max(1, len(written)) and covered > len(written & set(best)):
                    best = shaped
        # An IDoc schema has hundreds of unused fields: only segments the flow fills are listed.
        records = {p.rpartition("/")[0] for p in written}
        return {p: f for p, f in best.items() if p.rpartition("/")[0] in records}

    def _disabled_writes(self, names: set[str], services: list[str]) -> dict[str, list[int]]:
        found: dict[str, list[int]] = defaultdict(list)
        for service in services:
            for op in iter_map_operations(self.project.services[service].steps):
                raw = getattr(op, "to_path", None) or getattr(op, "field", None)
                if op.disabled and op.op in ("copy", "set") and isinstance(raw, str):
                    path = parse_path(raw)
                    if path.root in names:
                        found[plain_path(path.display_below_root)].append(op.location.line or 0)
        return found

    def _accumulated(self, candidates: list[Candidate]) -> list[Candidate]:
        """ "x is null" copies the item and "x is not null" adds it to x: one rule, not two."""
        for variable, found in self.accumulations.items():
            first, rest = f"{variable} is null", f"{variable} is not null"
            starts = [c for c in candidates if first in c.condition.split(" AND ")]
            adds = [c for c in candidates if rest in c.condition.split(" AND ")]
            if len(starts) != 1 or len(adds) != 1:
                continue
            start, add = starts[0], adds[0]
            kept = [p for p in add.condition.split(" AND ") if p != rest]
            if kept != [p for p in start.condition.split(" AND ") if p != first]:
                continue
            joined = replace(
                add,
                logic=found.wording,
                condition=" AND ".join(kept),
                kind=MappingType.TRANSFORMATION,
                constant=None,
                sources=list({s.path: s for s in [*start.sources, *add.sources]}.values()),
                used=[],
                evidence=list(dict.fromkeys([*start.evidence, *add.evidence])),
                settled=False,
            )
            candidates = [joined if c is add else c for c in candidates if c is not start]
        return candidates

    def _row(
        self,
        target: str,
        path: str,
        occurrence: str,
        items: list[tuple[str, FieldMapping]],
        declared: FieldDefinition | None,
        disabled: dict[str, list[int]],
        layout: FlatFileSchema | None,
    ) -> Row:
        candidates: list[Candidate] = []
        flags: list[str] = []
        missing: set[str] = set()
        java: set[str] = set()
        for service, m in items:
            joined, condition = self._join(service, m)
            text = joined.text
            condition = _without_parent_checks(condition, [*joined.sources, plain_path(m.target_field)])
            kind = _copy_kind(m, text, joined.sources, condition)
            services = {
                s
                for s in _SERVICE_NAME.findall(f"{m.expression or ''} {joined.text} {' '.join(joined.notes)}")
                if not BUILT_IN.match(s) and s in self.integration.missing_services
            }
            named = _SERVICE_NAME.findall(f"{m.expression or ''} {joined.text}")
            java |= self.project.java_services.intersection(named)
            translation_only = {r.service for r in self.project.rules.translation_services}
            missing |= services - translation_only
            candidates.append(
                Candidate(
                    logic=text,
                    condition=condition,
                    sources=[field_info(s, self.schemas) for s in joined.sources],
                    kind=kind,
                    constant=m.constant_value,
                    evidence=[self.evidence.add(e) for e in joined.evidence],
                    notes=joined.notes,
                    via=joined.via,
                    used=[
                        field_info(p, self.schemas)
                        for p in _named_fields(f"{text} {condition}")
                        if p not in {_brief(s) for s in joined.sources}
                    ],
                    settled=joined.clean
                    and not condition
                    and kind in (MappingType.DIRECT, MappingType.CONSTANT),
                )
            )
        merged = self._accumulated(_merge_same(candidates))
        record_path, _, name = path.rpartition("/")
        record = layout.record(record_path) if layout else None
        place = next((f for f in record.fields if f.name.strip() == name), None) if record else None
        if layout and record and place:
            if place.fixed_value is not None:
                # The schema's fixed value is what reaches the file, whatever the flow sets.
                fixed = self._from_schema(layout, record, place.fixed_value, "fixed value")
                if merged and {c.constant for c in merged} != {place.fixed_value}:
                    flags.append("the flow also writes it, but the flat file schema has a fixed value for it")
                merged = [fixed]
            elif not merged and layout.is_identifier(place):
                merged = [self._from_schema(layout, record, record.name, "record identifier")]
        same_condition = defaultdict(list)
        for c in merged:
            same_condition[c.condition].append(c)
        if any(len(v) > 1 for v in same_condition.values()):
            flags.append("written more than once under the same condition: the later write wins")
        if disabled.get(path):
            lines = ", ".join(str(x) for x in disabled[path])
            flags.append(f"a disabled step also writes it (line {lines}); disabled steps never run")
        if missing:
            flags.append("uses a service that is not in the upload")
        if java:
            flags.append(f"Java code is not analysed: check {', '.join(sorted(java))}")
        if not merged and name.upper() == "RECORD_ID":
            flags.append(
                "record identifier: no flow step writes it, and the upload has no flat file schema for it"
            )
        info = field_info(path, self.schemas, declared)
        if place and record:
            _add_layout(info, record, place)
        return Row(
            id="",
            key="|".join([target, path, occurrence]),
            target_document=target,
            target=info,
            occurrence=occurrence,
            candidates=merged,
            flags=flags,
            missing_services=sorted(missing),
        )


def _replace_value(text: str, name: str, value: str) -> str:
    """Put the value of a variable where the variable is used, not where its name only appears."""
    pattern = rf"(?<![\w/.'\"]){re.escape(name)}(?![\w/'\"])(?!\s*=(?!=))"
    return re.sub(pattern, lambda _: value, text)


def segment_path(info: FieldInfo) -> str:
    """A nested IDoc segment with the segments that hold it: ``PARENT/CHILD``."""
    if not is_segment_name(info.record):
        return info.record
    parts = info.path.split("/")
    for end in range(len(parts) - 2, -1, -1):
        if parts[end] != info.record:
            continue
        start = end
        while start and is_segment_name(parts[start - 1]):
            start -= 1
        return "/".join(parts[start : end + 1])
    return info.record


def _drop_identifier(row: Row) -> None:
    if row.candidates and all(c.from_schema and "record identifier" in c.notes[0] for c in row.candidates):
        row.candidates = []


def _telling_values(paths: list[str], groups: list[dict[str, list[tuple[str, FieldMapping]]]]) -> list[str]:
    """The fixed values of the first field that is a different constant in every build of a record."""
    for path in paths:
        values = []
        for group in groups:
            written = {m.constant_value for _, m in group.get(path, [])}
            value = written.pop() if len(written) == 1 else None
            if not value or not value.strip() or len(value) > _MAX_LABEL:
                break
            values.append(value.strip())
        if len(values) == len(groups) == len(set(values)):
            return values
    return []


def _in_every_record(layout: FlatFileSchema | None, path: str) -> bool:
    """The schema writes it into each record: a fixed value or the record identifier."""
    record_path, _, name = path.rpartition("/")
    record = layout.record(record_path) if layout else None
    place = next((f for f in record.fields if f.name.strip() == name), None) if record else None
    if layout is None or place is None:
        return False
    return place.fixed_value is not None or layout.is_identifier(place)


def _add_layout(info: FieldInfo, record: FlatRecord, place: FlatField) -> None:
    if place.position is not None:
        info.description = f"Position {place.position}"
    elif place.offset is not None:
        info.description = f"Offset {place.offset}"
    if place.length is not None:
        info.length = str(place.length)
    info.repeating = info.repeating or ("Y" if record.repeats else "N")
    info.mandatory = info.mandatory or ("Y" if place.mandatory else "N")


def _one_exception(parts: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """One value under one condition and the same other value on every other path: "otherwise".

    Only when the conditions cover every path, so "otherwise" claims nothing the flow does not do.
    """
    texts = [text for text, _ in parts]
    single = [n for n, text in enumerate(texts) if texts.count(text) == 1]
    if len(parts) < 3 or len(set(texts)) != 2 or len(single) != 1:
        return parts
    if not _covers([when.split(" AND ") if when else [] for _, when in parts]):
        return parts
    odd = parts[single[0]]
    other = next(text for text in texts if text != odd[0])
    return [odd, (other, _OTHERWISE)]


def _covers(paths: list[list[str]]) -> bool:
    """Whether the branch conditions leave no way through without a value."""
    if any(not path for path in paths):
        return True
    if not paths:
        return False
    heads = {path[0] for path in paths}
    for head in heads:
        if not head.startswith(f"{_OTHERWISE} ("):
            continue
        cases = head[len(_OTHERWISE) + 2 : -1].split(", ")
        if heads == {head, *cases}:
            return all(_covers([p[1:] for p in paths if p[0] == h]) for h in heads)
    return False


def _when(condition: str, alternatives: int) -> str:
    if not condition:
        return ""
    if alternatives > 1 and condition.startswith(_OTHERWISE) and " AND " not in condition:
        return " otherwise"
    return " otherwise" if condition == _OTHERWISE else f" when {condition}"


def _merge_same(candidates: list[Candidate]) -> list[Candidate]:
    always = {c.logic for c in candidates if not c.condition}
    if len({c.logic for c in candidates}) == 1 and always:
        # The same rule written again under a condition adds nothing.
        for c in candidates:
            c.condition = ""
    candidates = _without_opposites(candidates)
    found: dict[tuple[str, str], Candidate] = {}
    for c in candidates:
        first = found.setdefault((c.logic, c.condition), c)
        if first is not c:
            first.evidence = list(dict.fromkeys([*first.evidence, *c.evidence]))
    return list(found.values())


def _without_opposites(candidates: list[Candidate]) -> list[Candidate]:
    """The same value when "x is null" and when "x is not null" does not depend on x."""
    merged: list[Candidate] = []
    for c in candidates:
        for other in merged:
            a, b = c.condition.split(" AND "), other.condition.split(" AND ")
            differ = set(a) ^ set(b)
            if c.logic != other.logic or len(differ) != 2:
                continue
            short, long = sorted(differ, key=len)
            if short.endswith(" is null") and long == f"{short.removesuffix(' null')} not null":
                other.condition = " AND ".join(p for p in b if p not in differ)
                other.evidence = list(dict.fromkeys([*other.evidence, *c.evidence]))
                break
        else:
            merged.append(c)
    return merged


def plain_path_text(text: str) -> str:
    """Remove list indices from the paths of a condition."""
    return re.sub(r"\[\d*\](?=/|\b|%|\)|\s|$)", "", text)


def _long_paths(text: str) -> list[str]:
    return [p for p in re.findall(r"[\w@*.\-]+(?:/[\w@*.\-]+)+", text) if p.count("/") >= 2]


def _idoc_paths(text: str | None) -> list[str]:
    found = []
    for path in _long_paths(plain_path_text(text or "")):
        parts = path.split("/")
        if len(parts) > 1 and is_segment_name(parts[-2]) and path not in found:
            found.append(path)
    return found


def _named_fields(text: str) -> list[str]:
    """``SEGMENT/FIELD`` references in a rule or condition."""
    found = re.findall(r"(?<![\w@*./])([\w@*]+)/([\w@*]+)(?![\w/])", text)
    return list(dict.fromkeys(f"{s}/{f}" for s, f in found if is_segment_name(s)))


def _brief(path: str) -> str:
    """``.../E1MARAM/MATNR`` -> ``E1MARAM/MATNR``; the full path stays in the source columns."""
    parts = [p for p in path.split("/") if p not in ("*body", "body")]
    return "/".join(parts[-2:])
