@echo off
setlocal
cd /d "%~dp0"
if "%CODE_ROOT%"=="" set CODE_ROOT=F:\Code
if "%VAULT_ROOT%"=="" set VAULT_ROOT=S:\Coding
echo Starting Tessella Desktop Companion...
echo CODE_ROOT=%CODE_ROOT%
echo VAULT_ROOT=%VAULT_ROOT%
uv run --no-sync tessella app
endlocal
