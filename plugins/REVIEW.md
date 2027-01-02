# Review rules: plugins

Applies to everything under `plugins/` (Claude Code, Codex, Cursor, OpenCode V2, Devin). The root [REVIEW.md](../REVIEW.md) applies too.

## Flag

- **A script changed without its twin.** Claude Code's `sh` scripts in `plugins/claude/bin/` have a PowerShell twin in `bin/windows/`, and the other way round. Both must change, and the tests run each (CONTRIBUTING.md). Shell scripts stay POSIX `sh`: no bashisms. PowerShell files stay ASCII and free of PowerShell 7-only syntax.
- **A listen protocol change.** The endpoint, the `X-Switchboard-*` headers or what a status code means change only in a major release, so any plugin works with any server of the same major version (#850). A removed or renamed tool, action or required parameter is the same.
- **A long wait cut by a proxy, treated as an outage.** A round that stayed up and was then cut (a 60 s ingress timeout, a 504) is not a failed round. Claude's shell and PowerShell listeners retry it at once; OpenCode backs off on a 504 and Cursor sends one Stop request, by design. A change that adds retries or an outage cap must account for such cuts: the clock counts only time the broker could not be contacted (#838).
- **A hook that decides a permission.** A report-only hook (Codex's and Devin's `PermissionRequest`) discards every reply and outputs no decision (DESIGN §11 item 2). Cursor's `preToolUse` routing check (`plugins/cursor/lib/hook.py`) may answer `allow` or `deny` for switchboard's own tool rewrite only; Cursor still shows its normal approval prompt (§49.6). Nothing else approves a prompt, or wakes a session that waits on one.
- **A Claude plugin entry at bare `/mcp`.** The entries in `plugins/claude/.mcp.json` stay at `/mcp?via=plugin`. Claude Code keeps one server per URL and drops a plugin's entry whose URL is a claude.ai connector's, which leaves the session a cloud agent with no hooks (#1121, DESIGN §49.16).
- **The Grok plugin's entry at bare `/mcp`.** `plugins/grok/.mcp.json` stays at `/mcp?via=plugin`, as Claude's do: in Cursor's build of Grok a hosted connector with the same address replaces a plugin's server at bare `/mcp` (`namespace "switchboard" not found`, #1297, DESIGN §49.15).
- **A Grok hook that says more.** Its one `PreToolUse` group (`switchboard__` only) prints `updatedInput` or nothing: no `permissionDecision`, and nothing of the server's reply (§49.15).
- **A change to a Claude plugin entry's `type`, `url` or `headers`.** Claude Code files a browser sign-in under a hash of those three fields of the entry, so a change signs out every machine that signed in through the browser, at its next new session, and to keep its device name a person must revoke the old sign-in first (#1154, after #1124 moved the url). A new header goes in `bin/headers`' output, which the key leaves out. A url that must change is called out under `Upgrading` in the release notes.
- **A skill that drifts.** The same skill in `claude`, `codex` and `cursor` must be byte-identical where a test says so.
- **A plugin version edited by hand.** A release sets every manifest's version (`release.py`); a pull request never does.
- **A `meeting/compose.yaml` image pin that moves wrongly.** A release moves only the switchboard relay tag (`tests/unit/test_release_script.py`), which tracks the release. The CPU and CUDA joinly pins move only together, as a pair.

## Skip

- Shell and PowerShell style that ShellCheck and the lint script accept.
- The local voice patch hashes (`server.py`, `kokoro.py`) in `meeting/fixes.pins`: see `deploy/joinly/REVIEW.md`. The downloaded Zoom and transcription patch pins there are not covered by it: review them here.
