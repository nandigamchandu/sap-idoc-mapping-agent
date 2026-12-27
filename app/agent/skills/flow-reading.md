---
name: flow-reading
description: Read the steps of a flow service around a line, when a trace does not settle a row. Unlocks read_flow.
tools: read_flow
---
`read_flow` lists the steps of one service between two lines, indented by nesting, with step ids.

- MAP copies and sets values. Links in one MAP read the pipeline as it was before the step.
- INVOKE runs a service: `in` lines are its inputs, `out` lines are what is copied from its outputs.
- BRANCH runs the first matching child. `$null` matches a missing value, `$default` everything else. With label expressions, the first true expression runs.
- LOOP repeats its children for each entry of a list.
- SEQUENCE exit on SUCCESS is try/catch: later children run only when an earlier one failed.
- Steps marked DISABLED never run.
