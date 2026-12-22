@echo off
rem switchboard's report that a Codex thread has an approval prompt open, on Windows (docs/DESIGN.md section 49.9, #1206).
rem Codex runs a hook's "commandWindows" with cmd.exe, so this twin of bin/approval starts the PowerShell script.
rem It is report-only like bin/approval (section 11 item 2): it prints nothing and exits 0 whatever PowerShell does,
rem so Codex shows its own prompt as it always does. PowerShell's default policy refuses scripts, so the policy is
rem lifted for that run only.
rem PowerShell is named by its full path: cmd searches the working directory (the project) before PATH, so a bare name would run a planted powershell.exe (#1217).
setlocal DisableDelayedExpansion
%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0windows\approval.ps1" >nul 2>nul
exit /b 0
