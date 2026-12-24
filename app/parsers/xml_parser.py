"""Secure generic XML parsing and structure inference.

All XML in the application (including XSD and webMethods Values files) is read
through :func:`parse_xml_bytes` / :func:`parse_xml_file`, which:

* never resolve entities, load external DTDs or touch the network (XXE-safe);
* reject documents that declare entities at all (billion-laughs-safe);
* enforce a maximum input size.

:func:`infer_document_from_xml` derives a field structure from an XML *instance*
(e.g. a sample IDoc). It only reports what is present in the file: element
paths, attributes and repetition. It does not guess data types or cardinality.
"""

from __future__ import annotations

from pathlib import Path

from lxml import etree
from pydantic import Field, StrictStr

from app.core.exceptions import ArtifactParseError
from app.models.base import DomainModel
from app.models.document import DocumentDefinition, FieldDefinition

DEFAULT_MAX_XML_BYTES = 50 * 1024 * 1024


def _secure_parser() -> etree.XMLParser:
    return etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
        remove_blank_text=False,
    )


def parse_xml_bytes(
    data: bytes, *, source_file: str, max_bytes: int = DEFAULT_MAX_XML_BYTES
) -> etree._ElementTree:
    """Parse XML bytes securely. Raises :class:`ArtifactParseError` on any problem."""
    if len(data) > max_bytes:
        raise ArtifactParseError(
            f"XML exceeds size limit ({len(data)} > {max_bytes} bytes)", source_file=source_file
        )
    try:
        root = etree.fromstring(data, parser=_secure_parser())
    except etree.XMLSyntaxError as exc:
        raise ArtifactParseError(f"Malformed XML: {exc.msg}", source_file=source_file) from exc
    tree = root.getroottree()
    dtd = tree.docinfo.internalDTD
    if dtd is not None and any(True for _ in dtd.iterentities()):
        raise ArtifactParseError("XML declares DTD entities; rejected for safety", source_file=source_file)
    return tree


def parse_xml_file(
    path: Path, *, source_file: str, max_bytes: int = DEFAULT_MAX_XML_BYTES
) -> etree._ElementTree:
    size = path.stat().st_size
    if size > max_bytes:
        raise ArtifactParseError(
            f"XML exceeds size limit ({size} > {max_bytes} bytes)", source_file=source_file
        )
    return parse_xml_bytes(path.read_bytes(), source_file=source_file, max_bytes=max_bytes)


def local_name(tag: str) -> str:
    """'{ns}name' -> 'name'."""
    return str(etree.QName(tag).localname)


class XmlSummary(DomainModel):
    root_tag: StrictStr
    root_namespace: StrictStr | None = None
    namespaces: dict[StrictStr, StrictStr] = Field(
        default_factory=dict, description="prefix ('' = default) -> URI"
    )
    element_count: int = Field(ge=0)
    max_depth: int = Field(ge=0)


def summarize_xml(tree: etree._ElementTree) -> XmlSummary:
    root = tree.getroot()
    qname = etree.QName(root.tag)
    namespaces = {prefix or "": uri for prefix, uri in (root.nsmap or {}).items()}

    count = 0
    max_depth = 0
    stack: list[tuple[etree._Element, int]] = [(root, 1)]
    while stack:
        element, depth = stack.pop()
        if not isinstance(element.tag, str):  # comments / processing instructions
            continue
        count += 1
        max_depth = max(max_depth, depth)
        stack.extend((child, depth + 1) for child in element)

    return XmlSummary(
        root_tag=qname.localname,
        root_namespace=qname.namespace,
        namespaces=namespaces,
        element_count=count,
        max_depth=max_depth,
    )


# --- structure inference -----------------------------------------------------------------------


class _Node:
    """Mutable accumulator used while merging repeated XML instances."""

    __slots__ = ("attributes", "children", "is_list", "name")

    def __init__(self, name: str) -> None:
        self.name = name
        self.is_list = False
        self.attributes: list[str] = []
        self.children: dict[str, _Node] = {}

    def merge(self, element: etree._Element) -> None:
        for attr in element.attrib:
            attr_name = local_name(attr)
            if attr_name not in self.attributes:
                self.attributes.append(attr_name)
        seen: dict[str, int] = {}
        for child in element:
            if not isinstance(child.tag, str):
                continue
            name = local_name(child.tag)
            seen[name] = seen.get(name, 0) + 1
            node = self.children.setdefault(name, _Node(name))
            node.merge(child)
        for name, occurrences in seen.items():
            if occurrences > 1:
                self.children[name].is_list = True

    def to_fields(self, parent_path: str, source_file: str) -> list[FieldDefinition]:
        fields = [
            FieldDefinition(name=f"@{a}", path=f"{parent_path}/@{a}", source_file=source_file)
            for a in self.attributes
        ]
        for child in self.children.values():
            path = f"{parent_path}/{child.name}"
            fields.append(
                FieldDefinition(
                    name=child.name,
                    path=path,
                    is_list=child.is_list,
                    source_file=source_file,
                    children=child.to_fields(path, source_file),
                )
            )
        return fields


def infer_document_from_xml(
    tree: etree._ElementTree, *, source_file: str, name: str | None = None
) -> DocumentDefinition:
    """Derive the element/attribute structure of an XML instance document."""
    root = tree.getroot()
    root_name = local_name(root.tag)
    node = _Node(root_name)
    node.merge(root)
    return DocumentDefinition(
        name=name or root_name,
        namespace=etree.QName(root.tag).namespace,
        fields=node.to_fields(root_name, source_file),
        source_file=source_file,
    )
