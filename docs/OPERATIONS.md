# Operations

Setting up, configuring and running the generator, and handling its data.

## Setup

1. Install Python 3.11+ and [uv](https://docs.astral.sh/uv/), then `uv sync` and `cp .env.example .env`.
2. Choose an LLM in `.env`. It must support tool calling.
   - **Azure OpenAI:** `LLM_PROVIDER=azure_openai` and the four `AZURE_OPENAI_` values. Startup fails and names what is missing.
   - **Ollama:** `ollama pull llama3.1`. Runs locally; a small model decides less reliably.
3. Set `LLM_ALLOW_PACKAGE_DATA=true` once sending flow steps and field names to that LLM is approved.
4. Check: `curl localhost:8000/health/ready` and `curl localhost:8000/api/v1/llm/health` (sends no package data).

## Running the server

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

- **No login.** Only open it to other computers behind something that checks who is calling.
- **One process per `WORK_DIR`.** Runs work in threads of the server, and the guards against double runs are in memory.
- **Two runs at a time;** more wait as `queued`.
- **Restart:** uploads, results and reviews stay. A run that was working becomes `interrupted`; start it again.

## Configuration reference

| Variable | Default | Description |
|---|---|---|
| `LLM_PROVIDER` | `ollama` | `ollama` or `azure_openai` |
| `LLM_ALLOW_PACKAGE_DATA` | `false` | Must be `true` before package content goes to the LLM |
| `LLM_TEMPERATURE` / `LLM_TIMEOUT_SECONDS` | `0.0` / `120` | Leave the temperature blank if the model rejects it |
| `AZURE_OPENAI_*` | n/a | Endpoint, API version, deployment, key (a secret, never logged) |
| `OLLAMA_MODEL` / `OLLAMA_BASE_URL` | `llama3.1` / `http://localhost:11434` | |
| `AGENT_TEMPLATE_PATH` | `templates/mapping_spec_template.xlsx` | Read only |
| `AGENT_MAX_STEPS` / `AGENT_MAX_TOKENS` | by rows (40 to 300) / `1500000` | Limits of one run |
| `MAPPING_RULES_PATH` | built-in rules | See below |
| `WORK_DIR` | `./var` | Jobs of the web API |
| `MAX_UPLOAD_SIZE_MB` | `100` | All files of an upload together |
| `MAX_EXTRACTED_SIZE_MB` / `MAX_ARCHIVE_ENTRIES` / `MAX_COMPRESSION_RATIO` | `500` / `20000` / `200` | Zip-bomb limits, per ZIP |
| `MAX_PARSE_FILE_SIZE_MB` | `50` | Larger files are not parsed |
| `JOB_RETENTION_HOURS` / `CLEANUP_INTERVAL_MINUTES` | `24` / `60` | Storage policy (below) |
| `APP_ENV`, `LOG_LEVEL`, `LOG_FORMAT` | `local`, `INFO`, `console` | `LOG_FORMAT=json` for log shipping |

## Adapting to another project

`MAPPING_RULES_PATH` points to a JSON file with project conventions; start from
[mapping_rules.example.json](mapping_rules.example.json):

- `translation_services`: service, object-name, value and output parameters. A call counts as a translation only if the object name is a constant.
- `lookup_services`: e.g. `pub.string:lookupTable`.
- `passthrough_services`: list builders whose output is their inputs reassembled.
- `flat_file_system_fields`: flat-file bookkeeping fields, never reported as unmapped.

## Data handling and storage policy

Uploaded packages and generated documents are customer material.

- **Web API:** `WORK_DIR/jobs/<job_id>/` holds the uploaded files (`input/`), `job.json` and one folder per run. Extracted files are temporary and deleted after reading.
- **Command line:** `runs/` holds the results and is never cleaned automatically.
- **Retention:** jobs older than `JOB_RETENTION_HOURS` are deleted at startup and every `CLEANUP_INTERVAL_MINUTES`; working jobs are skipped. `DELETE /api/v1/jobs/{job_id}` deletes one at once.
- **LLM:** flow steps, field names, conditions and constants of the picked integration are sent, with values that look like secrets masked. With `use_llm: false` or `--no-llm` nothing is sent.
- **Version control:** `var/`, `runs/` and `.env` are git-ignored.
- **Logs** contain job IDs, request IDs and counts, not credentials or package content.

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
- **Run status:** `GET /api/v1/jobs/{job_id}/integrations/{n}` returns `status` and `message`; `transcript.json` in the run folder has every step.

| Symptom | Likely cause / fix |
|---|---|
| 403 `llm_approval_needed` | Set `LLM_ALLOW_PACKAGE_DATA=true` once approved, or use `"use_llm": false` |
| Run `failed`, "LLM call failed" | Check `/api/v1/llm/health`, the deployment name and the quota |
| Run `incomplete` | A limit was reached; map again with `"resume": true` to keep the decisions |
| Run `interrupted` | The server stopped during the run; map again |
| Many rows "missing dependency" | The named services are in packages that weren't uploaded; add them and upload again |
| `template_mismatch` | The template has no sheet with the expected headings in rows 3 and 4 |

## Tests

```bash
uv run pytest                        # unit + e2e tests (synthetic data only)
uv run pytest -m e2e                 # end-to-end checks through the API and CLI
uv run pytest -m ollama              # live LLM check (skips if Ollama is unreachable)
```

## Optional settings

| Variable | Default | What it does |
|---|---|---|
| `API_TOKEN` | not set | When set, every `/api/v1/jobs` request needs the header `X-API-Key`. Set it before others can reach the API |
| `AGENT_MAX_MINUTES` | 60 | A run stops after this long; open rows go to review |
| `TMF_VALUES_PATH` | not set | JSON of TMF settings, e.g. `{"IDOCType": "WMMBID01"}`; the workbook shows the values beside the names |

A failed LLM call is tried three times before the run fails.
