@echo off
rem Starts the web API. Open http://localhost:8000/docs in a browser. Ctrl+C stops it.
setlocal
cd /d "%~dp0.."
set "UV=uv"
where uv >nul 2>nul || set "UV=py -m uv"
%UV% run uvicorn app.main:app --port 8000
