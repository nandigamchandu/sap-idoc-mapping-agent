# SAP IDoc / webMethods Mapping Documentation Generator

Reads an exported webMethods Integration Server package and produces the SAP
integration **mapping specification** as an Excel workbook, laid out like your
reference workbook. Every row records where it came from: the flow file, the line,
and the flow step.

- **Deterministic first.** Mappings are traced from the flow definitions (`flow.xml`,
  `node.ndf`). The tracing follows temporary variables, service calls, transformers,
  branches and loops. No AI is involved in finding mappings.
- **AI only explains.** A local LLM (Ollama · Llama 3.1, or Azure OpenAI) may add a
  plain-English description to complex transformations. It never creates or changes a
  mapping, its text must match the evidence, and it stays marked *unreviewed* until a
  person accepts it.
- **Humans decide what's uncertain.** Rows that can't be verified automatically pause
  the workflow for review (approve / reject / correct). Anything the package can't tell
  us is marked **REQUIRES REVIEW**, never invented.

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (how and why) ·
[docs/OPERATIONS.md](docs/OPERATIONS.md) (setup, configuration, data handling, troubleshooting).

---

## Quick start

Prerequisites: Python 3.11+, [uv](https://docs.astral.sh/uv/), and, for AI
descriptions, [Ollama](https://ollama.com).

```bash
uv sync                                   # install dependencies
cp .env.example .env                      # adjust if needed
ollama pull llama3.1                      # optional: AI descriptions
# put your reference workbook at samples/reference_mapping.xlsx (or set EXCEL_TEMPLATE_PATH)

uv run uvicorn app.main:app               # http://localhost:8000/docs
```

There are two ways to use it:

| | When | Command |
|---|---|---|
| **API + review** | Team use; flagged rows reviewed by an analyst | `uv run uvicorn app.main:app` |
| **CLI** | Batch or offline; flagged rows left as REQUIRES REVIEW in the workbook | `uv run python -m app.cli generate <package>.zip [<more>.zip …] --out spec.xlsx` |

---

## Using the API

```bash
API=http://localhost:8000

# 1. Upload one or more package exports (ZIP). Returns a job_id and a file inventory summary.
curl -F "files=@MyPackage.zip" $API/api/v1/packages/upload
#    Several ZIPs are analysed together as one job, e.g. a package plus the packages it depends on:
curl -F "files=@MyPackage.zip" -F "files=@MyTranslations.zip" -F "files=@MyDocTypes.zip" $API/api/v1/packages/upload
JOB=<job_id>

# 2. Start the analysis (runs in the background)
curl -X POST $API/api/v1/mappings/analyze/$JOB

# 3. Poll until status is awaiting_review or completed
curl "$API/api/v1/mappings/$JOB?limit=1"

# 4. Review queue: mappings that need a person
curl "$API/api/v1/mappings/$JOB?review_status=needs_review"

# 5. Submit decisions; "finalize": true continues to the workbook
curl -X POST $API/api/v1/mappings/$JOB/review -H 'content-type: application/json' -d '{
  "reviewer": "jane.doe",
  "finalize": true,
  "decisions": [
    {"mapping_id": "7803fd9592c2d132", "action": "approve", "comment": "checked in flow"},
    {"mapping_id": "a91d2567ae5526c2", "action": "reject"},
    {"mapping_id": "6ad2845bd6ba3176", "action": "correct",
     "correction": {"mapping_type": "constant", "constant_value": "N"}, "comment": "per spec v3"}
  ]}'

# 6. Download the workbook
curl -OJ $API/api/v1/mappings/$JOB/export

# 7. Delete everything stored for the job (otherwise removed after JOB_RETENTION_HOURS)
curl -X DELETE $API/api/v1/packages/$JOB
```

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/packages/upload` | Validate, safely extract and inventory one or more package ZIPs (form field `files`, repeatable; `file` also accepted) as one job |
| `GET /api/v1/packages/{job_id}/inventory` | Every file, its kind, and whether it was parsed (filter: `kind`, `support_status`) |
| `DELETE /api/v1/packages/{job_id}` | Remove a job's files, analysis, workbook and workflow state |
| `POST /api/v1/mappings/analyze/{job_id}` | Start or restart the analysis workflow |
| `GET /api/v1/mappings/{job_id}` | Status, stage summaries, validation issues, mappings (filters: `review_status`, `mapping_type`, `service`, `include_unmapped`, `include_chains`, paging) |
| `POST /api/v1/mappings/{job_id}/review` | Approve / reject / correct; `finalize` to produce the workbook |
| `GET /api/v1/mappings/{job_id}/export` | Download the mapping specification (.xlsx) |
| `GET /health` · `/health/ready` · `/api/v1/llm/health` | Liveness · readiness · LLM connectivity |

Full schemas are in the interactive docs at `/docs`.

### Reviewing

| Review status | Meaning |
|---|---|
| `auto_verified` | Extracted deterministically, full confidence, evidence present, no conflicting writes |
| `needs_review` | The reason is in the row's `notes`. Typical reasons: output of a service whose package wasn't uploaded, a field written twice under the same condition, a value from the caller's pipeline |
| `approved` / `rejected` | Decided by a reviewer (name, time and comment are recorded) |

- **Corrections** mark the row as human-authored and add evidence pointing to the review.
- **Rejected rows** are left out of the workbook and the end-to-end lineage.
- **Rounds:** you can submit several review rounds. The workflow waits until you finalize or nothing is pending.
- **Restarts:** a paused review survives a server restart.

### What the workbook contains

The workbook follows the reference template's sheets, headings, column order, widths,
hidden columns and formatting:

- **Revisions:** this document's history (the generation run and each review round).
- **Mapping sheets** (e.g. `HCS_ItemMaster_to_MARC`): one row per target field in record order, with its position.
  - IDoc segment/field → canonical (UDM) field → target field, from end-to-end lineage.
  - The rule in the workbook's own wording (`Hard Code to "N"`, `Use translation object "UOM"`, `No Mapping`, conditions).
- **MARC Header / Trailer:** header and trailer record fields with their values.
- **Translation objects:** every translation object referenced, plus inline lookup tables with their entries.
- **Traceability columns** (after the template's last column): mapping type, review status, confidence, notes, evidence, mapping ID.

Values the package doesn't contain are marked **REQUIRES REVIEW** rather than filled in:
business data-element names, field types and lengths, header/trailer positions, and
translation values from packages that weren't uploaded.

---

## CLI

```bash
# Package -> workbook (+ analysis JSON), no server, no review pause
uv run python -m app.cli generate MyPackage.zip --out var/exports/spec.xlsx --json var/exports/analysis.json
uv run python -m app.cli generate MyPackage.zip --out spec.xlsx --no-llm     # deterministic only
uv run python -m app.cli generate MyPackage.zip MyDependency.zip --out spec.xlsx   # several packages, one job

# Deterministic extraction only, as JSON
uv run python -m app.cli extract MyPackage.zip --out var/analysis.json
```

---

## Configuration

Settings come from environment variables or `.env`; see [.env.example](.env.example).
The main ones:

| Variable | Default | |
|---|---|---|
| `LLM_PROVIDER` | `ollama` | `ollama` or `azure_openai` (then set `AZURE_OPENAI_ENDPOINT`, `_API_VERSION`, `_DEPLOYMENT`, `_API_KEY`) |
| `OLLAMA_MODEL` / `OLLAMA_BASE_URL` | `llama3.1` / `http://localhost:11434` | |
| `LLM_INTERPRETATION_ENABLED` | `true` | AI descriptions on/off |
| `LLM_MAX_INTERPRETATIONS` | `60` | Distinct expressions sent to the LLM per job (about 5–7 s each on Llama 3.1) |
| `REQUIRE_HUMAN_REVIEW` | `true` | Pause when mappings are flagged |
| `AUTO_VERIFY_MIN_CONFIDENCE` | `1.0` | Threshold for `auto_verified` |
| `EXCEL_TEMPLATE_PATH` | `samples/reference_mapping.xlsx` | The reference workbook (read only, never modified) |
| `EXCEL_PROFILE_PATH` | built-in | Which template sheet is filled from which service; see [workbook_profile.json](app/templates/workbook_profile.json) |
| `MAPPING_RULES_PATH` | built-in | Translation / lookup / list services to recognise; see [docs/mapping_rules.example.json](docs/mapping_rules.example.json) |
| `WORK_DIR` | `./var` | Job storage and workflow checkpoints |
| `JOB_RETENTION_HOURS` | `24` | Jobs are deleted after this time |
| `MAX_UPLOAD_SIZE_MB` | `100` | All files of one upload together. Plus archive-safety limits; see OPERATIONS |
| `MAX_UPLOAD_FILES` | `20` | ZIPs per upload |

To adapt to another project, edit the workbook profile and the mapping rules (both
JSON); no code changes are needed. See [docs/OPERATIONS.md](docs/OPERATIONS.md#adapting-to-another-project).

---

## Development

```bash
uv run pytest                      # all tests
uv run pytest -m ollama            # live check against a local Ollama (skips if unreachable)
uv run pytest --cov=app            # coverage (≈78%)
uv run ruff check app tests && uv run ruff format --check app tests
uv run mypy app                    # strict
```

The tests use synthetic data only; they never read the customer sample packages or the
reference workbook. Excel generation, structure analysis and the review workflow currently
have limited automated coverage.

```
app/
  api/         FastAPI routes, schemas, middleware (request IDs, upload limits)
  parsers/     ZIP safety, inventory, IS formats, flow parsing, lineage tracing, extraction
  agents/      structure analysis, lineage join, LLM descriptions, LLM guardrails (guardrails.py), validation, review
  graph/       LangGraph state, nodes, routing, workflow
  excel/       workbook profile, sheet writers, template fidelity check
  services/    upload/jobs, workflow runner, artifacts, Excel export, cleanup
  llm/         provider factory (Ollama / Azure OpenAI) and prompts
  models/      Pydantic models for every stage
```

## Known limitations

- **Missing dependency packages.** Translation values, canonical document types, IDoc definitions (field types and lengths) and flat file schemas often live in packages the upload depends on. Upload those packages too, as extra ZIPs in the same upload (or in the same ZIP), to fill the gaps.
- **Same service in several uploaded packages.** The workbook profile names services by namespace suffix. If two uploaded packages both contain a match, the first in alphabetical order is used and the workbook status says so; use the full namespace in the profile to choose.
- **Lineage stays within one service.** A value set by a *calling* service (for example a plant code translated before a map is invoked) shows as an input of the map.
- **Flat File Schema definitions** are stored by Integration Server as an encoded binary blob and aren't decoded. Field positions are taken from document-type field order and flagged where ambiguous.
- **Single process.** Run one server process per work directory (see OPERATIONS).
