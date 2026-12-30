### Fixed

- **A Claude Code session with both an agent token typed in the plugin's settings and a browser sign-in is woken again.** When the two were different devices, the tools worked but no message ever woke the idle session, nothing said why, and quitting didn't show it offline. The plugin now uses the same sign-in for waking as for its tools, and falls back to the typed token. Update the plugin to get it.
