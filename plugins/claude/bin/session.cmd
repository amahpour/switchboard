@echo off
rem switchboard's SessionStart and SessionEnd hook for Claude Code on Windows (docs/DESIGN.md section 49.4). Without Git Bash,
rem Claude Code runs hooks in PowerShell, where "./session" finds this file. PowerShell's default
rem policy refuses scripts, so the script starts with the policy lifted for that run only.
rem "session 2" and "session 3" are the second and third switchboard slots' (section 49.18): %* hands the number on.
rem PowerShell is named by its full path: cmd searches the working directory (the project) before PATH, so a bare name would run a planted powershell.exe (#1217).
setlocal DisableDelayedExpansion
%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0windows\session.ps1" %*
exit /b %ERRORLEVEL%
