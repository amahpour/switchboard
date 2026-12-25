### Fixed

- **A call Claude Code hosts on your machine is registered as Claude Code's, on a machine that also runs Codex.** Codex keeps its agent token in `SWITCHBOARD_AGENT_TOKEN`, and the hosting script used to take that token before Claude Code's own sign-in, so the call could belong to Codex's device, or be refused when Codex had no agent in the room. It now uses the session's own sign-in first, and still works when Claude Code reconnected while the server was restarting. Running the script by hand with a token in the environment, and hosting from Codex, work as before.
