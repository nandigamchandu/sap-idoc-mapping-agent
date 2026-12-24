from __future__ import annotations

from pathlib import Path

import pytest

from app.core.exceptions import ArtifactParseError
from app.parsers.xml_parser import (
    infer_document_from_xml,
    parse_xml_bytes,
    parse_xml_file,
    summarize_xml,
)

IDOC_SAMPLE = b"""<?xml version="1.0"?>
<MATMAS05>
  <IDOC BEGIN="1">
    <EDI_DC40 SEGMENT="1"><DOCNUM>0000001</DOCNUM><MESTYP>MATMAS</MESTYP></EDI_DC40>
    <E1MARAM SEGMENT="1">
      <MATNR>000000000000000001</MATNR>
      <E1MAKTM SEGMENT="1"><SPRAS>E</SPRAS><MAKTX>Desc</MAKTX></E1MAKTM>
      <E1MAKTM SEGMENT="1"><SPRAS>D</SPRAS><MAKTX>Besch</MAKTX></E1MAKTM>
    </E1MARAM>
  </IDOC>
</MATMAS05>
"""


def test_parses_and_summarizes() -> None:
    summary = summarize_xml(parse_xml_bytes(IDOC_SAMPLE, source_file="s.xml"))
    assert summary.root_tag == "MATMAS05"
    assert summary.root_namespace is None
    assert summary.element_count == 13
    assert summary.max_depth == 5


def test_summary_reports_namespaces() -> None:
    xml = b'<a:root xmlns:a="urn:a" xmlns="urn:default"><child/></a:root>'
    summary = summarize_xml(parse_xml_bytes(xml, source_file="s.xml"))
    assert summary.root_tag == "root"
    assert summary.root_namespace == "urn:a"
    assert summary.namespaces == {"a": "urn:a", "": "urn:default"}


def test_malformed_xml_raises_parse_error() -> None:
    with pytest.raises(ArtifactParseError, match="Malformed XML") as exc:
        parse_xml_bytes(b"<root><unclosed></root>", source_file="bad.xml")
    assert exc.value.source_file == "bad.xml"


def test_external_entity_is_rejected(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET")
    xxe = f"""<?xml version="1.0"?>
<!DOCTYPE r [<!ENTITY xxe SYSTEM "file://{secret}">]>
<r>&xxe;</r>""".encode()
    with pytest.raises(ArtifactParseError, match="entities"):
        parse_xml_bytes(xxe, source_file="xxe.xml")


def test_billion_laughs_is_rejected() -> None:
    bomb = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>
<lolz>&lol2;</lolz>"""
    with pytest.raises(ArtifactParseError, match="entities"):
        parse_xml_bytes(bomb, source_file="bomb.xml")


def test_size_limit_enforced(tmp_path: Path) -> None:
    path = tmp_path / "big.xml"
    path.write_bytes(b"<r>" + b"x" * 100 + b"</r>")
    with pytest.raises(ArtifactParseError, match="size limit"):
        parse_xml_file(path, source_file="big.xml", max_bytes=50)


def test_infer_document_structure_marks_repeated_elements() -> None:
    doc = infer_document_from_xml(parse_xml_bytes(IDOC_SAMPLE, source_file="s.xml"), source_file="s.xml")
    assert doc.name == "MATMAS05"
    idoc = doc.fields[0]
    assert idoc.path == "MATMAS05/IDOC"
    assert [f.name for f in idoc.children] == ["@BEGIN", "EDI_DC40", "E1MARAM"]
    maram = idoc.children[2]
    makt = next(f for f in maram.children if f.name == "E1MAKTM")
    assert makt.is_list is True
    assert makt.path == "MATMAS05/IDOC/E1MARAM/E1MAKTM"
    assert [f.name for f in makt.children] == ["@SEGMENT", "SPRAS", "MAKTX"]
    # inference never invents types or cardinality
    assert makt.data_type is None
    assert makt.cardinality.value == "unknown"
    assert all(f.source_file == "s.xml" for f in maram.children)


def test_infer_merges_children_across_repeated_instances() -> None:
    xml = b"<r><item><a/></item><item><b/></item></r>"
    doc = infer_document_from_xml(parse_xml_bytes(xml, source_file="s.xml"), source_file="s.xml")
    item = doc.fields[0]
    assert item.is_list
    assert [c.name for c in item.children] == ["a", "b"]
