@echo off
rem switchboard's http_headers_helper for Codex on Windows (docs/DESIGN.md section 49.11). Codex runs a http_headers_helper
rem with cmd.exe on Windows, whatever shell its hooks use, so "bin/headers" with no extension finds this file.
rem PowerShell's default policy refuses scripts, so the script starts with the policy lifted for that run only.
rem The plugin's data folder is the one argument.
rem PowerShell is named by its full path: cmd searches the working directory (the project) before PATH, so a bare name would run a planted powershell.exe (#1217).
setlocal DisableDelayedExpansion
%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0windows\headers.ps1" "%~1"
exit /b %ERRORLEVEL%
