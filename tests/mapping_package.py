"""A small synthetic package with real mapping semantics, shared by parser/workflow/API tests.

Services (all invented test data, shaped like real IS exports):

* ``maps:idocToCanon`` reads an IDoc and writes the canonical ``pkg.canon:Item``
  (``E1MARAM/MATNR → Header/ID``, ``E1MARAM/WRKST → Header/Cat``).
* ``maps:toMarc`` reads the canonical and writes ``marc`` (doc type ``docs:MARC``):
  ``SKU`` direct, ``PROD_CAT`` translation, ``NOTE2`` from an unknown service
  (inferred, so it needs review), ``NOTE1`` unmapped.
* ``maps:broken`` has a flow construct the parser does not know (reported error).
"""

from __future__ import annotations

from pathlib import Path

from tests.flow_builder import copy, flow_xml, invoke, map_, set_
from tests.package_builder import FOLDER_IDF, MANIFEST, PKG, build_zip

CANON = "pkg.canon:Item"
IDOC = "IDOC_Canonical"
XLATE = "MU007_USREGION_TranslationObjects_v1:getXrefObjectDataValue"


def _side(name: str, fields: str) -> str:
    return (
        f'<record name="{name}" javaclass="com.wm.util.Values">'
        f'<array name="rec_fields" type="record" depth="1">{fields}</array></record>'
    )


def signature(inputs: str, outputs: str, comment: str = "") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Values version="2.0">
  <value name="svc_type">flow</value>
  <value name="node_comment">{comment}</value>
  <record name="svc_sig" javaclass="com.wm.util.Values">
    {_side("sig_in", inputs)}{_side("sig_out", outputs)}
  </record>
</Values>"""


def fld(name: str, field_type: str = "string", ref: str | None = None) -> str:
    ref_xml = f'<value name="rec_ref">{ref}</value>' if ref else ""
    return (
        f'<record javaclass="com.wm.util.Values"><value name="field_name">{name}</value>'
        f'<value name="field_type">{field_type}</value><value name="field_dim">0</value>{ref_xml}</record>'
    )


MARC_DOC = f"""<?xml version="1.0" encoding="UTF-8"?>
<Values version="2.0">
  <record name="record" javaclass="com.wm.util.Values">
    <value name="node_type">record</value>
    <value name="node_nsName">{PKG}.docs:MARC</value>
    <array name="rec_fields" type="record" depth="1">
      {fld("SKU")}{fld("PROD_CAT")}{fld("NOTE1")}{fld("NOTE2")}
    </array>
  </record>
</Values>"""


def mapping_package_files(*, include_broken: bool = True) -> dict[str, str]:
    ns = f"ns/{PKG}"
    files = {
        "manifest.v3": MANIFEST,
        f"{ns}/node.idf": FOLDER_IDF,
        f"{ns}/docs/MARC/node.ndf": MARC_DOC,
        f"{ns}/maps/idocToCanon/node.ndf": signature(fld(IDOC, "record"), fld(CANON, "recref", CANON)),
        f"{ns}/maps/idocToCanon/flow.xml": flow_xml(
            map_(
                copy(f"{IDOC}/ZMATMA05/IDOC/E1MARAM/MATNR", f"{CANON}/Header/ID"),
                copy(f"{IDOC}/ZMATMA05/IDOC/E1MARAM/WRKST", f"{CANON}/Header/Cat"),
            )
        ),
        f"{ns}/maps/toMarc/node.ndf": signature(
            fld(CANON, "recref", CANON), fld("marc", "recref", f"{PKG}.docs:MARC"), "Maps Item to MARC"
        ),
        f"{ns}/maps/toMarc/flow.xml": flow_xml(
            map_(copy(f"{CANON}/Header/ID", "marc/SKU")),
            invoke(
                XLATE,
                [copy(f"{CANON}/Header/Cat", "In_Value"), set_("objectName", "SAP_ProductCategory_MARC")],
                [copy("Out_Value", "marc/PROD_CAT")],
            ),
            invoke("other.pkg:enrich", [copy(f"{CANON}/Header/ID", "id")], [copy("result", "marc/NOTE2")]),
        ),
    }
    if include_broken:
        files[f"{ns}/maps/broken/node.ndf"] = signature("", "")
        files[f"{ns}/maps/broken/flow.xml"] = '<FLOW VERSION="3.0"><RETRY/></FLOW>'
    return files


def write_mapping_package(root: Path, **kwargs: bool) -> Path:
    for name, content in mapping_package_files(**kwargs).items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def mapping_package_zip(**kwargs: bool) -> bytes:
    return build_zip(dict(mapping_package_files(**kwargs)))
