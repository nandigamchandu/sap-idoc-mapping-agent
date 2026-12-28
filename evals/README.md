# Agent evals

Unit tests check that the code around the model works (guardrails, workbook). Evals check whether
the agent's **answers are right**: the agent maps an integration, and its workbook is graded field
by field against a mapping specification that people wrote and checked.

```bash
uv run python -m evals.run_evals --models rules                       # baseline, seconds
uv run python -m evals.run_evals --models rules,ollama:llama3.1       # + local LLM (slow)
uv run python -m evals.run_evals --models azure --trials 3            # LLM from .env, 3 runs each
uv run python -m evals.run_evals --regrade evals/results/<run>        # grade existing workbooks again
```

`--out` chooses the results folder (default `evals/results/<time>/`), `--only <case>` runs one
case, `--timeout` sets the seconds allowed per LLM reply (default 600). `rules` is the agent with
fixed rules instead of an LLM: every LLM should be compared with it.

## Cases

One JSON file per case in `evals/cases/` (ignored by Git: cases name customer files). Start from
[cases.example.json](cases.example.json):

| Key | Meaning |
|---|---|
| `inputs` | Package ZIPs (and XSDs) of the upload |
| `integration` | Number, id or name from `python -m app.cli agent <inputs> --list` |
| `expected.workbook`, `expected.sheet` | The checked specification and its sheet with one row per target field |
| `expected.layout` | 1-based columns: `field`, `position`, `rule`, `comment`, `idoc_segment`, `idoc_field`, `udm_field`; `data_starts_after` (text in column A where target fields start); `blank_rule_means` (default `unspecified`: not scored); `field_aliases` for typos in the workbook |
| `answer_key_corrections` | Where the expected workbook is wrong, with the evidence. Listed in every report until an analyst fixes the workbook |

## A case on the command line

Instead of writing a case file, give the ZIPs and the expected workbook directly:

```bash
uv run python -m evals.run_evals --models rules,ollama:llama3.1 \
  --inputs path/to/Package_A.zip path/to/Package_B.zip \
  --integration 4 \
  --expected path/to/Expected_Mapping.xlsx \
  --sheet "Sheet_With_The_Fields" \
  --save-case
```

- `--integration`: number, id or name, as `uv run python -m app.cli agent <zips> --list` shows.
- `--layout`: column layout of the expected sheet. `jhpz` (default) is the JHPZ working-session layout;
  for another layout give a JSON file with the same keys as `layout` in a case file.
- `--data-starts-after`: text in column A after which the field rows start (default `UDM Data`).
- `--name`: case name. Default: built from the workbook and sheet names.
- `--save-case`: also writes `evals/cases/<name>.json`, so later runs, `--only` and answer-key
  corrections can use it.

## How a field is graded

Both sides are put into the same categories: **not mapped**, **constant**, **generated** (date,
time, ids), **translation** (object name), **mapped** (from source fields). A field is right when
the category matches and, where the expected workbook gives them, the translation object, the
constant value and at least one IDoc source match. Positions are reported separately. Rows whose
expected rule can't be judged ("Ask the business", blank) are not scored.

The agent's decision (Review sheet) then says how a row counts:

| Verdict | Meaning |
|---|---|
| `correct` | Right, and accepted by the agent |
| `correct_flagged` | Right, but left for a person (missing dependency, needs review) |
| `wrong_flagged` | Wrong, but left for a person: caught |
| `wrong_accepted` | **Wrong and accepted**: goes out as if checked. The number to keep at 0 |
| `missing` | The agent's workbook has no row for the field |

## Report

`report.md` per run, plus `scores.json`, one CSV of graded rows per run and the workbooks.

| Measure | Question |
|---|---|
| Accuracy | How many fields are right? |
| Accepted right | Of what the agent accepted without a person, how much is right? |
| Wrong accepted | How many wrong rows would reach the reader unflagged? |
| Coverage | How much did the agent decide itself? |
| Steps, tokens, time | What does a run cost? |

Read the "Not right" table of each run, not only the scores: it shows whether a miss is the
model, a missing dependency package, or a mistake in the expected workbook.

An LLM is worth using when it raises coverage over `rules` without raising "wrong accepted".
LLM answers vary: use `--trials 3` or more before drawing conclusions.

## Limits

- An eval is only as good as its answer key. The expected workbook can be wrong; corrections are
  listed in the report and must be confirmed by an analyst.
- Two cases from one project are a small sample. Add a case for each specification an analyst
  checks.
- The grader reads the agent's template layout (`app/agent/workbook.py`).
