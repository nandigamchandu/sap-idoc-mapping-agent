---
name: mapping-workflow
description: How to run a mapping from start to finish. Activate first; it unlocks analyze_rows, build_workbook and finish.
tools: analyze_rows, build_workbook, finish
---
1. Call `analyze_rows`. It lists the open rows: id, target field, the flow's candidate rule, and flags. Rows with one unconditional, fully traced rule, and fields no step touches, are already confirmed by code.
2. Activate `field-lineage` and `decision-rules`.
3. Trace up to 10 rows with one `trace_field` call, then decide them all in one `save_decisions` call. Repeat until no row is open.
4. If a trace is not enough, activate `flow-reading` and read the lines around the cited step.
5. If `missing_services` is not empty, activate `dependencies` and call `find_missing` once.
6. Call `build_workbook`, then `finish` with a short summary that names every missing package.

Handle rows of the same record together: they usually share one condition.
