@echo off
rem Double-click to choose a project on the page. Pass --project <folder> to select it now.
setlocal
if defined PYTHONPATH set "PYTHONPATH=;%PYTHONPATH%"
set "PYTHONPATH=%~dp0%PYTHONPATH%"
python -P -m sidecar %*
if errorlevel 1 (
  echo.
  echo Sidecar stopped with an error. Read the lines above.
  pause
)
