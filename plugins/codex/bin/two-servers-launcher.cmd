@echo off
rem Stable Windows path for the two-servers bridge (DESIGN.md section 49.19, #1206). Installed as codex-two-servers.cmd.
rem PowerShell only picks the checked bridge and prints its path (stdin from nul, so it can't read the MCP stream).
rem uv then runs directly under cmd, which hands its own stdin and stdout to uv unchanged.
setlocal
set "BRIDGE="
for /f "usebackq delims=" %%B in (`powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0codex-two-servers.ps1" ^<nul`) do set "BRIDGE=%%B"
if not defined BRIDGE exit /b 1
uv run --script "%BRIDGE%" %*
exit /b %ERRORLEVEL%
