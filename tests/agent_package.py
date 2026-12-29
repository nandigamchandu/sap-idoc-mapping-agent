"""A small publish/subscribe upload: IDoc -> canonical item -> target record. All data is invented."""

from __future__ import annotations

from pathlib import Path

from tests.flow_builder import branch, copy, drop, flow_xml, invoke, map_, set_, transformer
from tests.package_builder import write_zip

ITEM = "Canon.docs:Item"
OUT = "Shop.docs:Record"
IDOC = "ZITEM01/IDOC/E1MARAM"
XREF = "MU007_USREGION_TranslationObjects_v1:getXrefObjectDataValue"
XSD = """<?xml version="1.0"?><xsd:schema xmlns:xsd="http://www.w3.org/2001/XMLSchema">
<xsd:element name="ZITEM01"><xsd:complexType><xsd:sequence>
<xsd:element name="IDOC"><xsd:complexType><xsd:sequence>
<xsd:element name="E1MARAM" maxOccurs="unbounded"><xsd:complexType><xsd:sequence>
<xsd:element name="MATNR" type="xsd:string"/><xsd:element name="MEINS" type="xsd:string" minOccurs="0"/>
</xsd:sequence></xsd:complexType></xsd:element></xsd:sequence></xsd:complexType></xsd:element>
</xsd:sequence></xsd:complexType></xsd:element></xsd:schema>"""


def _field(name: str, kind: str = "string", ref: str | None = None) -> str:
    reference = f'<value name="rec_ref">{ref}</value>' if ref else ""
    return (
        f'<record javaclass="com.wm.util.Values"><value name="node_type">record</value>'
        f'<value name="field_name">{name}</value><value name="field_type">{kind}</value>{reference}</record>'
    )


def _record(name: str, fields: list[str]) -> str:
    return (
        f'<record name="{name}" javaclass="com.wm.util.Values"><value name="node_type">record</value>'
        f'<value name="field_type">record</value><array name="rec_fields" type="record" depth="1">'
        f"{''.join(fields)}</array></record>"
    )


def _service(inputs: list[str], outputs: list[str]) -> str:
    return (
        '<Values version="2.0"><value name="svc_type">flow</value>'
        f'<record name="svc_sig" javaclass="com.wm.util.Values">{_record("sig_in", inputs)}'
        f"{_record('sig_out', outputs)}</record></Values>"
    )


def _trigger(service: str, value: str) -> str:
    return (
        '<Values version="2.0"><value name="node_type">webMethods/trigger</value>'
        '<record name="trigger" javaclass="com.wm.util.Values">'
        '<array name="conditions" type="record" depth="1">'
        '<record javaclass="com.wm.util.Values"><record name="data" javaclass="com.wm.util.Values">'
        '<record name="messageTypeFilterPair" javaclass="com.wm.util.Values">'
        f'<value name="messageType">{ITEM}</value>'
        f'<value name="filter">%Kind% L_EQUALS "{value}"</value></record>'
        f'<value name="serviceName">{service}</value></record></record></array></record></Values>'
    )


