# webMethods mapping agent

Reads exported webMethods Integration Server packages and writes the source-to-target **mapping specification** of one
integration as an Excel workbook.

- **An LLM decides, code checks.** Code traces every target field through the flows. The LLM works in a loop with
  skills and tools, decides each open row, and code refuses decisions without evidence.
- **Nothing is invented.** Each row names the flow file and line it comes from. What the upload doesn't contain is
  reported as missing.
- **People have the last word.** Their decisions are kept in later runs.

More detail: [docs/AGENT.md](docs/AGENT.md) (how the agent works) · [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
(how flows are read) · [docs/OPERATIONS.md](docs/OPERATIONS.md) (configuration, data handling, troubleshooting) ·
[docs/WINDOWS.md](docs/WINDOWS.md).

## Quick start

> **Windows:** `windows\setup.bat`, then `windows\agent.bat` or `windows\start-server.bat`.

Needs Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env        # LLM settings; not needed with --no-llm

uv run python -m app.cli agent MyPackage.zip Target.xsd --list
uv run python -m app.cli agent MyPackage.zip Target.xsd --integration 2            # with the LLM
uv run python -m app.cli agent MyPackage.zip Target.xsd --integration 2 --no-llm   # fixed rules, for testing
```

The result is in `runs/<time>-<integration>/Mapping.xlsx`. The LLM is used only when `LLM_ALLOW_PACKAGE_DATA=true`.

`uv run python -m app.cli extract MyPackage.zip --out analysis.json` writes only what the flows say, as JSON.

## Web API

`uv run uvicorn app.main:app` starts it; every call can be tried at <http://localhost:8000/docs>.

```bash
API=http://localhost:8000/api/v1/jobs

# 1. Upload ZIPs and XSDs. The answer has the job_id and the numbered integrations.
curl -F "files=@MyPackage.zip" -F "files=@Target.xsd" $API
JOB=<job_id>; RUN=$API/$JOB/integrations/2

# 2. Map integration 2 ("use_llm": false for fixed rules), then poll until it ends
curl -X POST $RUN/map -H 'content-type: application/json' -d '{"use_llm": true}'
curl $RUN

# 3. Rows that need a person, and the review
curl "$RUN/rows?outcome=needs_review&outcome=missing_dependency"
curl -X POST $RUN/review -H 'content-type: application/json' -d '{
  "reviewer": "jane.doe",
  "decisions": [
    {"row": "r12", "action": "approve"},
    {"row": "r13", "action": "correct", "logic": "Constant N", "comment": "per spec v3"}
  ]}'

# 4. Download the workbook, delete the job
curl -OJ $RUN/workbook
curl -X DELETE $API/$JOB
```

| Endpoint (below `/api/v1/jobs`) | Purpose |
|---|---|
| `POST /` | Upload; lists the integrations |
| `GET /{job_id}` · `DELETE /{job_id}` | The upload and its runs · delete everything |
| `POST /{job_id}/integrations/{n}/map` | Start a run (`use_llm`, `review_all`, `resume`) |
| `GET /{job_id}/integrations/{n}` | `queued`, `running`, `finished`, `incomplete`, `failed` or `interrupted` |
| `GET /{job_id}/integrations/{n}/rows` | Rows with rule, decision, notes and evidence (filter `outcome`, paging) |
| `POST /{job_id}/integrations/{n}/review` | Approve, reject, correct, or mark as not mapped |
| `GET /{job_id}/integrations/{n}/workbook` | Download the Excel |

Also `GET /health`, `/health/ready` and `/api/v1/llm/health`. The API has no login of its own.

## Development

```bash
uv run pytest                      # synthetic data only
uv run ruff check app tests && uv run ruff format --check app tests
uv run mypy app
```

```
app/
  agent/       the agent: rows, loop, tools, skills, guardrails, review, workbook, jobs
  parsers/     ZIP safety, webMethods formats, flow tracing, XSD
  api/         web API routes and middleware
  llm/         Azure OpenAI and Ollama
  models/      data models of the parsers
  core/        errors, files, logging
```

## Evals

`uv run python -m evals.run_evals --models rules,ollama:llama3.1` runs the agent on eval cases and grades its workbooks
field by field against checked mapping specifications: accuracy, wrong rows accepted, coverage. See
[evals/README.md](evals/README.md).

## Known limitations

- **Missing dependency packages.** Translation values, canonical document types, IDoc definitions (field types and lengths) and flat file schemas often live in packages the upload depends on. Upload those packages in the same ZIP to fill the gaps.
- **Single process.** Run one server process per work directory (see OPERATIONS).
