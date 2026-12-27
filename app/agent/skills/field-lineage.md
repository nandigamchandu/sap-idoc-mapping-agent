---
name: field-lineage
description: Trace where a target field's value comes from, across maps and publish/subscribe. Unlocks trace_field.
tools: trace_field
---
`trace_field` returns, per row: every candidate rule with its source fields, condition and notes, and the flow steps behind it. Each step has an id such as `mapItem:2947` (service and line). Cite these ids as evidence.

How to read a trace:
- Several candidates with different conditions are alternatives (branches). Together they are one rule: accept them together.
- `is null` / `is not null` pairs mean: use the translated value when there is one, otherwise the original.
- "written more than once under the same condition": the later step wins. The higher line number in the same service is the later step.
- "is not written by the source side" means the intermediate field has no writer in this upload. Do not invent an IDoc field for it.
- "(output inferred)" means the called service is not in the upload, so its output is assumed from the variable name.
- "a second variable also named" means webMethods stored two variables under one name. Treat it as a point for review unless the steps make the order clear.
- Disabled steps never run. They are listed only so that you do not cite them as a rule.
