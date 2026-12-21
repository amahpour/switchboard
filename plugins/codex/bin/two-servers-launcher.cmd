@echo off
rem Stable Windows path for the two-servers bridge (DESIGN.md section 49.19, #1206). Installed as codex-two-servers.cmd.
rem PowerShell, named by its full path, only picks the checked bridge and finds uv on PATH (never in the working
rem directory, which cmd searches first). It prints "<uv>|<bridge>", with stdin from nul so it can't read the stream.
rem pushd keeps every path out of the for /f command, which a child cmd parses again (a percent sign in a path).
rem uv then runs under cmd, which hands its own stdin and stdout to uv unchanged.
rem PSModulePath is cleared so Windows PowerShell builds its own: one inherited from PowerShell 7 (Codex started
rem from a pwsh terminal) points it at PowerShell 7's modules, Get-Acl fails to load, and the cache check fails.
setlocal DisableDelayedExpansion
set "PSModulePath="
set "UV="
set "BRIDGE="
pushd "%~dp0" || exit /b 1
for /f "usebackq tokens=1,* delims=|" %%A in (`%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File codex-two-servers.ps1 ^<nul`) do (
  set "UV=%%A"
  set "BRIDGE=%%B"
)
popd
if not defined UV exit /b 1
if not defined BRIDGE exit /b 1
"%UV%" run --script "%BRIDGE%" %*
exit /b %ERRORLEVEL%
