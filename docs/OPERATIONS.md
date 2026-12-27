# Operations

Setting up, configuring and running the generator, and handling its data.

## Setup

1. Install Python 3.11+ and [uv](https://docs.astral.sh/uv/). Then:
   ```bash
   uv sync
   cp .env.example .env
   ```
2. Put the reference workbook where `EXCEL_TEMPLATE_PATH` points (default `samples/reference_mapping.xlsx`). It's only ever read.
3. Choose an LLM provider. It's only used for optional transformation descriptions; set `LLM_INTERPRETATION_ENABLED=false` to run without one.
   - **Local (Ollama):** `ollama pull llama3.1`. The name must be exactly `llama3.1`; `llama3` is a different model.
   - **Team (Azure OpenAI):** set `LLM_PROVIDER=azure_openai` and `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_VERSION`, `AZURE_OPENAI_DEPLOYMENT` and `AZURE_OPENAI_API_KEY`. If any is missing, startup fails and names the missing ones.
4. Check:
   ```bash
   uv run uvicorn app.main:app
   curl localhost:8000/health/ready        # ready | degraded (no template) | not_ready
   curl localhost:8000/api/v1/llm/health   # LLM reachable, model installed, test generation ok
   ```

## Running

```bash
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

- **One process per `WORK_DIR`.** Analysis runs as background tasks inside the server
  process, and the one-run-per-job guard is in memory. Don't use `--workers > 1`, and
  don't let several instances share a work directory.
- **Restarts:**
  - paused reviews (`awaiting_review`) survive;
  - runs that were executing are marked `failed` with code `interrupted`; start them again with `POST /analyze`.
- **Timing (larger sample package, 191 files, 44 flows):**
  - extraction, validation and workbook: about 4 s (CLI, `--no-llm`);
  - each LLM description: about 5–7 s on Llama 3.1;
  - with the default `LLM_MAX_INTERPRETATIONS=60`, a job takes about 6 minutes the first time; answers are cached per job.

## Configuration reference

All settings are environment variables (or `.env`); [.env.example](../.env.example) lists them.

| Variable | Default | Description |
|---|---|---|
| `APP_ENV` | `local` | `local`, `dev`, `test`, `prod` |
| `LOG_LEVEL` / `LOG_FORMAT` | `INFO` / `console` | Use `LOG_FORMAT=json` for log shipping |
| `WORK_DIR` | `./var` | Jobs and `checkpoints.sqlite` |
| `MAX_UPLOAD_SIZE_MB` | `100` | All files of one upload together; rejected from `Content-Length` before the body is read |
| `MAX_UPLOAD_FILES` | `20` | ZIPs per upload |
| `MAX_EXTRACTED_SIZE_MB` / `MAX_ARCHIVE_ENTRIES` / `MAX_COMPRESSION_RATIO` | `500` / `20000` / `200` | Zip-bomb limits (size and entries across all ZIPs of an upload) |
| `MAX_PARSE_FILE_SIZE_MB` | `50` | Larger files are inventoried but not parsed |
| `JOB_RETENTION_HOURS` / `CLEANUP_INTERVAL_MINUTES` | `24` / `60` | Storage policy (below) |
| `LLM_PROVIDER` | `ollama` | `ollama` or `azure_openai` |
| `LLM_TEMPERATURE` / `LLM_TIMEOUT_SECONDS` | `0.0` / `120` | |
| `OLLAMA_MODEL` / `OLLAMA_BASE_URL` | `llama3.1` / `http://localhost:11434` | |
| `AZURE_OPENAI_*` | n/a | Endpoint, API version, deployment, key (held as secrets, never logged) |
| `LLM_INTERPRETATION_ENABLED` / `LLM_MAX_INTERPRETATIONS` | `true` / `60` | AI descriptions |
| `AUTO_VERIFY_MIN_CONFIDENCE` | `1.0` | |
| `REQUIRE_HUMAN_REVIEW` | `true` | `false` lets flagged rows through to the workbook as REQUIRES REVIEW |
| `EXCEL_TEMPLATE_PATH` | `samples/reference_mapping.xlsx` | |
| `EXCEL_PROFILE_PATH` | built-in profile | See below |
| `MAPPING_RULES_PATH` | built-in rules | See below |

## Adapting to another project

Two JSON files carry the project conventions; no code changes are needed.

- **Mapping rules** (`MAPPING_RULES_PATH`; start from [mapping_rules.example.json](mapping_rules.example.json)):
  - `translation_services`: service, object-name parameter, value parameter, output parameter, and the package holding the values. A call counts as a translation only if the object name is a constant.
  - `lookup_services`: e.g. `pub.string:lookupTable`.
  - `passthrough_services`: list builders whose output is their inputs reassembled.
  - `flat_file_system_fields`: IS flat-file bookkeeping fields, never reported as unmapped.
- **Workbook profile** (`EXCEL_PROFILE_PATH`; start from [workbook_profile.json](../app/templates/workbook_profile.json)):
  - `mapping_layout`: header rows, the prototype rows whose styles are reused, column letters, and the header text expected at those letters. A mismatch stops generation with `template_mismatch`.
  - `mapping_sheets`: template sheet → service (namespace suffix), the upstream services feeding the canonical, and an optional control section (e.g. `UDM Control`, listing upstream rows whose target contains `ApplicationArea`).
  - `record_sheets`: header/trailer sheet → service and record name (e.g. `TRNH`).
  - `translation`, `revisions`: sheet names and layout.
  - If no binding matches a package, one mapping sheet per mapping service is generated from `mapping_template_sheet`.

## Data handling and storage policy

Uploaded packages and generated documents are customer material.

- **Where data lives:**
  - per job, `WORK_DIR/jobs/<job_id>/`: `job.json`, `extracted/` (one sub-folder per ZIP when several were uploaded), `inventory.json`, `extraction.json`, `mappings.json`, `llm_interpretations.json`, `mapping_specification.xlsx`;
  - workflow state in `WORK_DIR/checkpoints.sqlite`.
- **Uploaded ZIPs** are deleted as soon as they're extracted.
- **Retention:** jobs older than `JOB_RETENTION_HOURS` are purged at startup and every `CLEANUP_INTERVAL_MINUTES`. Their files *and* workflow checkpoints are removed. Running jobs are skipped.
- **On demand:** `DELETE /api/v1/packages/{job_id}` removes everything for a job immediately.
- **Local LLM:** with Ollama, nothing leaves the machine. With Azure OpenAI, transformation expressions (not whole packages) are sent to your deployment.
- **Version control:** `var/`, `.env`, `samples/*.xlsx` and `samples/sample_packages/*` are git-ignored.
- **Logs** contain job IDs, request IDs, file paths and counts. They don't contain credentials (keys matching api_key, password, secret, token and similar are redacted) or package content.

## Security controls

| Threat | Control |
|---|---|
| Malicious ZIP | Path traversal, absolute paths, backslashes, symlinks, encrypted and duplicate (including case-only) entries are rejected; entry count, total size and compression ratio are limited, and actual bytes written are counted |
| XML attacks | No entity resolution, no DTD loading, no network; documents declaring entities are rejected |
| Large uploads | `Content-Length` checked before the body is read; streaming size limit as well |
| Path injection via job IDs | Job IDs are validated as 32-character hex before any filesystem access |
| Credential leakage | Secrets held as `SecretStr`; log redaction; no credentials in API responses |
| Error leakage | Unexpected errors return `{"error": "internal_error", "details": {"request_id": …}}` with no internals; the details are in the log under that request ID |

## Monitoring and troubleshooting

- **Correlation:** every response carries `X-Request-ID`, which you may also supply. All log lines for a request include it.
- **Job status and errors:** `GET /api/v1/mappings/{job_id}` returns `job.status`, `job.errors` and the per-stage `history`.

| Symptom | Likely cause / fix |
|---|---|
| `/api/v1/llm/health` → `model_available: false` | `ollama pull llama3.1` (the name must match `OLLAMA_MODEL`) |
| Interpretation summary shows `failed`, plus a "consecutive LLM failures" warning | LLM unreachable; analysis still completes without descriptions |
| Many rows "attributed … without a known signature (inferred)" | The called service is in a package that wasn't uploaded; add it to the ZIP, or declare it in the mapping rules |
| `template_mismatch` | The template's headers differ from the profile; update `mapping_layout.columns.expected_headers` |
| Excel status "Excel not generated: Excel template not found" | Set `EXCEL_TEMPLATE_PATH`; `/health/ready` reports `degraded` |
| Export returns 409 | The job isn't `completed`; finish the review with `"finalize": true` |
| Job `failed` with `interrupted` | The server restarted mid-run; `POST /analyze` again |
| Inventory shows `parse_failed` | Unknown construct in that file; the note says which element and line |

## Tests

```bash
uv run pytest                        # unit + e2e tests (synthetic data only)
uv run pytest -m e2e                 # end-to-end checks through the API and CLI
uv run pytest -m ollama              # live LLM check (skips if Ollama is unreachable)
```
