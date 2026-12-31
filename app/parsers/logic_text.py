"""Plain-English wording of a traced value (deterministic; used as the transformation logic).

Built-in services are worded by what they do; any other call names the service and its inputs,
so nothing is claimed about code that was not read.
"""

from __future__ import annotations

import re

from app.parsers.flow_lineage import (
    Call,
    CallOutput,
    Choice,
    Constant,
    Copied,
    Prov,
    Record,
    SourceRef,
    Structured,
    Template,
    Unresolved,
    Unset,
)
from app.parsers.mapping_rules import MappingRules

_MAX_DEPTH = 6
_MAX_TABLE_ROWS = 25
_INDEX = re.compile(r"\[\d*\]")


def plain_path(path: str) -> str:
    return "/".join(p.strip() for p in _INDEX.sub("", path).split("/"))


def describe(prov: Prov | None, rules: MappingRules, depth: int = 0) -> str:
    while isinstance(prov, Copied):
        prov = prov.inner
    if prov is None or isinstance(prov, Unset):
        return "no value"
    if depth > _MAX_DEPTH:
        return "…"
    if isinstance(prov, SourceRef):
        return plain_path(prov.path.short_display)
    if isinstance(prov, Constant):
        return f"'{prov.value}'"
    if isinstance(prov, Template):
        if len(prov.refs) == 1 and prov.text.strip() == f"%{prov.refs[0][0]}%":
            return describe(prov.refs[0][1], rules, depth)
        subs = "; ".join(f"%{name}% is {describe(p, rules, depth + 1)}" for name, p in prov.refs)
        return f"text '{prov.text}'" + (f" where {subs}" if subs else "")
    if isinstance(prov, Structured):
        return f"fixed structure {str(prov.value)[:200]}"
    if isinstance(prov, CallOutput):
        return _call(prov, rules, depth)
    if isinstance(prov, Choice):
        parts = []
        for condition, option in prov.options:
            text = describe(option, rules, depth + 1)
            if text != "no value":
                parts.append((text, condition))
        if len(parts) == 2 and parts[0][0] == parts[1][0] and _opposite(parts[0][1], parts[1][1]):
            return parts[0][0]
        return "; ".join(f"{text} when {condition}" for text, condition in parts) or "no value"
    if isinstance(prov, Record):
        if prov.base is None:
            return "record built field by field"
        return describe(prov.base, rules, depth + 1)
    if isinstance(prov, Unresolved):
        return f"origin not found ({prov.reason})"
    return "unknown"


def describe_tested(prov: Prov, rules: MappingRules) -> str:
    """A value a condition tests. For a service result, also name the data that went into it."""
    text = describe(prov, rules, depth=1)
    while isinstance(prov, Copied):
        prov = prov.inner
    if not isinstance(prov, CallOutput) or not text.startswith("output '"):
        return text
    inputs = []
    data = False
    for name, value in prov.call.inputs:
        values = _values(value)
        if values:
            data = data or any(not v.startswith("'") for v in values)
            shown = " or ".join(values)
            inputs.append(plain_path(name) if shown == plain_path(name) else f"{plain_path(name)} {shown}")
    if not data:
        return text  # fixed inputs only: the short form already names them
    output = plain_path(prov.output.display)
    return f"output '{output}' of service {prov.call.service} for {', '.join(inputs)}"


def _values(prov: Prov | None) -> list[str]:
    """The fields and fixed values a value can be, or nothing when it is something more involved."""
    while isinstance(prov, Copied):
        prov = prov.inner
    if isinstance(prov, SourceRef):
        return [plain_path(prov.path.short_display)]
    if isinstance(prov, Constant):
        return [f"'{prov.value}'"]
    if not isinstance(prov, Choice):
        return []
    found: list[str] = []
    for _, option in prov.options:
        if option is None or isinstance(option, Unset):
            continue
        values = _values(option)
        if not values:
            return []
        found += values
    return list(dict.fromkeys(found))


def _opposite(first: str, second: str) -> bool:
    """``x is null`` and ``x is not null``, in either order."""
    shorter, longer = sorted((first, second), key=len)
    return shorter.endswith(" is null") and longer == f"{shorter.removesuffix(' null')} not null"


