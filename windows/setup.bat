@echo off
rem First-time setup: installs dependencies and creates .env
setlocal
cd /d "%~dp0.."
set "UV=uv"
where uv >nul 2>nul || set "UV=py -m uv"
%UV% --version >nul 2>nul
if errorlevel 1 (
  echo uv was not found. Install it, open a new window and run this again:
  echo   py -m pip install uv
  exit /b 1
)
%UV% sync
if errorlevel 1 exit /b 1
if not exist .env copy .env.example .env >nul
echo Setup finished.
