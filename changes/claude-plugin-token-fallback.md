### Upgrading

- **If you use Claude Code's plugin and put its agent token in the environment on purpose, move it.** The plugin's hooks no longer read `SWITCHBOARD_AGENT_TOKEN`, `SWITCHBOARD_AGENT_TOKEN_2` or `SWITCHBOARD_AGENT_TOKEN_3`. Put each token in the plugin's matching agent token setting, or sign in through the browser (`/mcp`, choose the switchboard, then **Authenticate**). Hooks set up by hand, without the plugin, are unchanged.

### Fixed

- **An idle Claude Code signed in through the browser wakes for a message on a machine that also runs Codex.** Codex keeps its agent token in `SWITCHBOARD_AGENT_TOKEN` (and `_2`), and Claude Code's plugin, with no token typed, used to pick it up: its listener then spoke for Codex's device, found no such session there and stopped without a word, so the session could read and post but was never woken, and Members kept showing it as busy. The plugin now uses only its own settings and sign-in. Hooks set up by hand, without the plugin, still read their token from the environment.
