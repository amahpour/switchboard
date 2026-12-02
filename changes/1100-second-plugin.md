### Upgrading

- **The second switchboard in Claude Code is now its own plugin, `switchboard-second`** (#1100). If you set **Second switchboard server** and **Second agent token** in the `switchboard` plugin (#1082), install the new plugin (`/plugin install switchboard-second --marketplace amahpour/switchboard`), give it the same two settings, and restart Claude Code. The old settings are gone from `switchboard`. The second switchboard's tools are now named `mcp__plugin_switchboard-second_switchboard-2__*`; change any skill or permission rule of yours that names the old `mcp__plugin_switchboard_switchboard-2__*`.

### Fixed

- **Claude Code no longer lists a failed server when you use one switchboard.** The second slot's unset entry showed `plugin:switchboard:switchboard-2 (INVALID_CONFIG): URL is unset or invalid` in every session, and told the session a configured server failed to connect. Claude Code can't make a plugin's server optional, so the second slot moved into its own plugin that only people with two switchboards install.
