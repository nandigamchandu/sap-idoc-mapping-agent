from __future__ import annotations

from decimal import Decimal

import pytest

from app.core.exceptions import ArtifactParseError
from app.parsers.is_values_parser import ValuesRecord, parse_values_bytes
from tests.package_builder import MANIFEST, TRIGGER_NDF


def _values(body: str) -> bytes:
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<Values version="2.0">{body}</Values>'.encode()


def test_decodes_all_observed_element_types() -> None:
    data = parse_values_bytes(
        _values(
            """
            <value name="s">text</value>
            <value name="empty"></value>
            <null name="n"/>
            <number name="i" type="java.lang.Integer">42</number>
            <number name="d" type="java.lang.Double">1.5</number>
            <number name="b" type="java.math.BigDecimal">10.25</number>
            <number name="x" type="com.custom.Num">7</number>
            <record name="r" javaclass="com.wm.util.Values"><value name="k">v</value></record>
            <array name="vals" type="value" depth="1"><value>a</value><value>b</value></array>
            <array name="recs" type="record" depth="1">
              <record javaclass="com.wm.util.Values"><value name="f">1</value></record>
            </array>
            """
        ),
        source_file="t.ndf",
    )
    assert data["s"] == "text"
    assert data["empty"] == ""
    assert data["n"] is None
    assert data["i"] == 42
    assert data["d"] == 1.5
    assert data["b"] == Decimal("10.25")
    assert data["x"] == "7"  # unknown numeric type kept verbatim
    assert data["r"] == {"k": "v"}
    assert data["vals"] == ["a", "b"]
    assert data["recs"] == [{"f": "1"}]
    assert list(data) == ["s", "empty", "n", "i", "d", "b", "x", "r", "vals", "recs"]  # order preserved


def test_duplicate_keys_follow_idata_semantics() -> None:
    data = parse_values_bytes(TRIGGER_NDF.encode(), source_file="trigger.ndf")
    assert isinstance(data, ValuesRecord)
    assert data["trigger"] == {"concurrent": "true"}  # first occurrence wins
    assert data.duplicates == {"trigger": [{"concurrent": "false"}]}


def test_manifest_requires_record_keys() -> None:
    data = parse_values_bytes(MANIFEST.encode(), source_file="manifest.v3")
    assert list(data["requires"]) == ["WmPublic", "Test_TranslationObjects_v1"]
    assert data["startup_services"] == {"TestPkg_v1.utils:init": None}


def test_unknown_element_is_reported_not_dropped() -> None:
    with pytest.raises(ArtifactParseError, match="Unsupported Values element <boolean>"):
        parse_values_bytes(_values('<boolean name="b">true</boolean>'), source_file="t.ndf")


def test_missing_name_attribute_is_rejected() -> None:
    with pytest.raises(ArtifactParseError, match="no 'name'"):
        parse_values_bytes(_values("<value>orphan</value>"), source_file="t.ndf")


def test_invalid_number_is_rejected() -> None:
    with pytest.raises(ArtifactParseError, match=r"Invalid java\.lang\.Integer"):
        parse_values_bytes(_values('<number name="i" type="java.lang.Integer">abc</number>'), source_file="t")


def test_non_values_root_is_rejected() -> None:
    with pytest.raises(ArtifactParseError, match="Expected <Values>"):
        parse_values_bytes(b"<FLOW/>", source_file="flow.xml")
