"""XSD → :class:`DocumentDefinition` parser.

One document is produced per global ``xs:element``. Supported constructs:
``complexType`` (named and anonymous), ``sequence`` / ``choice`` / ``all`` (nested),
``element ref``, ``group ref``, ``attribute``, ``attributeGroup ref``,
``complexContent`` / ``simpleContent`` ``extension`` and ``restriction``,
``simpleType`` restrictions with ``length`` / ``maxLength`` / ``totalDigits`` /
``fractionDigits``, and ``annotation/documentation``.

Cardinality follows the XSD defaults (``minOccurs`` defaults to 1, so a field is
mandatory unless declared otherwise; choice members are optional). Anything that
cannot be resolved locally (imports, unknown type references, recursion) is
reported in ``warnings`` instead of being guessed.
"""

from __future__ import annotations

from pathlib import Path

from lxml import etree
from pydantic import Field, StrictStr

from app.core.exceptions import ArtifactParseError
from app.models.base import DomainModel
from app.models.document import Cardinality, DocumentDefinition, FieldDefinition
from app.parsers.xml_parser import DEFAULT_MAX_XML_BYTES, local_name, parse_xml_file

XS = "http://www.w3.org/2001/XMLSchema"
_MAX_DEPTH = 64


def _xs(tag: str) -> str:
    return f"{{{XS}}}{tag}"


class XsdParseResult(DomainModel):
    target_namespace: StrictStr | None = None
    documents: list[DocumentDefinition] = Field(default_factory=list)
    named_complex_types: list[StrictStr] = Field(default_factory=list)
    type_documents: list[DocumentDefinition] = Field(
        default_factory=list, description="One document per named complex type (no global element needed)."
    )
    warnings: list[StrictStr] = Field(default_factory=list)


def is_xsd(tree: etree._ElementTree) -> bool:
    return bool(tree.getroot().tag == _xs("schema"))


def parse_xsd_file(path: Path, *, source_file: str, max_bytes: int = DEFAULT_MAX_XML_BYTES) -> XsdParseResult:
    return parse_xsd_tree(
        parse_xml_file(path, source_file=source_file, max_bytes=max_bytes), source_file=source_file
    )


def parse_xsd_tree(tree: etree._ElementTree, *, source_file: str) -> XsdParseResult:
    if not is_xsd(tree):
        raise ArtifactParseError(f"Not an XML Schema (root <{tree.getroot().tag}>)", source_file=source_file)
    return _XsdParser(tree.getroot(), source_file).parse()


