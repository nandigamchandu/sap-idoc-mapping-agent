from __future__ import annotations

from pathlib import Path

import pytest

from app.core.exceptions import ArtifactParseError
from app.models.document import Cardinality, FieldDefinition
from app.parsers.xml_parser import parse_xml_bytes
from app.parsers.xsd_parser import parse_xsd_file, parse_xsd_tree

SCHEMA = """<?xml version="1.0" encoding="UTF-8"?>
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
           xmlns:tns="urn:test:item" targetNamespace="urn:test:item" elementFormDefault="qualified">
  <xs:import namespace="urn:other" schemaLocation="other.xsd"/>

  <xs:simpleType name="MaterialNumber">
    <xs:restriction base="xs:string"><xs:maxLength value="18"/></xs:restriction>
  </xs:simpleType>
  <xs:simpleType name="Weight">
    <xs:restriction base="xs:decimal">
      <xs:totalDigits value="13"/><xs:fractionDigits value="3"/>
    </xs:restriction>
  </xs:simpleType>

  <xs:complexType name="DescriptionType">
    <xs:sequence>
      <xs:element name="Language" type="xs:string"/>
      <xs:element name="Text" minOccurs="0">
        <xs:simpleType>
          <xs:restriction base="xs:string"><xs:length value="40"/></xs:restriction>
        </xs:simpleType>
      </xs:element>
    </xs:sequence>
  </xs:complexType>

  <xs:complexType name="BaseItem">
    <xs:sequence><xs:element name="ItemID" type="tns:MaterialNumber"/></xs:sequence>
    <xs:attribute name="action" type="xs:string" use="required"/>
  </xs:complexType>

  <xs:complexType name="Node">
    <xs:sequence><xs:element name="Child" type="tns:Node" minOccurs="0"/></xs:sequence>
  </xs:complexType>

  <xs:group name="Audit">
    <xs:sequence><xs:element name="ChangedBy" type="xs:string"/></xs:sequence>
  </xs:group>

  <xs:element name="Plant" type="xs:string">
    <xs:annotation><xs:documentation>Plant code</xs:documentation></xs:annotation>
  </xs:element>

  <xs:element name="Item">
    <xs:annotation><xs:documentation>Item master record</xs:documentation></xs:annotation>
    <xs:complexType>
      <xs:complexContent>
        <xs:extension base="tns:BaseItem">
          <xs:sequence>
            <xs:element name="GrossWeight" type="tns:Weight">
              <xs:annotation><xs:documentation>  Gross   weight </xs:documentation></xs:annotation>
            </xs:element>
            <xs:element name="Description" type="tns:DescriptionType" maxOccurs="unbounded"/>
            <xs:choice>
              <xs:element name="EAN" type="xs:string"/>
              <xs:element name="UPC" type="xs:string"/>
            </xs:choice>
            <xs:element ref="tns:Plant" maxOccurs="5"/>
            <xs:group ref="tns:Audit"/>
            <xs:element name="Tree" type="tns:Node"/>
            <xs:element name="External" type="ext:Thing" xmlns:ext="urn:other"/>
            <xs:any minOccurs="0"/>
          </xs:sequence>
        </xs:extension>
      </xs:complexContent>
    </xs:complexType>
  </xs:element>
</xs:schema>
"""


@pytest.fixture
def result():  # type: ignore[no-untyped-def]
    return parse_xsd_tree(parse_xml_bytes(SCHEMA.encode(), source_file="item.xsd"), source_file="item.xsd")


def _by_name(fields: list[FieldDefinition]) -> dict[str, FieldDefinition]:
    return {f.name: f for f in fields}


def test_one_document_per_global_element(result) -> None:  # type: ignore[no-untyped-def]
    assert [d.name for d in result.documents] == ["Plant", "Item"]
    assert result.target_namespace == "urn:test:item"
    assert all(d.namespace == "urn:test:item" for d in result.documents)
    assert result.named_complex_types == ["BaseItem", "DescriptionType", "Node"]


def test_extension_inherits_base_fields_and_attributes(result) -> None:  # type: ignore[no-untyped-def]
    item = result.documents[1]
    names = [f.name for f in item.fields]
    assert names[:3] == ["ItemID", "@action", "GrossWeight"]
    fields = _by_name(item.fields)
    assert fields["ItemID"].data_type == "string"
    assert fields["ItemID"].length == 18
    assert (fields["ItemID"].data_type, fields["ItemID"].length) == ("string", 18)
    assert fields["@action"].cardinality is Cardinality.MANDATORY
    assert fields["@action"].path == "Item/@action"


def test_facets_documentation_and_cardinality(result) -> None:  # type: ignore[no-untyped-def]
    fields = _by_name(result.documents[1].fields)
    weight = fields["GrossWeight"]
    assert (weight.data_type, weight.length, weight.decimals) == ("decimal", 13, 3)
    assert weight.description == "Gross weight"
    assert weight.cardinality is Cardinality.MANDATORY

    desc = fields["Description"]
    assert desc.is_list
    children = _by_name(desc.children)
    assert children["Language"].cardinality is Cardinality.MANDATORY
    assert children["Text"].cardinality is Cardinality.OPTIONAL
    assert children["Text"].length == 40
    assert children["Text"].path == "Item/Description/Text"


def test_choice_members_are_optional(result) -> None:  # type: ignore[no-untyped-def]
    fields = _by_name(result.documents[1].fields)
    assert fields["EAN"].cardinality is Cardinality.OPTIONAL
    assert fields["UPC"].cardinality is Cardinality.OPTIONAL


def test_element_ref_and_group_ref(result) -> None:  # type: ignore[no-untyped-def]
    fields = _by_name(result.documents[1].fields)
    plant = fields["Plant"]
    assert plant.is_list  # maxOccurs on the referencing particle
    assert plant.description == "Plant code"
    assert fields["ChangedBy"].data_type == "string"


def test_recursion_and_unresolvable_constructs_become_warnings(result) -> None:  # type: ignore[no-untyped-def]
    fields = _by_name(result.documents[1].fields)
    tree = fields["Tree"]
    assert [c.name for c in tree.children] == ["Child"]
    assert tree.children[0].children == []
    warnings = " | ".join(result.warnings)
    assert "recursive type 'Node'" in warnings
    assert "xs:import of 'other.xsd'" in warnings
    assert "type 'ext:Thing' is defined outside this schema" in warnings
    assert "xs:any" in warnings
    assert fields["External"].data_type == "Thing"


def test_non_schema_is_rejected() -> None:
    with pytest.raises(ArtifactParseError, match="Not an XML Schema"):
        parse_xsd_tree(parse_xml_bytes(b"<root/>", source_file="x.xml"), source_file="x.xml")


def test_parse_from_file(tmp_path: Path) -> None:
    path = tmp_path / "item.xsd"
    path.write_text(SCHEMA)
    assert len(parse_xsd_file(path, source_file="item.xsd").documents) == 2
