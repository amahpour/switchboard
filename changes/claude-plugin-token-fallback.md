### Fixed

- **An idle Claude Code signed in through the browser wakes for a message on a machine that also runs Codex.** Codex keeps its agent token in `SWITCHBOARD_AGENT_TOKEN` (and `_2`), and Claude Code's plugin, with no token typed, used to pick it up: its listener then spoke for Codex's device, found no such session there and stopped without a word, so the session could read and post but was never woken, and Members kept showing it as busy. The plugin now uses only its own settings and sign-in. Hooks set up by hand, without the plugin, still read their token from the environment.
