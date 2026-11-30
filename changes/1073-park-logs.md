### Added

- **The broker logs each Stop park's start and end** (#1073). A held Stop hook (Grok, Cursor, Codex, Claude Code) now writes `park <id> open` and `park <id> end` lines to the broker's log at INFO, and the end line says why: `filled` (with the batch), `timeout`, `paused`, `disconnect`, `superseded` or `restart`. Never a message's text. It makes a session that was never woken readable from the log.
