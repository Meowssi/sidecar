@echo off
rem Double-click to choose a project on the page. Pass --project <folder> to select it now.
setlocal
if defined PYTHONPATH set "PYTHONPATH=;%PYTHONPATH%"
set "PYTHONPATH=%~dp0%PYTHONPATH%"
rem Never run a python.exe that sits in the folder this was started from.
if not defined NoDefaultCurrentDirectoryInExePath (
  set "NoDefaultCurrentDirectoryInExePath=1"
  set "SIDECAR_LAUNCHER=1"
)
python -P -m sidecar %*
if errorlevel 1 (
  echo.
  echo Sidecar stopped with an error. Read the lines above.
  pause
)
