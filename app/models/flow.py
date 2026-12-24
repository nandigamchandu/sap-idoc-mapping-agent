"""Intermediate representation of webMethods flow services (``flow.xml`` + ``node.ndf``).

Mirrors the flow vocabulary observed in real packages: FLOW, INVOKE, MAP (modes
STANDALONE / INPUT / OUTPUT / INVOKEINPUT / INVOKEOUTPUT), MAPCOPY, MAPSET,
MAPDELETE, MAPINVOKE, BRANCH, LOOP, SEQUENCE, EXIT. Every element carries its
source location (line number and XPath) for evidence.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, StrictStr

from app.models.base import DomainModel
from app.models.document import FieldDefinition


class SourceLocation(DomainModel):
    source_file: StrictStr
    line: int | None = None
    xpath: StrictStr


# --- map operations -----------------------------------------------------------------------------


class MapCopy(DomainModel):
    op: Literal["copy"] = "copy"
    from_path: StrictStr
    to_path: StrictStr
    disabled: bool = False
    location: SourceLocation


class MapSet(DomainModel):
    op: Literal["set"] = "set"
    field: StrictStr
    value: StrictStr | None = Field(default=None, description="String value, when the set value is a string.")
    structured_value: Any = Field(
        default=None, description="Non-string value (e.g. a lookup table), decoded."
    )
    variables: bool = Field(default=False, description="VARIABLES=true: %var% references are substituted.")
    overwrite: bool = True
    disabled: bool = False
    location: SourceLocation


class MapDelete(DomainModel):
    op: Literal["delete"] = "delete"
    field: StrictStr
    disabled: bool = False
    location: SourceLocation


class MapInvoke(DomainModel):
    """A transformer inside a MAP step."""

    op: Literal["invoke"] = "invoke"
    service: StrictStr
    input_ops: list[MapOperation] = Field(default_factory=list)
    output_ops: list[MapOperation] = Field(default_factory=list)
    disabled: bool = False
    location: SourceLocation


MapOperation = Annotated[MapCopy | MapSet | MapDelete | MapInvoke, Field(discriminator="op")]


class MapBlock(DomainModel):
    mode: StrictStr = Field(description="STANDALONE, INPUT, OUTPUT, INVOKEINPUT or INVOKEOUTPUT")
    operations: list[MapOperation] = Field(default_factory=list)


# --- steps --------------------------------------------------------------------------------------


class _StepBase(DomainModel):
    label: StrictStr | None = Field(
        default=None, description="NAME attribute (branch label for BRANCH children)."
    )
    comment: StrictStr | None = None
    disabled: bool = False
    location: SourceLocation


class MapStep(_StepBase):
    kind: Literal["map"] = "map"
    map: MapBlock


class InvokeStep(_StepBase):
    kind: Literal["invoke"] = "invoke"
    service: StrictStr
    input_map: MapBlock | None = None
    output_map: MapBlock | None = None


class BranchStep(_StepBase):
    kind: Literal["branch"] = "branch"
    switch: StrictStr | None = None
    label_expressions: bool = False
    children: list[FlowStep] = Field(default_factory=list)


class LoopStep(_StepBase):
    kind: Literal["loop"] = "loop"
    in_array: StrictStr | None = None
    out_array: StrictStr | None = None
    children: list[FlowStep] = Field(default_factory=list)


class SequenceStep(_StepBase):
    kind: Literal["sequence"] = "sequence"
    exit_on: StrictStr | None = None
    children: list[FlowStep] = Field(default_factory=list)


class ExitStep(_StepBase):
    kind: Literal["exit"] = "exit"
    exit_from: StrictStr | None = None
    signal: StrictStr | None = None
    failure_message: StrictStr | None = None


FlowStep = Annotated[
    MapStep | InvokeStep | BranchStep | LoopStep | SequenceStep | ExitStep, Field(discriminator="kind")
]


class ServiceSignature(DomainModel):
    inputs: list[FieldDefinition] = Field(default_factory=list)
    outputs: list[FieldDefinition] = Field(default_factory=list)


class FlowService(DomainModel):
    namespace: StrictStr
    package_name: StrictStr | None = None
    flow_file: StrictStr
    node_file: StrictStr | None = None
    description: StrictStr | None = Field(
        default=None, description="node_comment (may contain change history)."
    )
    signature: ServiceSignature = Field(default_factory=ServiceSignature)
    steps: list[FlowStep] = Field(default_factory=list)
    flow_version: StrictStr | None = None


for _model in (MapInvoke, BranchStep, LoopStep, SequenceStep):
    _model.model_rebuild()
