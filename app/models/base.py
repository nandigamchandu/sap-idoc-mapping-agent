"""Shared Pydantic base configuration for domain models."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class DomainModel(BaseModel):
    """Base for all intermediate-representation models.

    * ``extra="forbid"``: unknown keys are rejected. This is the main guard against
      an LLM (or a buggy parser) smuggling unexpected attributes into the model.
    * ``validate_assignment``: invariants still hold after mutation (e.g. during review).
    * Strings are kept exactly as found. Real IS document types contain field names
      that differ only by trailing whitespace (e.g. a record ``'SKU '`` containing a
      field ``'SKU'``), so stripping would merge distinct fields.

    Fields that must never be coerced (names, identifiers) use ``StrictStr``; enums
    are accepted from their string values so JSON from the API and graph state
    round-trips cleanly.
    """

    model_config = ConfigDict(
        extra="forbid",
        validate_assignment=True,
        str_strip_whitespace=False,
        use_enum_values=False,
    )
