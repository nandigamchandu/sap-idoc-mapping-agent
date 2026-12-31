"""Decoder for the webMethods Integration Server "Values" XML serialization.

``manifest.v3``, ``node.idf``, ``node.ndf`` and ``java.frag`` all use this format::

    <Values version="2.0">
      <value name="k">text</value>
      <null name="k"/>
      <number name="k" type="java.lang.Integer">5</number>
      <record name="k" javaclass="com.wm.util.Values"> ...named children... </record>
      <array name="k" type="record|value" depth="1"> ...unnamed items... </array>
      <list name="k"> ...unnamed items... </list>
      <Boolean name="k">true</Boolean>
    </Values>

The element set above is exactly what was observed in real package exports.
Any other element is rejected with an :class:`ArtifactParseError` rather than
silently dropped, so new constructs surface as visible inventory findings.

Like IS ``IData``, a record may repeat a key (seen in real trigger nodes).
:class:`ValuesRecord` follows IData lookup semantics (first occurrence wins)
and keeps every later occurrence in ``duplicates`` so no data is lost.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from lxml import etree

from app.core.exceptions import ArtifactParseError
from app.parsers.xml_parser import DEFAULT_MAX_XML_BYTES, parse_xml_bytes, parse_xml_file


class ValuesRecord(dict[str, Any]):
    """Ordered record; ``duplicates`` holds 2nd+ occurrences of repeated keys."""

    def __init__(self) -> None:
        super().__init__()
        self.duplicates: dict[str, list[Any]] = {}


ValuesData = ValuesRecord

_INTEGER_TYPES = {
    "java.lang.Integer",
    "java.lang.Long",
    "java.lang.Short",
    "java.lang.Byte",
    "java.math.BigInteger",
}
_FLOAT_TYPES = {"java.lang.Double", "java.lang.Float"}
# Java wrapper objects are written as elements named after the class; their text is kept as it is.
_BOXED_TAGS = {
    "Boolean",
    "Byte",
    "Character",
    "Short",
    "Integer",
    "Long",
    "Float",
    "Double",
    "BigInteger",
    "BigDecimal",
    "Date",
}


def is_values_document(tree: etree._ElementTree) -> bool:
    root = tree.getroot()
    return isinstance(root.tag, str) and root.tag == "Values"


def parse_values_file(path: Path, *, source_file: str, max_bytes: int = DEFAULT_MAX_XML_BYTES) -> ValuesData:
    return decode_values_tree(
        parse_xml_file(path, source_file=source_file, max_bytes=max_bytes), source_file=source_file
    )


def parse_values_bytes(data: bytes, *, source_file: str) -> ValuesData:
    return decode_values_tree(parse_xml_bytes(data, source_file=source_file), source_file=source_file)


def decode_values_tree(tree: etree._ElementTree, *, source_file: str) -> ValuesData:
    root = tree.getroot()
    if not is_values_document(tree):
        raise ArtifactParseError(
            f"Expected <Values> root element, found <{root.tag}>", source_file=source_file
        )
    return decode_values_element(root, source_file=source_file)


def decode_values_element(element: etree._Element, *, source_file: str) -> ValuesData:
    """Decode a ``<Values>`` or ``<record>`` element into an ordered dict."""
    result = ValuesRecord()
    for child in element:
        if not isinstance(child.tag, str):
            continue  # comments
        name = child.get("name")
        if name is None:
            raise ArtifactParseError(
                f"<{child.tag}> inside a record has no 'name' attribute (line {child.sourceline})",
                source_file=source_file,
            )
        value = _decode_item(child, source_file=source_file)
        if name in result:
            result.duplicates.setdefault(name, []).append(value)
        else:
            result[name] = value
    return result


def _decode_item(element: etree._Element, *, source_file: str) -> Any:
    tag = element.tag
    if tag == "value" or tag in _BOXED_TAGS:
        return element.text or ""
    if tag == "null":
        return None
    if tag == "number":
        return _decode_number(element, source_file=source_file)
    if tag == "record":
        return decode_values_element(element, source_file=source_file)
    if tag in ("array", "list"):
        return [_decode_item(item, source_file=source_file) for item in element if isinstance(item.tag, str)]
    raise ArtifactParseError(
        f"Unsupported Values element <{tag}> (line {element.sourceline})", source_file=source_file
    )


def _decode_number(element: etree._Element, *, source_file: str) -> int | float | Decimal | str:
    text = (element.text or "").strip()
    java_type = element.get("type", "")
    try:
        if java_type in _INTEGER_TYPES:
            return int(text)
        if java_type in _FLOAT_TYPES:
            return float(text)
        if java_type == "java.math.BigDecimal":
            return Decimal(text)
    except (ValueError, InvalidOperation) as exc:
        raise ArtifactParseError(
            f"Invalid {java_type} value '{text}' (line {element.sourceline})", source_file=source_file
        ) from exc
    return text  # unknown numeric type: keep verbatim rather than guess
