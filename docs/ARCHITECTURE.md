# Architecture

How the generator turns a webMethods package into a traceable mapping specification,
and why it is built this way.

## Principles

1. **Deterministic extraction first.** Every mapping comes from parsing and tracing the
   flow definitions. The LLM never finds, creates or changes a mapping.
2. **Evidence for everything.** Each mapping cites every flow element involved: file,
   line, XPath and a verbatim snippet.
3. **Never invent.** Unknown values are reported, flagged or marked REQUIRES REVIEW.
   Unknown file constructs make parsing fail visibly rather than being skipped.
4. **Humans decide.** Rows that can't be verified automatically go to a reviewer. AI text
   stays *unreviewed* until a person accepts it.

## Pipeline

```
                  ┌───────────────────────── LangGraph workflow (checkpointed in SQLite) ─────────────────────────┐
ZIP ─► upload ─►  │ zip_extraction → package_classification → artifact_parsing → structure_analysis               │
  (safe extract,  │   → mapping_extraction → mapping_interpretation → mapping_validation                          │
    inventory)    │   → [human_review ⟲ interrupt()] → excel_generation                                           │ ─► workbook
                  └─────────────────────────────────────────────── any failed stage → END ────────────────────────┘
```

| Layer | Modules | Notes |
|---|---|---|
| File processing | `parsers/zip_parser.py`, `parsers/inventory.py` | Safe extraction of one or more ZIPs per job (one folder each, shared limits); every file classified, nothing silently dropped |
| IS formats | `parsers/is_values_parser.py`, `manifest_parser.py`, `document_type_parser.py`, `flow_parser.py`, `flow_path.py` | Formats checked against real exports before parsers were written |
| Generic formats | `parsers/xml_parser.py`, `xsd_parser.py`, `json_parser.py`, `excel_parser.py` | XXE-safe XML; XSD / JSON Schema → document structures |
| Extraction | `parsers/flow_lineage.py`, `mapping_extractor.py`, `mapping_rules.py`, `sap_idoc_parser.py`, `webmethods_parser.py` | Symbolic execution → `FieldMapping`s with evidence |
| Agents | `agents/structure_analyzer.py`, `mapping_analyzer.py`, `transformation_analyzer.py`, `guardrails.py`, `validation_agent.py`, `review_handler.py` | Only `transformation_analyzer` uses an LLM; every LLM guardrail is in `guardrails.py` |
| Workflow | `graph/state.py`, `nodes.py`, `edges.py`, `workflow.py`, `services/mapping_service.py` | Typed state; background runs; resume after restart |
| Output | `excel/*`, `services/excel_service.py` | Template-driven; fidelity check |
| API | `api/*`, `main.py` | FastAPI, Pydantic request/response models |

## Webmethods package formats (as found in real exports)

- `manifest.v3`, `node.idf`, `node.ndf` and `java.frag` all use the IS **Values XML**
  serialization. It has six element types (`value`, `null`, `number`, `record`, `array`,
  `Values`). Keys may repeat; the first occurrence wins, as in IS, and later occurrences
  are kept.
- `node.ndf` roles:
  - `svc_type=flow` is a flow service and has a sibling `flow.xml`;
  - `svc_type=java` is a Java service;
  - a root `record` is a document type;
  - `node_type` also identifies triggers and Flat File Schemas. A Flat File Schema's definition is an encoded binary blob, which is not decoded.
- `flow.xml` vocabulary: FLOW, INVOKE, MAP (STANDALONE / INPUT / OUTPUT / INVOKEINPUT /
  INVOKEOUTPUT), MAPCOPY, MAPSET, MAPDELETE, MAPINVOKE, BRANCH, LOOP, SEQUENCE, EXIT.
  Any other element fails parsing visibly.
- Pipeline paths:
  - coded form `/name[i];type;dim[;docRef]`, where type is 1 string, 2 record, 3 object, 4 document reference;
  - plain form `/a/b` in switches and loops.
  - Names are kept exactly as stored: real document types contain `'SKU '` (a record) and `'SKU'` (a field).
- `*.bak` files are older revisions (most differ from the current file) and are excluded.
- A stored `node_nsName` can go stale when a node is copied or moved; the folder location is authoritative.

## Lineage tracing (`parsers/flow_lineage.py`)

Values rarely go straight from source to target: they pass through temporary variables
and service calls. The tracer symbolically executes each flow and records the full
**provenance** of every value written into a declared output:

| Construct | How it is traced |
|---|---|
| MAP step | Links and transformer inputs read the pipeline *as it was when the step started*; writes form the step's output |
| INVOKE | INPUT map → call (inputs captured) → OUTPUT map. An absent variable read later is attributed to the most recent call that declares it as an output: in-package signatures, documented WmPublic outputs ([data/wmpublic_outputs.json](../app/parsers/data/wmpublic_outputs.json)), or configured rules. With no signature it is *inferred* (flagged, confidence 0.7) |
| MAPINVOKE | A transformer call with its own input/output scope |
| BRANCH | Each child traced under its condition (`switch = 'label'`, `is null`, `not in (…)`, or label expressions). A missing `$default` adds a "no label matched" path. Values merge into a `Choice` |
| SEQUENCE EXIT-ON=SUCCESS | try/catch: later children run under "only if the preceding block failed" |
| LOOP | `for each …` context; indices are ignored when matching paths |
| Records | A record carries its individually set fields, so a segment built in a temporary record and appended to an IDoc list keeps field-level lineage |
| List builders | `appendToDocumentList` / `appendToStringList` pass lineage through, in documented order (toList, fromList, fromItem) |
| Disabled steps | Skipped and counted |
| Reads of the flow's own locals or outputs not yet set | `Unset`: nothing is mapped on that path |
| Reads of variables the flow never writes and doesn't declare | Caller's pipeline: flagged |

