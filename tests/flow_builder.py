"""Tiny DSL for writing synthetic ``flow.xml`` documents in tests.

Paths are written in readable form (``Doc/Items[]/ID``) and encoded in the IS
coded form (``/Doc;2;0/Items;2;1/ID;1;0``): the last segment is a string,
intermediate segments are records, and ``[]`` marks a list. ``[n]`` keeps an
explicit index. A segment containing ':' (an IS document-type name) is
encoded as a document reference.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from app.models.document import FieldDefinition
from app.models.flow import FlowService, ServiceSignature
from app.parsers.flow_parser import parse_flow_xml

_SEG = re.compile(r"^(?P<name>.*?)(?P<list>\[(?P<idx>\d*)\])?$")


def coded(path: str) -> str:
    parts = path.split("/")
    out = []
    for i, part in enumerate(parts):
        m = _SEG.match(part)
        assert m is not None
        name, is_list, idx = m["name"], m["list"] is not None, m["idx"]
        last = i == len(parts) - 1
        name_with_idx = f"{name}[{idx}]" if idx else name
        if ":" in name:
            out.append(f"{name_with_idx};4;{1 if is_list else 0};{name}")
        else:
            out.append(f"{name_with_idx};{1 if last else 2};{1 if is_list else 0}")
    return "/" + "/".join(out)


def _attr(name: str, value: str | None) -> str:
    return f" {name}={quoteattr(value)}" if value is not None else ""


def copy(frm: str, to: str, *, disabled: bool = False) -> str:
    return f'<MAPCOPY NAME="Link" FROM={quoteattr(coded(frm))} TO={quoteattr(coded(to))}' + (
        ' DISABLED="true"/>' if disabled else "/>"
    )


def set_(field: str, value: object, *, variables: bool = False) -> str:
    if isinstance(value, str):
        data = f'<value name="xml">{escape(value)}</value>'
    else:
        data = _values_xml("xml", value)
    return (
        f'<MAPSET NAME="Setter" OVERWRITE="true" VARIABLES="{str(variables).lower()}" '
        f'FIELD={quoteattr(coded(field))}><DATA ENCODING="XMLValues" I18N="true">'
        f'<Values version="2.0">{data}</Values></DATA></MAPSET>'
    )


def _values_xml(name: str | None, value: object) -> str:
    n = _attr("name", name)
    if isinstance(value, str):
        return f"<value{n}>{escape(value)}</value>"
    if isinstance(value, dict):
        inner = "".join(_values_xml(k, v) for k, v in value.items())
        return f'<record{n} javaclass="com.wm.util.Values">{inner}</record>'
    if isinstance(value, list):
        kind = "record" if value and isinstance(value[0], dict) else "value"
        inner = "".join(_values_xml(None, v) for v in value)
        return f'<array{n} type="{kind}" depth="1">{inner}</array>'
    raise TypeError(json.dumps(value))


def drop(field: str) -> str:
    return f'<MAPDELETE NAME="Dropper" FIELD={quoteattr(coded(field))}/>'


def map_(
    *ops: str, mode: str = "STANDALONE", name: str | None = None, comment: str = "", disabled: bool = False
) -> str:
    dis = ' DISABLED="true"' if disabled else ""
    head = f'<MAP MODE="{mode}"{_attr("NAME", name)}{dis}>'
    return f"{head}<COMMENT>{escape(comment)}</COMMENT>{''.join(ops)}</MAP>"


def invoke(
    service: str, inputs: list[str] | None = None, outputs: list[str] | None = None, *, disabled: bool = False
) -> str:
    dis = ' DISABLED="true"' if disabled else ""
    body = ""
    if inputs is not None:
        body += map_(*inputs, mode="INPUT")
    if outputs is not None:
        body += map_(*outputs, mode="OUTPUT")
    head = f'<INVOKE TIMEOUT="" SERVICE="{service}" VALIDATE-IN="$none" VALIDATE-OUT="$none"{dis}>'
    return f"{head}{body}</INVOKE>"


def transformer(service: str, inputs: list[str], outputs: list[str]) -> str:
    return (
        f'<MAPINVOKE SERVICE="{service}" INVOKE-ORDER="0">'
        f"{map_(*inputs, mode='INVOKEINPUT')}{map_(*outputs, mode='INVOKEOUTPUT')}</MAPINVOKE>"
    )


def branch(*children: str, switch: str | None = None, label_expressions: bool = False) -> str:
    attrs = _attr("SWITCH", switch) + (' LABELEXPRESSIONS="true"' if label_expressions else "")
    return f'<BRANCH TIMEOUT=""{attrs}>{"".join(children)}</BRANCH>'


def sequence(*children: str, name: str | None = None, exit_on: str = "FAILURE") -> str:
    return f'<SEQUENCE TIMEOUT="" EXIT-ON="{exit_on}"{_attr("NAME", name)}>{"".join(children)}</SEQUENCE>'


def loop(*children: str, in_array: str) -> str:
    return f'<LOOP TIMEOUT="" IN-ARRAY={quoteattr(in_array)}>{"".join(children)}</LOOP>'


def flow_xml(*steps: str) -> str:
    head = '<?xml version="1.0" encoding="UTF-8"?>\n<FLOW VERSION="3.0" CLEANUP="true">'
    return f"{head}{''.join(steps)}</FLOW>\n"


def field(
    name: str,
    data_type: str = "string",
    reference: str | None = None,
    children: list[FieldDefinition] | None = None,
) -> FieldDefinition:
    return FieldDefinition(
        name=name, path=name, data_type=data_type, reference=reference, children=children or []
    )


def build_service(
    tmp_path: Path,
    *steps: str,
    inputs: list[FieldDefinition] | None = None,
    outputs: list[FieldDefinition] | None = None,
    namespace: str = "Test.maps:mapItem",
) -> FlowService:
    path = tmp_path / "flow.xml"
    path.write_text(flow_xml(*steps), encoding="utf-8")
    signature = ServiceSignature(inputs=inputs or [], outputs=outputs or [])
    return parse_flow_xml(
        path, source_file="ns/Test/maps/mapItem/flow.xml", namespace=namespace, signature=signature
    )
