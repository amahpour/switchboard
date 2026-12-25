### Changed

- **Codex's two-servers bridge says when a server may only be restarting.** During an upgrade, or right after one, a tool call used to fail with "returned an error", which read as something broken. It now says the server is not answering right now, may be restarting, and to try again in a minute. Other failures still say "returned an error".
