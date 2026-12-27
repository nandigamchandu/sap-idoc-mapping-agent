"""Builds small synthetic webMethods IS package archives for tests.

The layout and Values XML shapes mirror what real IS package exports contain
(manifest.v3, ns/<folder>/node.idf, node.ndf + flow.xml, *.bak, code/, pub/),
but all names and content are invented test data.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

PKG = "TestPkg_v1"

MANIFEST = f"""<?xml version="1.0" encoding="UTF-8"?>

<Values version="2.0">
  <value name="enabled">yes</value>
  <value name="version">2.0</value>
  <record name="startup_services" javaclass="com.wm.util.Values">
    <null name="{PKG}.utils:init"/>
  </record>
  <record name="requires" javaclass="com.wm.util.Values">
    <value name="WmPublic">*.*</value>
    <value name="Test_TranslationObjects_v1">*.*</value>
  </record>
  <value name="name">{PKG}</value>
  <value name="build">7</value>
  <value name="description">Synthetic test package</value>
</Values>
"""

MANIFEST_WITHOUT_NAME = """<?xml version="1.0" encoding="UTF-8"?>

<Values version="2.0">
  <value name="enabled">yes</value>
  <value name="version">1.0</value>
  <null name="requires"/>
</Values>
"""

FOLDER_IDF = """<?xml version="1.0" encoding="UTF-8"?>

<Values version="2.0">
</Values>
"""

FLOW_NDF = """<?xml version="1.0" encoding="UTF-8"?>

<Values version="2.0">
  <value name="svc_type">flow</value>
  <value name="svc_subtype">default</value>
  <record name="svc_sig" javaclass="com.wm.util.Values">
    <record name="sig_in" javaclass="com.wm.util.Values">
      <value name="node_type">record</value>
      <array name="rec_fields" type="record" depth="1">
      </array>
    </record>
  </record>
  <number name="retry_max" type="java.lang.Integer">0</number>
</Values>
"""

FLOW_XML = """<?xml version="1.0" encoding="UTF-8"?>

<FLOW VERSION="3.0" CLEANUP="true">
  <COMMENT></COMMENT>
  <MAP MODE="STANDALONE">
    <MAPTARGET>
<Values version="2.0">
  <record name="xml" javaclass="com.wm.util.Values">
    <value name="node_type">record</value>
  </record>
</Values>
    </MAPTARGET>
  </MAP>
</FLOW>
"""

FLOW_XML_OLD = FLOW_XML.replace('MODE="STANDALONE"', 'MODE="INPUT"')

JAVA_NDF = FLOW_NDF.replace(">flow<", ">java<").replace(">default<", ">unknown<")

TRIGGER_NDF = f"""<?xml version="1.0" encoding="UTF-8"?>

<Values version="2.0">
  <value name="node_type">webMethods/trigger</value>
  <value name="node_nsName">{PKG}.triggers:onItem</value>
  <record name="trigger" javaclass="com.wm.util.Values">
    <value name="concurrent">true</value>
  </record>
  <record name="trigger" javaclass="com.wm.util.Values">
    <value name="concurrent">false</value>
  </record>
</Values>
"""

DOCTYPE_NDF = f"""<?xml version="1.0" encoding="UTF-8"?>

<Values version="2.0">
  <record name="record" javaclass="com.wm.util.Values">
    <value name="node_type">record</value>
    <value name="node_nsName">{PKG}.old_location:ItemDoc</value>
    <value name="field_type">record</value>
    <array name="rec_fields" type="record" depth="1">
      <record javaclass="com.wm.util.Values">
        <value name="node_type">record</value>
        <value name="field_name">MATNR</value>
        <value name="field_type">string</value>
      </record>
    </array>
  </record>
</Values>
"""

FFSCHEMA_NDF = f"""<?xml version="1.0" encoding="UTF-8"?>

<Values version="2.0">
  <value name="node_type">Flat File Schema</value>
  <value name="node_nsName">{PKG}.schema:ItemFFS</value>
  <value name="IDataEncoded">CwQAAAABBQEEGQBjAG8AbQ==</value>
</Values>
"""

XSD = """<?xml version="1.0" encoding="UTF-8"?>
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="Item">
    <xs:complexType>
      <xs:sequence>
        <xs:element name="ItemID" type="xs:string"/>
      </xs:sequence>
    </xs:complexType>
  </xs:element>
</xs:schema>
"""


def standard_package_files(prefix: str = "") -> dict[str, bytes]:
    """A representative package. ``prefix`` nests it under a folder (e.g. 'TestPkg_v1/')."""
    ns = f"{prefix}ns/{PKG}"
    files = {
        f"{prefix}manifest.v3": MANIFEST,
        f"{ns}/node.idf": FOLDER_IDF,
        f"{ns}/maps/node.idf": FOLDER_IDF,
        f"{ns}/maps/mapItem/node.ndf": FLOW_NDF,
        f"{ns}/maps/mapItem/flow.xml": FLOW_XML,
        f"{ns}/maps/mapItem/flow.xml.bak": FLOW_XML_OLD,
        f"{ns}/maps/mapSame/node.ndf": FLOW_NDF,
        f"{ns}/maps/mapSame/flow.xml": FLOW_XML,
        f"{ns}/maps/mapSame/flow.xml.bak": FLOW_XML,
        f"{ns}/utils/list/node.ndf": JAVA_NDF,
        f"{ns}/triggers/onItem/node.ndf": TRIGGER_NDF,
        f"{ns}/documents/ItemDoc/node.ndf": DOCTYPE_NDF,
        f"{ns}/schema/ItemFFS/node.ndf": FFSCHEMA_NDF,
        f"{prefix}pub/index.html": "<html><body>pkg</body></html>",
        f"{prefix}resources/item.xsd": XSD,
        f"{prefix}resources/sample.json": '{"item": {"id": "1"}}',
    }
    encoded = {k: v.encode("utf-8") for k, v in files.items()}
    encoded[f"{prefix}code/classes/{PKG}/utils.class"] = b"\xca\xfe\xba\xbe\x00\x00\x00\x34"
    return encoded


def build_zip(files: dict[str, bytes | str], *, compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def write_zip(path: Path, files: dict[str, bytes | str]) -> Path:
    path.write_bytes(build_zip(files))
    return path


DEP_PKG = "TestDepPkg_v1"


def dependency_package_files(name: str = DEP_PKG) -> dict[str, bytes]:
    """A second package laid out like a real IS export: ns/ only, no manifest."""
    files = {
        f"ns/{name}/node.idf": FOLDER_IDF,
        f"ns/{name}/docs/node.idf": FOLDER_IDF,
        f"ns/{name}/docs/LookupDoc/node.ndf": DOCTYPE_NDF,
    }
    return {k: v.encode("utf-8") for k, v in files.items()}
