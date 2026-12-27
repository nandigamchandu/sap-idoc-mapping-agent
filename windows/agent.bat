@echo off
rem Mapping agent. List:  windows\agent.bat package.zip schema.xsd --list
rem                Map :  windows\agent.bat package.zip schema.xsd --integration 2
rem Runs from the project folder, so give full paths or paths relative to it.
setlocal
if "%~1"=="" (
  echo Usage: windows\agent.bat ^<zips, folders, xsds^> [--list] [--integration N] [--no-llm]
  exit /b 1
)
cd /d "%~dp0.."
set "UV=uv"
where uv >nul 2>nul || set "UV=py -m uv"
%UV% run python -m app.cli agent %*
