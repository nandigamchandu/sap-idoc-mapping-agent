# How packages are read

The agent ([AGENT.md](AGENT.md)) decides on top of what this code reads and traces.

## Principles

1. **Tracing first.** Source, rule and condition of a field come from the flow definitions, never from the LLM's knowledge.
2. **Evidence for everything.** Each rule cites the flow elements involved: file, line and snippet.
3. **Never invent.** Unknown values are reported. Unknown file constructs make parsing fail visibly.

## Path of an upload

```
ZIPs, XSDs -> safe extraction -> inventory -> parsers -> tracing per flow -> integrations
           -> rows source to target -> agent loop -> Mapping.xlsx
```

| Layer | Modules |
|---|---|
| Files | `parsers/zip_parser.py`, `inventory.py` |
| Integration Server formats | `parsers/is_values_parser.py`, `manifest_parser.py`, `document_type_parser.py`, `flow_parser.py`, `flow_path.py`, `message_parser.py`, `idata_decoder.py`, `flat_file_schema.py` |
| Other formats | `parsers/xml_parser.py`, `xsd_parser.py`, `json_parser.py`, `excel_parser.py` |
| Tracing | `parsers/flow_lineage.py`, `mapping_extractor.py`, `mapping_rules.py`, `logic_text.py`, `sap_idoc_parser.py`, `webmethods_parser.py` |
| Agent | `agent/*` |

## Webmethods package formats (as found in real exports)

- `manifest.v3`, `node.idf`, `node.ndf` and `java.frag` all use the IS **Values XML**
  serialization. It has six element types (`value`, `null`, `number`, `record`, `array`,
  `Values`). Keys may repeat; the first occurrence wins, as in IS, and later occurrences
  are kept.
- `node.ndf` roles:
  - `svc_type=flow` is a flow service and has a sibling `flow.xml`;
  - `svc_type=java` is a Java service;
  - a root `record` is a document type;
  - `node_type` also identifies triggers and Flat File Schemas. A Flat File Schema's definition is encoded (`parsers/idata_decoder.py`, `flat_file_schema.py`).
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

**Source to target** (`agent/rows.py`): a map writes a document that another flow reads (IDoc -> canonical -> MARC).
Each intermediate field in the target rule is replaced by the rule that fills it. Where that isn't possible, the
intermediate field stays and the row says why.

## Key decisions

| Decision | Why |
|---|---|
| Symbolic execution instead of listing MAPCOPY links | Real flows route values through temporaries and services; a link list would document the wrong source |
| Snapshot semantics in MAP steps | Matches IS behaviour; confirmed by real flows (DROP before COPY of the same variable) |
| Rules as JSON configuration | Service names are project conventions, not facts in the package |
| Code checks every decision | A model may guess; a guess without evidence must not reach the workbook |
| Results as files per run | Reviews survive restarts, and every step stays inspectable |
