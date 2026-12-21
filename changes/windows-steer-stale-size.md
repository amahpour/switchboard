### Fixed

- **A typed message on the Codex desktop for Windows now releases a parked Stop even while the app is writing its log.** The bridge decided whether a desktop log had changed from the directory entry's cached size and time, which Windows leaves stale while the app holds the log open, so a new `turn/steer` line could go unread for minutes. It now checks the file itself, and reads up to the size the open file reports.
