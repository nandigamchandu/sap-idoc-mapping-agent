"""webMethods pipeline path parsing.

Two encodings occur in real ``flow.xml`` files:

* coded (MAPCOPY/MAPSET/MAPDELETE): ``/name[idx];type;dim[;docRef]/...``, e.g.
  ``/MU007_Canonicals_v1.v9.SyncItemMaster:SyncItemMaster;4;0;MU007_...:SyncItemMaster/DataArea;2;0/ItemMaster[0];2;1``
  where type is 1=string, 2=record, 3=object (or ``3.<n>`` object subtype), 4=document reference,
  and dim is 0=scalar, 1=list, 2=table.
* ``name(n)`` (the n-th variable called ``name``) is read as ``name``;
* plain (BRANCH SWITCH, LOOP IN-ARRAY, ``%var%`` references): ``/a/b[0]/c``.

Segment names are kept verbatim (including trailing spaces, which occur in real
document types). Namespaced roots such as ``pkg.folder:Doc`` contain no ``/``, so
splitting on ``/`` is safe.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_CODED = re.compile(
    r"^(?P<name>.*?)(?:\[(?P<idx>\d+)\])?;(?P<type>\d+(?:\.\d+)?);(?P<dim>\d+)(?:;(?P<ref>.*))?$"
)
_PLAIN = re.compile(r"^(?P<name>.*?)(?:\[(?P<idx>\d+)\])?$")
# Designer writes the n-th pipeline variable of the same name as ``name(n)``.
_SAME_NAME = re.compile(r"(?<=\w)\(\d+\)$")
_TEMPLATE_REF = re.compile(r"%([^%]+)%")

TYPE_NAMES = {"1": "string", "2": "record", "3": "object", "4": "recref"}


@dataclass(frozen=True)
class PathSegment:
    name: str
    index: int | None = None
    type_code: str | None = None
    dim: int | None = None
    doc_ref: str | None = None

    @property
    def is_list(self) -> bool:
        return (self.dim or 0) > 0 or self.index is not None

    @property
    def type_name(self) -> str | None:
        if self.type_code is None:
            return None
        return TYPE_NAMES.get(self.type_code.split(".")[0], self.type_code)


@dataclass(frozen=True)
class PipelinePath:
    """A parsed pipeline path. ``key`` ignores indices so loop/indexed references match."""

    raw: str
    segments: tuple[PathSegment, ...]

    @property
    def key(self) -> tuple[str, ...]:
        return tuple(s.name for s in self.segments)

    @property
    def root(self) -> str:
        return self.segments[0].name if self.segments else ""

    @staticmethod
    def _render(segments: tuple[PathSegment, ...]) -> str:
        """Explicit indices are kept (``valueList[1]``); other lists are marked ``[]``."""
        return "/".join(
            s.name + (f"[{s.index}]" if s.index is not None else "[]" if s.is_list else "") for s in segments
        )

    @property
    def display(self) -> str:
        """Readable form, e.g. ``Doc/Items[]/ID`` or ``valueList[1]``."""
        return self._render(self.segments)

    @property
    def display_below_root(self) -> str:
        return self._render(self.segments[1:])

    @property
    def root_is_document(self) -> bool:
        """IS names document-typed pipeline variables after the type, e.g. ``pkg.folder:Doc``."""
        return ":" in self.root

    @property
    def short_display(self) -> str:
        """Drops a document-type root (as the mapping workbook does); keeps plain variable roots."""
        if self.root_is_document and len(self.segments) > 1:
            return self.display_below_root
        return self.display

    def child(self, suffix: tuple[PathSegment, ...]) -> PipelinePath:
        raw = self.raw + "".join("/" + s.name for s in suffix)
        return PipelinePath(raw=raw, segments=self.segments + suffix)

    def startswith(self, other: PipelinePath) -> bool:
        return self.key[: len(other.key)] == other.key


def parse_path(raw: str) -> PipelinePath:
    """Parse a coded or plain pipeline path. Empty input yields an empty path."""
    text = raw[1:] if raw.startswith("/") else raw
    if not text:
        return PipelinePath(raw=raw, segments=())
    segments = []
    for part in text.split("/"):
        coded = _CODED.match(part)
        if coded:
            segments.append(
                PathSegment(
                    name=_SAME_NAME.sub("", coded["name"]),
                    index=int(coded["idx"]) if coded["idx"] is not None else None,
                    type_code=coded["type"],
                    dim=int(coded["dim"]),
                    doc_ref=coded["ref"] or None,
                )
            )
            continue
        plain = _PLAIN.match(part)
        assert plain is not None  # the plain pattern matches any string
        segments.append(
            PathSegment(name=plain["name"], index=int(plain["idx"]) if plain["idx"] is not None else None)
        )
    return PipelinePath(raw=raw, segments=tuple(segments))


def template_references(text: str) -> list[str]:
    """``%var%`` references in a VARIABLES=true value or a label expression, in order, de-duplicated."""
    seen: list[str] = []
    for ref in _TEMPLATE_REF.findall(text):
        if ref not in seen:
            seen.append(ref)
    return seen
