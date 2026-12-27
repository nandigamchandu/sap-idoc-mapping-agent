"""Writes the binary IData the decoder reads, for synthetic flat file schemas."""

from __future__ import annotations

import base64
from typing import Any


class _Encoder:
    def __init__(self) -> None:
        self.data = bytearray(b"\x0b\x04\x00\x00\x00\x01")
        self.count = 0
        self.seen: dict[str, int] = {}

    def _token(self, kind: int, size: int = 0) -> None:
        self.count += 1
        if size > 255:
            self.data += bytes([kind | 0x80]) + size.to_bytes(4, "big")
        else:
            self.data += bytes([kind, size])

    def write(self, value: Any) -> None:
        if value is None:
            self._token(0x02)
        elif isinstance(value, str):
            if value in self.seen:
                self._token(0x00, self.seen[value])
                return
            self._token(0x04, len(value))
            self.seen[value] = self.count
            self.data += value.encode("utf-16-be")
        elif isinstance(value, dict):
            self._token(0x05)
            self.write("com.wm.data.ISMemDataImpl")
            for key, item in value.items():
                self.write(key)
                self.write(item)
            self.write(None)
        else:
            self._token(0x0A, len(value))
            self.write("com.wm.data.IData")
            for item in value:
                self.write(item)


def encode(value: Any) -> str:
    encoder = _Encoder()
    encoder.write(value)
    return base64.b64encode(bytes(encoder.data)).decode("ascii")


def schema_node(records: dict[str, list[dict[str, Any]]], identifier: dict[str, Any]) -> str:
    """``node.ndf`` of a flat file schema. Fields: name plus the keys of its extractor."""

    def usage(field: dict[str, Any]) -> dict[str, Any]:
        extractor = {k: v for k, v in field.items() if k != "name"}
        return {"Name": None, "ReferencedDefinition": field["name"], "NodeExtractor": extractor}

    nodes = [
        {
            "NodeUsage": {
                "Name": name,
                "MaxOccur": "-1",
                "NodeDefinition": {"NodeUsages": [usage(f) for f in fields]},
            }
        }
        for name, fields in records.items()
    ]
    text = encode({"RecordIdentifier": identifier, "DocumentStructure": {"Nodes": nodes}})
    return (
        '<Values version="2.0"><value name="node_type">Flat File Schema</value>'
        f'<value name="IDataEncoded">{text}</value></Values>'
    )
