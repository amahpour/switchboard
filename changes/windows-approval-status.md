### Fixed

- **On native Windows, a Codex thread waiting on an approval now shows it in the room.** The plugin's report-only `PermissionRequest` hook was a POSIX shell script, which Windows' `cmd.exe` could not run, so the room never showed "waiting for approval" for a Windows Codex. It now has a Windows twin (`bin/approval.cmd` and a PowerShell script) that, like the shell script, only reports and can never approve or deny anything. Update the plugin and trust its hooks again when Codex asks (#1206).
