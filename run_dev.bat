@echo off
setlocal
cd /d "%~dp0"

REM Prefer project venv; fall back to system Python.
if exist "%~dp0.venv\Scripts\python.exe" (
  set "PY=%~dp0.venv\Scripts\python.exe"
) else (
  set "PY=python"
)

REM Run from source — no build / no pip install -e required.
set "PYTHONPATH=%~dp0src"

echo Using: %PY%
echo PYTHONPATH=%PYTHONPATH%
echo Starting CANkit (dev) ...
echo.

"%PY%" -m xcp_pcan %*
set ERR=%ERRORLEVEL%
if %ERR% neq 0 (
  echo.
  echo Exit code %ERR%.
  pause
)
exit /b %ERR%
