"""Explicit, configurable rules for recognising translation and lookup services.

These are project conventions, not facts derivable from a package: they are kept
as configuration so they can be reviewed and changed without touching code.
A call is classified as a *translation* only when the configured service is
invoked and its object-name parameter is a constant. Otherwise it stays a
generic transformation.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, StrictStr

from app.models.base import DomainModel

# Client service names live in this file, not in the code.
PROJECT_RULES = Path(__file__).resolve().parents[2] / "config" / "mapping_rules.json"


class TranslationServiceRule(DomainModel):
    service: StrictStr = Field(description="Fully qualified service, e.g. 'pkg:getXrefObjectDataValue'.")
    object_param: StrictStr = Field(description="Input naming the translation object (must be a constant).")
    value_param: StrictStr = Field(description="Input carrying the value to translate.")
    output_param: StrictStr = Field(description="Output carrying the translated value.")
    defined_in_package: StrictStr | None = Field(
        default=None, description="Package holding the translation data (for review notes)."
    )


class LookupServiceRule(DomainModel):
    service: StrictStr
    key_param: StrictStr
    table_param: StrictStr
    output_param: StrictStr


class SettingServiceRule(DomainModel):
    """Reads a configured value kept outside the package, such as a TMF setting."""

    service: StrictStr
    key_param: StrictStr = Field(description="Input naming the setting.")
    output_param: StrictStr
    label: StrictStr = Field(default="setting", description="What the workbook calls the value.")


class PassthroughServiceRule(DomainModel):
    """A service whose output is assembled from its inputs (e.g. list append).

    Field-level lineage is carried through it instead of treating the output as opaque.
    """

    service: StrictStr
    output_param: StrictStr
    input_params: list[StrictStr] = Field(
        default_factory=list, description="Inputs whose elements make up the output, in output order."
    )


class MappingRules(DomainModel):
    translation_services: list[TranslationServiceRule] = Field(default_factory=list)
    lookup_services: list[LookupServiceRule] = Field(default_factory=list)
    passthrough_services: list[PassthroughServiceRule] = Field(default_factory=list)
    setting_services: list[SettingServiceRule] = Field(default_factory=list)
    setting_values: dict[str, str] = Field(
        default_factory=dict, description="Known values of settings, shown beside their names."
    )
    # IS flat-file schema bookkeeping fields: populated by the FF schema, never by map steps.
    flat_file_system_fields: list[StrictStr] = Field(
        default_factory=lambda: ["@record-id", "@segment-id", "@area", "@position", "@record-count"]
    )

    def translation_rule(self, service: str) -> TranslationServiceRule | None:
        return next((r for r in self.translation_services if r.service == service), None)

    def lookup_rule(self, service: str) -> LookupServiceRule | None:
        return next((r for r in self.lookup_services if r.service == service), None)

    def setting_rule(self, service: str) -> SettingServiceRule | None:
        return next((r for r in self.setting_services if r.service == service), None)

    def declared_outputs(self) -> dict[str, frozenset[str]]:
        """Outputs these rules declare, used by lineage tracing for services outside the upload."""
        outputs: dict[str, frozenset[str]] = {}
        for rule in self.translation_services:
            outputs[rule.service] = frozenset({rule.output_param})
        for lookup in self.lookup_services:
            outputs[lookup.service] = frozenset({lookup.output_param})
        for setting in self.setting_services:
            outputs[setting.service] = frozenset({setting.output_param})
        return outputs


def default_mapping_rules() -> MappingRules:
    """The webMethods built-ins, plus the services of this installation from ``PROJECT_RULES``."""
    rules = _built_in_rules()
    if not PROJECT_RULES.is_file():
        return rules
    project = MappingRules.model_validate_json(PROJECT_RULES.read_text(encoding="utf-8"))
    return rules.model_copy(
        update={
            "translation_services": project.translation_services,
            "setting_services": project.setting_services,
            "setting_values": project.setting_values,
        }
    )


def _built_in_rules() -> MappingRules:
    return MappingRules(
        lookup_services=[
            LookupServiceRule(
                service="pub.string:lookupTable",
                key_param="key",
                table_param="lookupTable",
                output_param="value",
            )
        ],
        # WmPublic list builders. Documented semantics: toList = toList + fromList + fromItem.
        passthrough_services=[
            PassthroughServiceRule(
                service="pub.list:appendToDocumentList",
                output_param="toList",
                input_params=["toList", "fromList", "fromItem"],
            ),
            PassthroughServiceRule(
                service="pub.list:appendToStringList",
                output_param="toList",
                input_params=["toList", "fromList", "fromItem"],
            ),
        ],
    )


def load_mapping_rules(path: Path | None) -> MappingRules:
    """Rules from a JSON file (same shape as MappingRules), or the defaults when no path is given."""
    if path is None:
        return default_mapping_rules()
    return MappingRules.model_validate_json(path.read_text(encoding="utf-8"))