def _call(prov: CallOutput, rules: MappingRules, depth: int) -> str:
    call = prov.call

    def arg(name: str) -> str:
        return describe(call.input(name), rules, depth + 1)

    def has(name: str) -> bool:
        return call.input(name) is not None

    translation = rules.translation_rule(call.service)
    if translation is not None and has(translation.object_param):
        return f"{arg(translation.value_param)} translated with object {arg(translation.object_param)}"
    setting = rules.setting_rule(call.service)
    if setting is not None and has(setting.key_param):
        key = arg(setting.key_param)
        value = rules.setting_values.get(key.strip("'"))
        return f"{setting.label} of setting {key}" + (f" ('{value}')" if value is not None else "")
    lookup = rules.lookup_rule(call.service)
    if lookup is not None:
        return f"{arg(lookup.key_param)} looked up in the inline table ({_table(call, lookup.table_param)})"

    name = call.service
    index = prov.output.segments[-1].index if prov.output.segments else None
    if name == "pub.string:tokenize":
        delim = arg("delim") if has("delim") else "the default delimiter"
        text = arg("inString")
        if index is None:
            return f"list of the pieces of {text}, split at {delim}"
        if index == 0:
            return f"{text} before the first {delim}"
        if index == 1:
            return f"{text} after the first {delim}, up to the next one"
        return f"piece {index + 1} of {text}, split at {delim} (empty when it has fewer pieces)"
    if name == "pub.string:replace":
        return f"{arg('inString')} with {arg('searchString')} replaced by {arg('replaceString')}"
    if name == "pub.string:substring":
        end = f" up to {arg('endIndex')}" if has("endIndex") else ""
        return f"characters of {arg('inString')} from position {arg('beginIndex')}{end} (first position is 0)"
    if name == "pub.string:concat":
        return f"{arg('inString1')} followed by {arg('inString2')}"
    if name == "pub.string:toUpper":
        return f"{arg('inString')} in upper case"
    if name == "pub.string:toLower":
        return f"{arg('inString')} in lower case"
    if name == "pub.string:trim":
        return f"{arg('inString')} without leading and trailing spaces"
    if name in ("pub.string:padLeft", "pub.string:padRight"):
        side = "left" if name.endswith("Left") else "right"
        return f"{arg('inString')} padded on the {side} with {arg('padString')} to length {arg('length')}"
    if name == "pub.string:numericFormat":
        return f"{arg('num')} formatted as a number with pattern {arg('pattern')}"
    if name == "pub.string:length":
        return f"length of {arg('inString')}"
    if name == "pub.date:getCurrentDateString":
        return f"current date/time in pattern {arg('pattern')}"
    if name == "pub.date:dateTimeFormat":
        return f"{arg('inString')} changed from pattern {arg('currentPattern')} to {arg('newPattern')}"
    if name == "pub.math:addInts":
        return f"{arg('num1')} + {arg('num2')}"
    if name == "pub.list:sizeOfList":
        return f"number of entries in {arg('fromList')}"

    # Inputs are shown for the call itself, not for the calls that feed it.
    shown = call.inputs[:6] if depth == 0 else ()
    inputs = ", ".join(_input(plain_path(n), describe(p, rules, depth + 1)) for n, p in shown)
    output = plain_path(prov.output.display)
    guess = " (output inferred)" if prov.inferred else ""
    if depth > 0:
        # A setting or cross-reference is recognised by its fixed inputs, such as a parameter name.
        fixed = [v for v in (describe(p, rules, depth + 1) for _, p in call.inputs) if v[:1] == "'"][:2]
        inputs = ", ".join(fixed)
        return f"output '{output}' of service {name}" + (f" for {inputs}" if inputs else "") + guess
    return f"output '{output}' of service {name}" + (f" with {inputs}" if inputs else "") + guess


def _input(name: str, value: str) -> str:
    return name if value in (name, "record built field by field") else f"{name} = {value}"


def _table(call: Call, param: str) -> str:
    table = call.input(param)
    while isinstance(table, Copied):
        table = table.inner
    rows = table.value if isinstance(table, Structured) and isinstance(table.value, list) else []
    pairs = []
    for row in rows:
        if isinstance(row, list) and len(row) >= 2:
            left, right = (_shorten(str(cell)) for cell in row[:2])
            pairs.append("any other value stays unchanged" if left == right else f"{left} gives {right}")
    if not pairs:
        return "entries not readable"
    more = f", and {len(pairs) - _MAX_TABLE_ROWS} more" if len(pairs) > _MAX_TABLE_ROWS else ""
    return ", ".join(pairs[:_MAX_TABLE_ROWS]) + more


def _shorten(cell: str) -> str:
    """``%pkg:Doc/a/b%`` -> ``b``; plain values keep their quotes."""
    match = re.fullmatch(r"%(.+)%", cell)
    return plain_path(match.group(1)).rsplit("/", 1)[-1] if match else f"'{cell}'"
