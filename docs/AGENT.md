# The mapping agent

The LLM decides every open target field of one integration. Code reads the package, offers tools,
checks each decision and writes the Excel.

```
uv run python -m app.cli agent <zips, folders, xsds> --list
uv run python -m app.cli agent <zips, folders, xsds> --integration 2
```

| Option | Meaning |
|---|---|
| `--list` | Show the integrations. Several in one upload: pick one by number, id or name |
| `--no-llm` | Fixed rules instead of an LLM: tests the setup and gives a baseline |
| `--review-all` | Also send rows that code can confirm by itself to the LLM |
| `--resume <run folder>` | Keep the checked decisions of an earlier run |
| `--template`, `--out` | Another Excel template, another folder for runs |

## Setup

In `.env`: `LLM_PROVIDER=azure_openai`, the four `AZURE_OPENAI_` values, and `LLM_ALLOW_PACKAGE_DATA=true`
once sending flow steps and field names to that model is approved. The model must support tool calling.
If it rejects the temperature setting, leave `LLM_TEMPERATURE=` blank.

## One run

1. Code opens the ZIPs (also ZIPs inside ZIPs), reads flows, triggers, document types and XSDs, and lists
   the integrations. A trigger's filter decides which publisher belongs to which subscriber.
2. Code builds one row per target field, with the rule traced from the source field.
3. The loop starts: the LLM picks a tool, code checks and runs it, the LLM sees the result and picks the next.
4. The LLM decides each open row: `accept_code`, `correct`, `not_mapped`, `missing_dependency` or `needs_review`.
5. `finish` ends the run once every exit rule holds.

| Skill | Unlocks |
|---|---|
| mapping-workflow | analyze_rows, build_workbook, finish |
| field-lineage | trace_field |
| decision-rules | save_decisions |
| flow-reading | read_flow |
| dependencies | find_missing |

## Guardrails (code, not the model)

- A tool works only after its skill is active, and a row can be decided only after it was traced.
- A correction must cite steps shown for that row. Fields, services and quoted values it names must appear there.
- `not_mapped` is refused when an active step writes the field. `missing_dependency` must name a service that is
  really missing.
- Three rejected decisions close a row as `needs_review`.
- Values that look like passwords, keys or tokens are masked. Package text that reads like instructions is announced
  as data.

## Exit rules

- **Finished (exit code 0):** every row decided, missing services checked, workbook built after the last decision,
  and the summary names every missing package that affects rows.
- **Incomplete (3):** step or token limit, the same refused call three times, or three replies without a tool call.
- **Failed (1):** the LLM could not be reached.
- **Pick or approval needed (2).**

An incomplete or failed run still writes the workbook; its open rows are marked for review.

## Output (`runs/<time>-<integration>/`)

- `Mapping.xlsx`: the template filled in, a "Header and Trailer" sheet where the integration has one, plus a Review sheet (decision, reason, notes, flow file and line per row)
  and the translation objects used
- `transcript.json`: every step the agent took; `decisions.json`; `run.json`: status, tokens, skills used

## Review by a person

Through the web API (see [README](../README.md#web-api)). `to_review` counts the rows that still need a person.

| Action | Effect |
|---|---|
| `approve` | The shown rule (or "not mapped") is right |
| `reject` | The rule is wrong; needs a `comment`. The row stays open for review |
| `correct` | Replaces the rule: `logic`, and optionally `condition` and `sources` |
| `not_mapped` | The field stays empty on purpose |

- A review is saved completely or not at all, and the workbook is written again at once. The Review sheet names the
  reviewer; `reviews.json` keeps every submitted review with its time.
- The model can't change what a person decided. A later run keeps those decisions as long as the traced rule is the same.
- The reviewer's name is what the caller sends; it isn't checked.

## Files (`app/agent/`)

| File | Job |
|---|---|
| `project.py`, `integrations.py`, `delivery.py` | Read the upload, list the integrations, find the header and trailer |
| `rows.py` | One row per target field with its traced rule |
| `runner.py`, `tools.py`, `model.py`, `skills/`, `skills_loader.py` | The loop, its tools, the LLM or fixed rules, the skills |
| `decisions.py`, `guards.py`, `grounding.py` | Allowed decisions and the checks on them |
| `review.py` | Decisions by a person |
| `workbook.py` | The Excel |
| `cli.py`, `jobs.py` | Command line; uploads and runs behind the web API |

## Flat files, headers and trailers

- Flat file schemas are decoded from `node.ndf`. They give the record identifier, fixed values, and the position,
  offset and length of each field. A fixed value in the schema wins over a value the flow sets, because the
  conversion writes it; the row is flagged when the two differ.
- When a scheduled service writes the file, its header and trailer records go to the sheet "Header and Trailer".
  The service is linked by the interface id that its scheduler and the main service share. Without a shared id the
  link is a guess from the same folder and staging service, and one row asks for confirmation.

## Not built yet

All of these can be added. They are limits of this version, not of webMethods or of the agent.

| Item | Today | What is needed |
|---|---|---|
| JMS triggers | Reported as a warning | A reader for JMS triggers and sends; a real package to test with |
| JDBC adapter services | Not read as sources or targets | A reader for the adapter settings (tables, columns); a real package to test with |
| Login for the web API | None; anyone who can reach the server can use it | The platform's login in front of it, or tokens |
| Java services | Named in a rule, code not read | The LLM can suggest a rule from the code; a person must review it |