def package_files(prefix: str = "Shop/") -> dict[str, str]:
    ns = f"{prefix}ns/Shop"
    return {
        f"{prefix}manifest.v3": '<Values version="2.0"><value name="name">Shop</value></Values>',
        f"{ns}/docs/Record/node.ndf": (
            '<Values version="2.0">'
            + _record("record", [_field(n) for n in ("SKU", "UNIT", "NAME", "ACTION", "STOCK", "COLOR")])
            + "</Values>"
        ),
        f"{ns}/src/publishItem/node.ndf": _service([_field("ZITEM01", "record")], []),
        f"{ns}/src/publishItem/flow.xml": flow_xml(
            invoke("Shop.src:mapIdocToItem", [], []),
            invoke("pub.publish:publish", [set_("documentTypeName", ITEM), copy(ITEM, "document")], []),
        ),
        f"{ns}/src/mapIdocToItem/node.ndf": _service(
            [_field("ZITEM01", "record")], [_field(ITEM, "recref", ITEM)]
        ),
        f"{ns}/src/mapIdocToItem/flow.xml": flow_xml(
            map_(copy(f"{IDOC}/MATNR", "tmp")),
            map_(
                copy("tmp", f"{ITEM}/ID"),
                copy(f"{IDOC}/MEINS", f"{ITEM}/Unit"),
                copy(f"{IDOC}/E1MAKTM/MAKTX", f"{ITEM}/Text"),
                set_(f"{ITEM}/Kind", "ITEM"),
            ),
        ),
        f"{ns}/trg/onItem/node.ndf": _trigger("Shop.tgt:processItem", "ITEM"),
        f"{ns}/trg/onPrice/node.ndf": _trigger("Shop.tgt:processPrice", "PRICE"),
        f"{ns}/tgt/processItem/node.ndf": _service([_field(ITEM, "recref", ITEM)], []),
        f"{ns}/tgt/processItem/flow.xml": flow_xml(invoke("Shop.tgt:mapItemToRecord", [], [])),
        f"{ns}/tgt/processPrice/node.ndf": _service(
            [_field(ITEM, "recref", ITEM)], [_field(OUT, "recref", OUT)]
        ),
        f"{ns}/tgt/processPrice/flow.xml": flow_xml(map_(copy(f"{ITEM}/ID", f"{OUT}/NAME"))),
        f"{ns}/tgt/mapItemToRecord/node.ndf": _service(
            [_field(ITEM, "recref", ITEM)], [_field(OUT, "recref", OUT)]
        ),
        f"{ns}/tgt/mapItemToRecord/flow.xml": flow_xml(
            map_(
                copy(f"{ITEM}/ID", f"{OUT}/SKU"),
                transformer(
                    XREF,
                    [set_("objectName", "UOM"), copy(f"{ITEM}/Unit", "In_Value")],
                    [copy("Out_Value", f"{OUT}/UNIT")],
                ),
                transformer(
                    "pub.string:toUpper", [copy(f"{ITEM}/Text", "inString")], [copy("value", f"{OUT}/NAME")]
                ),
                copy(f"{ITEM}/ID", f"{OUT}/COLOR", disabled=True),
            ),
            branch(
                map_(set_(f"{OUT}/ACTION", "D"), name="X"),
                map_(set_(f"{OUT}/ACTION", "N"), name="$default"),
                switch=f"/{ITEM}/Unit",
            ),
            invoke(
                "Warehouse.api:getStock", [copy(f"{ITEM}/ID", "item")], [copy("quantity", f"{OUT}/STOCK")]
            ),
            map_(set_("login/password", "s3cret-value"), drop("login")),
        ),
    }


def relay_files() -> dict[str, str]:
    """One service that a trigger starts and that publishes its result under another document type."""
    ns = "ns/Relay"
    source, target = "Source.docs:Item", "Relay.docs:Item"
    trigger = _trigger("Relay.services:forward", "ITEM").replace(ITEM, source)
    return {
        "manifest.v3": '<Values version="2.0"><value name="name">Relay</value></Values>',
        f"{ns}/trg/onItem/node.ndf": trigger,
        f"{ns}/services/forward/node.ndf": _service([_field(source, "recref", source)], []),
        f"{ns}/services/forward/flow.xml": flow_xml(
            map_(copy(f"{source}/data/IDOC/E1MARAM/MATNR", f"{target}/ID")),
            invoke("pub.publish:publish", [set_("documentTypeName", target), copy(target, "document")], []),
        ),
    }


def write_upload(tmp_path: Path) -> list[Path]:
    """The package as a ZIP inside a ZIP, and an XSD beside it."""
    inner = write_zip(tmp_path / "Shop.zip", dict(package_files("")))
    outer = write_zip(tmp_path / "upload.zip", {"export/Shop.zip": inner.read_bytes()})
    schema = tmp_path / "item.xsd"
    schema.write_text(XSD, encoding="utf-8")
    return [outer, schema]
