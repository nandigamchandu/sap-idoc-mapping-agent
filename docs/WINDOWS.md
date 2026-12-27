# Running on Windows

The same code runs on Windows, macOS and Linux. Use PowerShell or Command Prompt from the project folder.

## Setup (once)

1. Install Python 3.11 or later from python.org (keep "py launcher" ticked).
2. Install uv: `py -m pip install uv`, then open a new window.
3. Run `windows\setup.bat`. It installs the dependencies and creates `.env`.
4. Edit `.env`. For Azure OpenAI, set `LLM_PROVIDER=azure_openai` and the four `AZURE_OPENAI_` values.

Don't copy a `.venv` folder from a Mac: it only works on the machine that created it.

## Run the mapping agent

The Excel template is included. The agent sends package content to the LLM, so set `LLM_ALLOW_PACKAGE_DATA=true` in `.env`
once that is approved.

```powershell
windows\agent.bat C:\work\MyPackage.zip C:\work\Target.xsd --list
windows\agent.bat C:\work\MyPackage.zip C:\work\Target.xsd --integration 2
windows\agent.bat C:\work\MyPackage.zip --integration 2 --no-llm      # test without an LLM
```

The result is in `runs\<time>-<integration>\Mapping.xlsx`. Details: [AGENT.md](AGENT.md).

## Use the web API

Run `windows\start-server.bat` and open <http://localhost:8000/docs>, where every call can be made from the browser.
From PowerShell, use `curl.exe` (plain `curl` is a different command in Windows PowerShell):

```powershell
$api = "http://localhost:8000/api/v1/jobs"
$job = curl.exe -s -F "files=@C:\work\MyPackage.zip" -F "files=@C:\work\Target.xsd" $api | ConvertFrom-Json
$job.integrations | Format-Table number, name
$run = "$api/$($job.job_id)/integrations/2"
Invoke-RestMethod -Method Post "$run/map" -ContentType "application/json" -Body '{"use_llm": false}'
(Invoke-RestMethod $run).status
Invoke-WebRequest "$run/workbook" -OutFile Mapping.xlsx
```

## Problems

| Message | Fix |
|---|---|
| `Excel template not found` | Check `AGENT_TEMPLATE_PATH` in `.env` |
| Certificate error during setup on a company network | `set UV_SYSTEM_CERTS=1` (PowerShell: `$env:UV_SYSTEM_CERTS=1`), then run setup again |
| `Archive entry name cannot be stored on Windows` | The package has a file name containing one of `< > : " \| ? *` |
| Port 8000 already in use | `uv run uvicorn app.main:app --port 8080` |