class _XsdParser:
    def __init__(self, schema: etree._Element, source_file: str) -> None:
        self.schema = schema
        self.source_file = source_file
        self.target_ns = schema.get("targetNamespace")
        self.warnings: list[str] = []
        self.complex_types = self._index("complexType")
        self.simple_types = self._index("simpleType")
        self.elements = self._index("element")
        self.groups = self._index("group")
        self.attribute_groups = self._index("attributeGroup")

    def _index(self, tag: str) -> dict[str, etree._Element]:
        return {el.get("name"): el for el in self.schema.findall(_xs(tag)) if el.get("name")}

    def _warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def parse(self) -> XsdParseResult:
        for tag in ("import", "include", "redefine"):
            for el in self.schema.findall(_xs(tag)):
                loc = el.get("schemaLocation") or el.get("namespace") or "?"
                self._warn(f"xs:{tag} of '{loc}' is not resolved; types from it are reported by name only")

        documents = []
        documents_from_types: list[DocumentDefinition] = []
        for name, element in self.elements.items():
            fields = self._element_content(element, path=name, stack=(), depth=0)
            documents.append(
                DocumentDefinition(
                    name=name,
                    namespace=self.target_ns,
                    fields=fields,
                    source_file=self.source_file,
                )
            )
        for name, complex_el in self.complex_types.items():
            if name in self.elements:
                continue
            fields = self._complex_type_fields(complex_el, path=name, stack=(name,), depth=0)
            documents_from_types.append(
                DocumentDefinition(
                    name=name, namespace=self.target_ns, fields=fields, source_file=self.source_file
                )
            )
        return XsdParseResult(
            target_namespace=self.target_ns,
            documents=documents,
            named_complex_types=sorted(self.complex_types),
            type_documents=documents_from_types,
            warnings=self.warnings,
        )

    # --- helpers --------------------------------------------------------------------------

    @staticmethod
    def _documentation(el: etree._Element) -> str | None:
        texts = [
            " ".join((d.text or "").split())
            for d in el.findall(f"{_xs('annotation')}/{_xs('documentation')}")
        ]
        joined = " ".join(t for t in texts if t)
        return joined or None

    @staticmethod
    def _occurs(el: etree._Element, *, in_choice: bool) -> tuple[Cardinality, bool]:
        min_occurs = el.get("minOccurs", "1")
        max_occurs = el.get("maxOccurs", "1")
        optional = in_choice or min_occurs == "0"
        is_list = max_occurs == "unbounded" or (max_occurs.isdigit() and int(max_occurs) > 1)
        return (Cardinality.OPTIONAL if optional else Cardinality.MANDATORY), is_list

    def _resolve_simple(
        self, type_ref: str | None, seen: tuple[str, ...] = ()
    ) -> tuple[str | None, dict[str, int]]:
        """Return (base data type, facets) for a named simple type reference."""
        if type_ref is None:
            return None, {}
        name = type_ref.split(":")[-1]
        simple = self.simple_types.get(name)
        if simple is None or name in seen:
            return name, {}
        return self._simple_type_info(simple, (*seen, name))

    def _simple_type_info(
        self, simple: etree._Element, seen: tuple[str, ...] = ()
    ) -> tuple[str | None, dict[str, int]]:
        restriction = simple.find(_xs("restriction"))
        if restriction is None:
            if simple.find(_xs("list")) is not None:
                return "list", {}
            if simple.find(_xs("union")) is not None:
                return "union", {}
            return None, {}
        base = restriction.get("base")
        if base is None:
            inner = restriction.find(_xs("simpleType"))
            data_type, facets = self._simple_type_info(inner, seen) if inner is not None else (None, {})
        else:
            data_type, facets = self._resolve_simple(base, seen)
        facets = dict(facets)
        for facet in ("length", "maxLength", "totalDigits", "fractionDigits"):
            node = restriction.find(_xs(facet))
            if node is not None and (node.get("value") or "").isdigit():
                facets[facet] = int(node.get("value", "0"))
        return data_type, facets

    @staticmethod
    def _apply_facets(facets: dict[str, int]) -> tuple[int | None, int | None]:
        length = facets.get("length", facets.get("maxLength", facets.get("totalDigits")))
        return length, facets.get("fractionDigits")

    # --- structure walking ----------------------------------------------------------------

    def _element_field(
        self, el: etree._Element, *, parent_path: str, stack: tuple[str, ...], depth: int, in_choice: bool
    ) -> FieldDefinition | None:
        ref = el.get("ref")
        if ref is not None:
            target = self.elements.get(ref.split(":")[-1])
            if target is None:
                self._warn(f"element ref '{ref}' could not be resolved")
                cardinality, is_list = self._occurs(el, in_choice=in_choice)
                name = ref.split(":")[-1]
                return FieldDefinition(
                    name=name,
                    path=f"{parent_path}/{name}",
                    data_type=ref,
                    cardinality=cardinality,
                    is_list=is_list,
                    source_file=self.source_file,
                )
            occurs_source, el = el, target
        else:
            occurs_source = el

        name = el.get("name")
        if not name:
            self._warn(f"element without name or ref at line {el.sourceline}")
            return None
        path = f"{parent_path}/{name}"
        cardinality, is_list = self._occurs(occurs_source, in_choice=in_choice)
        data_type, facets = self._leaf_type(el)
        length, decimals = self._apply_facets(facets)
        return FieldDefinition(
            name=name,
            path=path,
            description=self._documentation(el) or self._documentation(occurs_source),
            data_type=data_type,
            length=length,
            decimals=decimals,
            cardinality=cardinality,
            is_list=is_list,
            source_file=self.source_file,
            children=self._element_content(el, path=path, stack=stack, depth=depth + 1),
        )

    def _leaf_type(self, el: etree._Element) -> tuple[str | None, dict[str, int]]:
        type_ref = el.get("type")
        if type_ref is not None:
            local = type_ref.split(":")[-1]
            if local in self.complex_types:
                return None, {}
            if (
                local not in self.simple_types
                and not type_ref.startswith(("xs:", "xsd:"))
                and ":" in type_ref
            ):
                prefix = type_ref.split(":")[0]
                if el.nsmap.get(prefix) not in (XS, self.target_ns):
                    self._warn(f"type '{type_ref}' is defined outside this schema")
            return self._resolve_simple(type_ref)
        simple = el.find(_xs("simpleType"))
        if simple is not None:
            return self._simple_type_info(simple)
        complex_el = el.find(_xs("complexType"))
        if complex_el is not None:
            simple_content = complex_el.find(_xs("simpleContent"))
            if simple_content is not None:
                derivation = simple_content.find(_xs("extension"))
                if derivation is None:
                    derivation = simple_content.find(_xs("restriction"))
                if derivation is not None:
                    return self._resolve_simple(derivation.get("base"))
        return None, {}

    def _element_content(
        self, el: etree._Element, *, path: str, stack: tuple[str, ...], depth: int
    ) -> list[FieldDefinition]:
        """Child fields of an element (from its anonymous or named complex type)."""
        if depth > _MAX_DEPTH:
            self._warn(f"maximum nesting depth reached at '{path}'")
            return []
        complex_el = el.find(_xs("complexType"))
        if complex_el is not None:
            return self._complex_type_fields(complex_el, path=path, stack=stack, depth=depth)
        type_ref = el.get("type")
        if type_ref is None:
            return []
        type_name = type_ref.split(":")[-1]
        named = self.complex_types.get(type_name)
        if named is None:
            return []
        if type_name in stack:
            self._warn(f"recursive type '{type_name}' at '{path}' not expanded")
            return []
        return self._complex_type_fields(named, path=path, stack=(*stack, type_name), depth=depth)

    def _complex_type_fields(
        self, complex_el: etree._Element, *, path: str, stack: tuple[str, ...], depth: int
    ) -> list[FieldDefinition]:
        fields: list[FieldDefinition] = []
        for child in complex_el:
            if not isinstance(child.tag, str):
                continue
            tag = local_name(child.tag)
            if tag in ("sequence", "choice", "all", "group"):
                fields.extend(
                    self._particle_fields(child, path=path, stack=stack, depth=depth, in_choice=False)
                )
            elif tag in ("attribute", "attributeGroup"):
                fields.extend(self._attribute_fields(child, path=path))
            elif tag in ("complexContent", "simpleContent"):
                fields.extend(self._derived_fields(child, path=path, stack=stack, depth=depth))
            elif tag == "anyAttribute":
                self._warn(f"xs:anyAttribute at '{path}' allows undeclared attributes")
        return fields

    def _derived_fields(
        self, content: etree._Element, *, path: str, stack: tuple[str, ...], depth: int
    ) -> list[FieldDefinition]:
        fields: list[FieldDefinition] = []
        for derivation in content:
            if not isinstance(derivation.tag, str):
                continue
            kind = local_name(derivation.tag)
            base = derivation.get("base", "")
            base_name = base.split(":")[-1]
            if kind == "extension" and base_name in self.complex_types:
                if base_name in stack:
                    self._warn(f"recursive base type '{base_name}' at '{path}' not expanded")
                else:
                    fields.extend(
                        self._complex_type_fields(
                            self.complex_types[base_name], path=path, stack=(*stack, base_name), depth=depth
                        )
                    )
            # A complex restriction re-declares the content it keeps, so only the local
            # declaration below applies (the base type is intentionally not inherited).
            fields.extend(self._complex_type_fields(derivation, path=path, stack=stack, depth=depth))
        return fields

    def _particle_fields(
        self, particle: etree._Element, *, path: str, stack: tuple[str, ...], depth: int, in_choice: bool
    ) -> list[FieldDefinition]:
        tag = local_name(particle.tag)
        if tag == "group":
            ref = particle.get("ref")
            group = self.groups.get(ref.split(":")[-1]) if ref else particle
            if group is None:
                self._warn(f"group ref '{ref}' could not be resolved")
                return []
            fields: list[FieldDefinition] = []
            for child in group:
                if isinstance(child.tag, str) and local_name(child.tag) in ("sequence", "choice", "all"):
                    fields.extend(
                        self._particle_fields(child, path=path, stack=stack, depth=depth, in_choice=in_choice)
                    )
            return fields

        choice = in_choice or tag == "choice" or particle.get("minOccurs") == "0"
        fields = []
        for child in particle:
            if not isinstance(child.tag, str):
                continue
            child_tag = local_name(child.tag)
            if child_tag == "element":
                field = self._element_field(
                    child, parent_path=path, stack=stack, depth=depth, in_choice=choice
                )
                if field is not None:
                    fields.append(field)
            elif child_tag in ("sequence", "choice", "all", "group"):
                fields.extend(
                    self._particle_fields(child, path=path, stack=stack, depth=depth, in_choice=choice)
                )
            elif child_tag == "any":
                self._warn(f"xs:any at '{path}' allows undeclared content")
        return fields

    def _attribute_fields(self, el: etree._Element, *, path: str) -> list[FieldDefinition]:
        if local_name(el.tag) == "attributeGroup":
            ref = el.get("ref")
            group = self.attribute_groups.get(ref.split(":")[-1]) if ref else el
            if group is None:
                self._warn(f"attributeGroup ref '{ref}' could not be resolved")
                return []
            result: list[FieldDefinition] = []
            for child in group:
                if isinstance(child.tag, str) and local_name(child.tag) in ("attribute", "attributeGroup"):
                    result.extend(self._attribute_fields(child, path=path))
            return result

        name = el.get("name") or (el.get("ref") or "").split(":")[-1]
        if not name:
            return []
        type_ref = el.get("type")
        simple = el.find(_xs("simpleType"))
        data_type, facets = (
            self._simple_type_info(simple) if simple is not None else self._resolve_simple(type_ref)
        )
        length, decimals = self._apply_facets(facets)
        return [
            FieldDefinition(
                name=f"@{name}",
                path=f"{path}/@{name}",
                description=self._documentation(el),
                data_type=data_type,
                length=length,
                decimals=decimals,
                cardinality=Cardinality.MANDATORY if el.get("use") == "required" else Cardinality.OPTIONAL,
                source_file=self.source_file,
            )
        ]
