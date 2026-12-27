"""``flow.xml`` → :class:`FlowService` step tree.

Only the element vocabulary observed in real packages is accepted. An unknown
element raises :class:`ArtifactParseError`, so new constructs show up as visible
parse failures rather than silently missing mappings.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from lxml import etree

from app.core.exceptions import ArtifactParseError
from app.models.flow import (
    BranchStep,
    ExitStep,
    FlowService,
    FlowStep,
    InvokeStep,
    LoopStep,
    MapBlock,
    MapCopy,
    MapDelete,
    MapInvoke,
    MapOperation,
    MapSet,
    MapStep,
    SequenceStep,
    ServiceSignature,
    SourceLocation,
)
from app.parsers.is_values_parser import decode_values_element
from app.parsers.xml_parser import DEFAULT_MAX_XML_BYTES, parse_xml_file

# Tags that carry no flow semantics.
_IGNORED = {"COMMENT", "MAPSOURCE", "MAPTARGET"}


class _FlowParser:
    def __init__(self, tree: etree._ElementTree, source_file: str) -> None:
        self.tree = tree
        self.source_file = source_file

    def loc(self, el: etree._Element) -> SourceLocation:
        return SourceLocation(source_file=self.source_file, line=el.sourceline, xpath=self.tree.getpath(el))

    def fail(self, el: etree._Element, message: str) -> ArtifactParseError:
        return ArtifactParseError(f"{message} (line {el.sourceline})", source_file=self.source_file)

    @staticmethod
    def comment(el: etree._Element) -> str | None:
        node = el.find("COMMENT")
        text = (node.text or "").strip() if node is not None else ""
        return text or None

    @staticmethod
    def disabled(el: etree._Element) -> bool:
        return bool(el.get("DISABLED") == "true")

    def common(self, el: etree._Element) -> dict[str, Any]:
        return {
            "label": el.get("NAME"),
            "comment": self.comment(el),
            "disabled": self.disabled(el),
            "location": self.loc(el),
        }

    # --- steps -------------------------------------------------------------------------

    def steps(self, parent: etree._Element) -> list[FlowStep]:
        result: list[FlowStep] = []
        for el in parent:
            if not isinstance(el.tag, str) or el.tag in _IGNORED:
                continue
            result.append(self.step(el))
        return result

    def step(self, el: etree._Element) -> FlowStep:
        tag = el.tag
        if tag == "MAP":
            return MapStep(map=self.map_block(el), **self.common(el))
        if tag == "INVOKE":
            input_map = output_map = None
            for child in el:
                if child.tag == "MAP":
                    mode = child.get("MODE")
                    if mode == "INPUT":
                        input_map = self.map_block(child)
                    elif mode == "OUTPUT":
                        output_map = self.map_block(child)
                    else:
                        raise self.fail(child, f"Unexpected MAP MODE={mode!r} inside INVOKE")
                elif isinstance(child.tag, str) and child.tag not in _IGNORED:
                    raise self.fail(child, f"Unexpected <{child.tag}> inside INVOKE")
            return InvokeStep(
                service=self.required(el, "SERVICE"),
                input_map=input_map,
                output_map=output_map,
                **self.common(el),
            )
        if tag == "BRANCH":
            return BranchStep(
                switch=el.get("SWITCH") or None,
                label_expressions=el.get("LABELEXPRESSIONS") == "true",
                children=self.steps(el),
                **self.common(el),
            )
        if tag == "LOOP":
            return LoopStep(
                in_array=el.get("IN-ARRAY") or None,
                out_array=el.get("OUT-ARRAY") or None,
                children=self.steps(el),
                **self.common(el),
            )
        if tag == "RETRY":  # REPEAT step: runs its children again on failure or success
            return SequenceStep(exit_on="FAILURE", children=self.steps(el), **self.common(el))
        if tag == "SEQUENCE":
            return SequenceStep(exit_on=el.get("EXIT-ON"), children=self.steps(el), **self.common(el))
        if tag == "EXIT":
            return ExitStep(
                exit_from=el.get("FROM"),
                signal=el.get("SIGNAL"),
                failure_message=el.get("FAILURE-MESSAGE") or None,
                **self.common(el),
            )
        raise self.fail(el, f"Unsupported flow element <{tag}>")

    @staticmethod
    def required(el: etree._Element, attr: str) -> str:
        value = el.get(attr)
        if not value:
            raise ArtifactParseError(f"<{el.tag}> without {attr} (line {el.sourceline})")
        return str(value)

    # --- map operations ----------------------------------------------------------------

    def map_block(self, el: etree._Element) -> MapBlock:
        ops: list[MapOperation] = []
        for child in el:
            if not isinstance(child.tag, str) or child.tag in _IGNORED:
                continue
            ops.append(self.operation(child))
        return MapBlock(mode=el.get("MODE") or "STANDALONE", operations=ops)

    def operation(self, el: etree._Element) -> MapOperation:
        tag = el.tag
        if tag == "MAPCOPY":
            return MapCopy(
                from_path=self.required(el, "FROM"),
                to_path=self.required(el, "TO"),
                disabled=self.disabled(el),
                location=self.loc(el),
            )
        if tag == "MAPDELETE":
            return MapDelete(
                field=self.required(el, "FIELD"), disabled=self.disabled(el), location=self.loc(el)
            )
        if tag == "MAPSET":
            value, structured = self.set_value(el)
            return MapSet(
                field=self.required(el, "FIELD"),
                value=value,
                structured_value=structured,
                variables=el.get("VARIABLES") == "true",
                overwrite=el.get("OVERWRITE") != "false",
                disabled=self.disabled(el),
                location=self.loc(el),
            )
        if tag == "MAPINVOKE":
            input_ops: list[MapOperation] = []
            output_ops: list[MapOperation] = []
            for child in el:
                if child.tag != "MAP":
                    if isinstance(child.tag, str) and child.tag not in _IGNORED:
                        raise self.fail(child, f"Unexpected <{child.tag}> inside MAPINVOKE")
                    continue
                block = self.map_block(child)
                if block.mode == "INVOKEINPUT":
                    input_ops = block.operations
                elif block.mode == "INVOKEOUTPUT":
                    output_ops = block.operations
                else:
                    raise self.fail(child, f"Unexpected MAP MODE={block.mode!r} inside MAPINVOKE")
            return MapInvoke(
                service=self.required(el, "SERVICE"),
                input_ops=input_ops,
                output_ops=output_ops,
                disabled=self.disabled(el),
                location=self.loc(el),
            )
        raise self.fail(el, f"Unsupported map operation <{tag}>")

    def set_value(self, el: etree._Element) -> tuple[str | None, Any]:
        data = el.find("DATA")
        values = data.find("Values") if data is not None else None
        if values is None:
            return None, None
        decoded = decode_values_element(values, source_file=self.source_file)
        raw = decoded.get("xml")
        if isinstance(raw, str):
            return raw, None
        return None, raw


def parse_flow_xml(
    path: Path,
    *,
    source_file: str,
    namespace: str,
    package_name: str | None = None,
    node_file: str | None = None,
    signature: ServiceSignature | None = None,
    description: str | None = None,
    max_bytes: int = DEFAULT_MAX_XML_BYTES,
) -> FlowService:
    tree = parse_xml_file(path, source_file=source_file, max_bytes=max_bytes)
    root = tree.getroot()
    if root.tag != "FLOW":
        raise ArtifactParseError(f"Expected <FLOW> root, found <{root.tag}>", source_file=source_file)
    parser = _FlowParser(tree, source_file)
    return FlowService(
        namespace=namespace,
        package_name=package_name,
        flow_file=source_file,
        node_file=node_file,
        description=description,
        signature=signature or ServiceSignature(),
        steps=parser.steps(root),
        flow_version=root.get("VERSION"),
    )


def iter_map_operations(steps: list[FlowStep]) -> Iterator[MapOperation]:
    """Every map operation in a step tree, including transformer inputs/outputs (disabled ones too)."""
    for step in steps:
        blocks: list[MapBlock] = []
        if isinstance(step, MapStep):
            blocks.append(step.map)
        elif isinstance(step, InvokeStep):
            blocks.extend(b for b in (step.input_map, step.output_map) if b is not None)
        for block in blocks:
            yield from _flatten_ops(block.operations)
        children = getattr(step, "children", None)
        if children:
            yield from iter_map_operations(children)


def _flatten_ops(ops: list[MapOperation]) -> Iterator[MapOperation]:
    for op in ops:
        yield op
        if isinstance(op, MapInvoke):
            yield from _flatten_ops(op.input_ops)
            yield from _flatten_ops(op.output_ops)
