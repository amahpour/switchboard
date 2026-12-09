@echo off
rem switchboard's headersHelper for Claude Code on Windows (docs/DESIGN.md section 49.11). Claude Code runs a headersHelper
rem with cmd.exe on Windows, whatever shell its hooks use, so "bin/headers" with no extension finds this file.
rem PowerShell's default policy refuses scripts, so the script starts with the policy lifted for that run only.
rem The plugin's data folder is the first argument; the plugin's second and third switchboard entries add a second, 2 or 3 (section 49.18).
if "%~2"=="" (
  powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0windows\headers.ps1" "%~1"
) else (
  powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0windows\headers.ps1" "%~1" "%~2"
)
exit /b %ERRORLEVEL%
