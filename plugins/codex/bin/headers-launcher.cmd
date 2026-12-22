@echo off
rem PowerShell is named by its full path: cmd searches the working directory (the project) before PATH, so a bare name would run a planted powershell.exe (#1217).
setlocal DisableDelayedExpansion
%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0codex-headers.ps1" %*
exit /b %ERRORLEVEL%
