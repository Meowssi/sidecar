@echo off
rem Double-click to start Sidecar for the folder this file sits in and open its page.
rem Pass --project <folder> to pick another folder. Put a copy of this file in your project folder.
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0;%PYTHONPATH%"
python -m sidecar %*
if errorlevel 1 (
  echo.
  echo Sidecar stopped with an error. Read the lines above.
  pause
)
