"""Decoder for Integration Server's binary IData, stored as base64 in ``node.ndf`` (``IDataEncoded``).

The bytes are a 6-byte header and a stream of tokens. A token is one type byte and a size: one byte,
or four bytes (big-endian) when the type byte's high bit is set.

====  ==============================================================================
0x00  back-reference: the size is the 1-based number of an earlier token
0x02  null; as a key it ends a document
0x04  string: ``size`` UTF-16BE units
0x05  document: class name, then key/value pairs up to a null key
0x0A  array: component class name, then ``size`` elements
0x12  typed object: class name, then one value
====  ==============================================================================

Anything else, a size past the end, or a value that contains itself raises :class:`ArtifactParseError`.
"""

from __future__ import annotations

import base64
import binascii
from typing import Any

from app.core.exceptions import ArtifactParseError

_HEADER = 6
_WIDE = 0x80
_REFERENCE, _NULL, _STRING, _DOCUMENT, _ARRAY, _OBJECT = 0x00, 0x02, 0x04, 0x05, 0x0A, 0x12
_MAX_DEPTH = 200
_MAX_TOKENS = 1_000_000
_OPEN = object()


def decode_idata(text: str, *, source_file: str) -> Any:
    """Documents become dicts (the first of repeated keys wins), arrays lists, the rest str or None."""
    try:
        data = base64.b64decode("".join(text.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ArtifactParseError("Encoded definition is not base64", source_file=source_file) from exc
    return _Decoder(data, source_file).decode()


class _Decoder:
    def __init__(self, data: bytes, source_file: str) -> None:
        self.data = data
        self.at = _HEADER
        self.tokens: list[Any] = []
        self.source_file = source_file

    def fail(self, reason: str) -> ArtifactParseError:
        return ArtifactParseError(
            f"Encoded definition not readable at byte {self.at}: {reason}", source_file=self.source_file
        )

    def decode(self) -> Any:
        return self.value(0)

    def _head(self) -> tuple[int, int]:
        if self.at >= len(self.data):
            raise self.fail("unexpected end")
        kind = self.data[self.at]
        width = 4 if kind & _WIDE else 1
        size = self.data[self.at + 1 : self.at + 1 + width]
        if len(size) < width:
            raise self.fail("unexpected end")
        self.at += 1 + width
        return kind & ~_WIDE, int.from_bytes(size, "big")

    def value(self, depth: int) -> Any:
        if depth > _MAX_DEPTH or len(self.tokens) > _MAX_TOKENS:
            raise self.fail("nested too deeply or too large")
        kind, size = self._head()
        number = len(self.tokens)
        self.tokens.append(_OPEN)
        result: Any
        if kind == _NULL:
            result = None
        elif kind == _REFERENCE:
            if not 1 <= size <= number or self.tokens[size - 1] is _OPEN:
                raise self.fail(f"reference to token {size}, which is not complete")
            result = self.tokens[size - 1]
        elif kind == _STRING:
            end = self.at + size * 2
            if end > len(self.data):
                raise self.fail("text runs past the end")
            result = self.data[self.at : end].decode("utf-16-be", errors="replace")
            self.at = end
        elif kind == _DOCUMENT:
            result = {}
            self.value(depth + 1)  # class name
            while (key := self.value(depth + 1)) is not None:
                if not isinstance(key, str):
                    raise self.fail("a document key is not text")
                item = self.value(depth + 1)
                result.setdefault(key, item)
        elif kind == _ARRAY:
            self.value(depth + 1)  # component class name
            result = [self.value(depth + 1) for _ in range(size)]
        elif kind == _OBJECT:
            self.value(depth + 1)  # class name
            result = self.value(depth + 1)
        else:
            raise self.fail(f"unknown token type 0x{kind:02x}")
        self.tokens[number] = result
        return result
