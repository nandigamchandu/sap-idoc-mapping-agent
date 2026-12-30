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

## Running in a container

### Build the image

```bash
docker build -t sap-idoc-mapping-agent:0.2.0 .
```

Optional labels: `--build-arg SOURCE=https://<repository>` (and `VERSION`, `REVISION`, `CREATED`).
Values that change on every build (`CREATED`, `REVISION`) make Docker redo the later steps.

### Start the server

```bash
docker run -d --name mapping-agent -p 8000:8000 \
  --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges \
  -v mapping-data:/data --env-file .env \
  sap-idoc-mapping-agent:0.2.0
```

The image sets `WORK_DIR=/data`, `APP_ENV=prod` and `LOG_FORMAT=json`. Leave these out of `.env` (the
app's defaults are right outside Docker); a value in `.env` would replace the image's, and
`WORK_DIR=./var` points into the read-only part of the container. Docker's `--env-file` takes every
line literally: put comments on their own line, never after a value.

Then open <http://localhost:8000/docs>. With Ollama on this computer, set
`OLLAMA_BASE_URL=http://host.docker.internal:11434` in `.env` (inside the container, `localhost` is
the container itself).

### Everyday commands

| Task                       | Command                                                                                |
| -------------------------- | -------------------------------------------------------------------------------------- |
| Is it running and healthy? | `docker ps`                                                                            |
| Health check               | `curl localhost:8000/health/ready`                                                     |
| Logs (follow)              | `docker logs -f mapping-agent`                                                         |
| Stop                       | `docker stop mapping-agent`                                                            |
| Start again                | `docker start mapping-agent`                                                           |
| Remove the container       | `docker rm -f mapping-agent`                                                           |
| After a code change        | `docker build -t sap-idoc-mapping-agent:0.2.0 .`, remove the container, start it again |
| List images                | `docker image ls sap-idoc-mapping-agent`                                               |

Uploads and results stay in the `mapping-data` volume when the container is removed.
`docker volume rm mapping-data` deletes them for good.

### Generate a workbook with the CLI

```bash
docker run --rm -v "$PWD/Input:/in:ro" -v "$PWD/runs:/data/runs" \
  --env-file .env --entrypoint python sap-idoc-mapping-agent:0.2.0 \
  -m app.cli agent /in/<package>.zip --integration 1 --no-llm --out /data/runs
```

The workbook is written to `runs/<time>-<integration>/Mapping.xlsx` on this computer. Use `--list`
instead of `--integration 1` to see the integrations; leave out `--no-llm` to use the LLM.

### About the image

- Runs as user `10001`, one uvicorn process; `/data` (`WORK_DIR`) is the only writable folder.
- Secrets come from the runtime (`--env-file` or the orchestrator's secrets); none are in the image.
- Health check: `/health/ready`. Logs are JSON on stdout (`APP_ENV=prod`, `LOG_FORMAT=json`).

## Configuration reference

| Variable                                                                  | Default                                | Description                                                     |
| ------------------------------------------------------------------------- | -------------------------------------- | --------------------------------------------------------------- |
| `LLM_PROVIDER`                                                            | `ollama`                               | `ollama` or `azure_openai`                                      |
| `LLM_ALLOW_PACKAGE_DATA`                                                  | `false`                                | Must be `true` before package content goes to the LLM           |
| `LLM_TEMPERATURE` / `LLM_TIMEOUT_SECONDS`                                 | `0.0` / `120`                          | Leave the temperature blank if the model rejects it             |
| `AZURE_OPENAI_*`                                                          | n/a                                    | Endpoint, API version, deployment, key (a secret, never logged) |
| `OLLAMA_MODEL` / `OLLAMA_BASE_URL`                                        | `llama3.1` / `http://localhost:11434`  |                                                                 |
| `AGENT_TEMPLATE_PATH`                                                     | `templates/mapping_spec_template.xlsx` | Read only                                                       |
| `AGENT_MAX_STEPS` / `AGENT_MAX_TOKENS`                                    | by rows (40 to 300) / `1500000`        | Limits of one run                                               |
| `MAPPING_RULES_PATH`                                                      | built-in rules                         | See below                                                       |
| `WORK_DIR`                                                                | `./var`                                | Jobs of the web API                                             |
| `MAX_UPLOAD_SIZE_MB`                                                      | `100`                                  | All files of an upload together                                 |
| `MAX_EXTRACTED_SIZE_MB` / `MAX_ARCHIVE_ENTRIES` / `MAX_COMPRESSION_RATIO` | `500` / `20000` / `200`                | Zip-bomb limits, per ZIP                                        |
| `MAX_PARSE_FILE_SIZE_MB`                                                  | `50`                                   | Larger files are not parsed                                     |
| `JOB_RETENTION_HOURS` / `CLEANUP_INTERVAL_MINUTES`                        | `24` / `60`                            | Storage policy (below)                                          |
| `APP_ENV`, `LOG_LEVEL`, `LOG_FORMAT`                                      | `local`, `INFO`, `console`             | `LOG_FORMAT=json` for log shipping                              |

## Adapting to another project

The service names of your installation (translation and setting services) are in
[config/mapping_rules.json](../config/mapping_rules.json); edit that file for another project.
`MAPPING_RULES_PATH` replaces all rules, the built-in ones included, with another JSON file; start from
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

| Threat                     | Control                                                                                                                                                                                                                    |
| -------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Malicious ZIP              | Path traversal, absolute paths, backslashes, symlinks, encrypted and duplicate (including case-only) entries are rejected; entry count, total size and compression ratio are limited, and actual bytes written are counted |
| XML attacks                | No entity resolution, no DTD loading, no network; documents declaring entities are rejected                                                                                                                                |
| Large uploads              | `Content-Length` checked before the body is read; streaming size limit as well                                                                                                                                             |
| Path injection via job IDs | Job IDs are validated as 32-character hex before any filesystem access                                                                                                                                                     |
| Credential leakage         | Secrets held as `SecretStr`; log redaction; no credentials in API responses                                                                                                                                                |
| Error leakage              | Unexpected errors return `{"error": "internal_error", "details": {"request_id": …}}` with no internals; the details are in the log under that request ID                                                                   |

## Monitoring and troubleshooting

- **Correlation:** every response carries `X-Request-ID`, which you may also supply. All log lines for a request include it.
- **Run status:** `GET /api/v1/jobs/{job_id}/integrations/{n}` returns `status` and `message`; `transcript.json` in the run folder has every step.

| Symptom                         | Likely cause / fix                                                                  |
| ------------------------------- | ----------------------------------------------------------------------------------- |
| 403 `llm_approval_needed`       | Set `LLM_ALLOW_PACKAGE_DATA=true` once approved, or use `"use_llm": false`          |
| Run `failed`, "LLM call failed" | Check `/api/v1/llm/health`, the deployment name and the quota                       |
| Run `incomplete`                | A limit was reached; map again with `"resume": true` to keep the decisions          |
| Run `interrupted`               | The server stopped during the run; map again                                        |
| Many rows "missing dependency"  | The named services are in packages that weren't uploaded; add them and upload again |
| `template_mismatch`             | The template has no sheet with the expected headings in rows 3 and 4                |

## Tests

```bash
uv run pytest                        # unit + e2e tests (synthetic data only)
uv run pytest -m e2e                 # end-to-end checks through the API and CLI
uv run pytest -m ollama              # live LLM check (skips if Ollama is unreachable)
```

## Optional settings

| Variable            | Default | What it does                                                                                                |
| ------------------- | ------- | ----------------------------------------------------------------------------------------------------------- |
| `API_TOKEN`         | not set | When set, every `/api/v1/jobs` request needs the header `X-API-Key`. Set it before others can reach the API |
| `AGENT_MAX_MINUTES` | 60      | A run stops after this long; open rows go to review                                                         |
| `TMF_VALUES_PATH`   | not set | JSON of TMF settings, e.g. `{"IDOCType": "WMMBID01"}`; the workbook shows the values beside the names       |

A failed LLM call is tried three times before the run fails.
