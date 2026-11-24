@echo off
setlocal
chcp 65001 >nul
title Atlas Desktop
cd /d "%~dp0"

where node >nul 2>&1
if errorlevel 1 (
  echo Atlas requires Node.js 22.12 or newer to launch from source. Install Node.js, then try again.
  goto :failed
)

if exist "core\.venv\Scripts\python.exe" goto :venv_ready

rem core/pyproject.toml requires Python >= 3.11. Probe the py launcher first
rem (3.11 then the newest 3.x), then a plain python on PATH.
set "ATLAS_BOOTSTRAP_PY="
call :probe_python "py" "-3.11"
if not defined ATLAS_BOOTSTRAP_PY call :probe_python "py" "-3"
if not defined ATLAS_BOOTSTRAP_PY call :probe_python "python" ""
if not defined ATLAS_BOOTSTRAP_PY (
  echo Atlas requires Python 3.11 or newer to launch from source. Install Python 3.11+, then try again.
  goto :failed
)

if not exist "core\.venv\Scripts\python.exe" (
  echo [setup] Creating the Atlas Python environment...
  %ATLAS_BOOTSTRAP_PY% -m venv "core\.venv"
  if errorlevel 1 goto :failed
  "core\.venv\Scripts\python.exe" -m pip install -e "core"
  if errorlevel 1 goto :failed
)

:venv_ready

if not exist "node_modules\.package-lock.json" (
  echo [setup] Installing Atlas desktop dependencies...
  call npm ci
  if errorlevel 1 goto :failed
)

set "ATLAS_PYTHON=%CD%\core\.venv\Scripts\python.exe"
echo [start] Opening Atlas Desktop. The first start builds the app and takes a little longer.
rem Source mode: built UI, no Vite dev server. Use "npm run dev" for hot-reload development.
node scripts\atlas-update.mjs --launch-only
if errorlevel 1 goto :failed
exit /b 0

:failed
echo.
echo Atlas did not start. Review the message above, then try again.
pause
exit /b 1

:probe_python
where %~1 >nul 2>&1
if errorlevel 1 exit /b 0
%~1 %~2 -c "import sys; raise SystemExit(0 if sys.version_info[:2] >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 exit /b 0
set "ATLAS_BOOTSTRAP_PY=%~1"
if not "%~2"=="" set "ATLAS_BOOTSTRAP_PY=%~1 %~2"
exit /b 0