**Classification** (`mapping_extractor.py`):

| Type | Rule |
|---|---|
| direct | a source field passed through copies (or a `%var%`-only template) |
| constant | a literal value |
| translation | a configured translation service with a constant object name |
| lookup | a configured lookup service |
| transformation | any other service call or text template |
| conditional | a direct/constant value under a condition |
| unmapped | a field of the target document type that no step writes |

Confidence drops, with a note, for inferred outputs, undeclared inputs and reads after a
drop. Mapping IDs are a stable hash, so re-running extraction keeps the same IDs.

**End-to-end lineage** (`agents/mapping_analyzer.py`): service A writes a document-typed
variable that service B reads (e.g. IDoc → `SyncItemMaster` canonical → MARC). Rows are
joined field by field, and each joined row references both underlying mappings.

## LLM use and guardrails (`agents/guardrails.py`, used by `agents/transformation_analyzer.py`)

All rules limiting what the LLM may do or say are in one module, [agents/guardrails.py](../app/agents/guardrails.py), so they can be reviewed together.

- **Scope:** plain-English descriptions of `transformation` and `lookup` expressions only. Stored as `ai_description` with status `unreviewed`. The mapping is never changed.
- **Prompt:** the expression only (in [llm/prompts/](../app/llm/prompts/)), so one description applies to every row with that expression. The prompt version (a hash) is stored.
- **Output:** a JSON object validated by Pydantic, with one retry.
- **Grounding:** every field-like token the model writes (paths, identifiers, service names, quoted values) must appear verbatim in the expression. Otherwise the description is rejected and noted on the row.
- **Cost and robustness:**
  - each distinct expression is asked about once;
  - at most `LLM_MAX_INTERPRETATIONS` per job;
  - answers are cached per job;
  - calls stop after 3 consecutive failures;
  - an LLM outage never fails the workflow.
- **Providers:** `llm/provider_factory.py`. Switching between Ollama and Azure OpenAI is configuration only.

## Validation and review

`agents/validation_agent.py` sets each row's review status:

- **`auto_verified`** requires all of:
  - deterministic origin;
  - confidence ≥ threshold;
  - evidence files present in the inventory;
  - no other row writing the same target under the same condition.
- **`needs_review`** for everything else, with the reason as a note.
- **Human decisions are never overridden.**
- **Unmapped fields** are `needs_review` but don't pause the workflow by themselves.
- **Package-level issues** are reported: parse failures, missing dependency packages, translation objects without values, partial IDoc definitions.

`agents/review_handler.py` applies the decisions:

- Approve and reject record the reviewer, time and comment.
- Corrections set origin `human` and add evidence pointing to the review.
- Invalid corrections and unknown IDs are reported, not applied.

## Workflow state and persistence

- **State:** `graph/state.WorkflowState` holds compact typed results (classification, structure, summaries, validation report, review rounds, errors, stage history).
- **Artifacts on disk:** large artifacts live in the job folder (`extraction.json` is immutable; `mappings.json` evolves), which keeps checkpoints small.
- **Checkpoints** are stored in SQLite. The serializer has an explicit allow-list of the app's model types.
- **Human review** uses `interrupt()`. The paused state survives restarts; on resume the node re-runs from the top, so the code before `interrupt()` is side-effect free.
- **Background runs:** each analysis runs in the background (`services/mapping_service.py`) as graph thread `<job_id>:<run>`, one active run per job.

## Excel generation

- **Template:** opened read-only and saved to the job folder; it is never written.
- **Workbook profile** ([templates/workbook_profile.json](../app/templates/workbook_profile.json)):
  - binds template sheets to services by namespace suffix;
  - names the column letters, which are checked against the template's header text at generation time;
  - names the prototype rows whose styles are reused.
- **Mapping sheets:**
  - template header rows are kept; old data rows are cleared;
  - rows are written in target record order, with positions from document-type order;
  - IDoc and canonical columns come from end-to-end lineage, including IDoc fields referenced by the condition that chooses a value;
  - traceability columns are appended after the template's last column.
- **Header/trailer sheets:** fields of a named record traced wherever the flow builds it.
- **Translation sheet:** one block per object, styled from the template's first block.
- **Fidelity check:** `excel/fidelity.py` compares header values and styles, widths, hidden columns, header merges and freeze panes with the template. Any difference becomes a warning.

## Key decisions

| Decision | Why |
|---|---|
| Symbolic execution instead of listing MAPCOPY links | Real flows route values through temporaries and services; a link list would document the wrong source |
| Snapshot semantics in MAP steps | Matches IS behaviour; confirmed by real flows (DROP before COPY of the same variable) |
| Rules and profile as JSON configuration | Service names and sheet layouts are project conventions, not facts in the package |
| LLM limited to descriptions, with verbatim grounding | Field names and rules must be traceable; a small local model will hallucinate if allowed to |
| Positions from document-type order, flagged when ambiguous | Matches the reference wherever checked; the authoritative schema is often not uploaded |
| SQLite checkpoints + artifacts on disk | Reviews survive restarts; state stays small; intermediate results stay inspectable |
