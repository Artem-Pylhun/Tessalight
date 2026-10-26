@echo off
setlocal
cd /d "%~dp0"
echo Starting Tessella Desktop Companion...
uv run --no-sync tessella app
endlocal
