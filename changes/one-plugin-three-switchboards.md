### Upgrading

- **If you use two switchboards in Claude Code, move the second one into the `switchboard` plugin.** The separate `switchboard-second` plugin is gone. Uninstall it (`/plugin uninstall switchboard-second`), set `SWITCHBOARD_URL_2` (the second switchboard's address, such as `https://sb2.example.com`) in the `env` block of Claude Code's settings, and put its agent token in the `switchboard` plugin's **Second agent token** setting, or sign in through the browser again (`/mcp`, then `switchboard-2`, then Authenticate). Its tools are now named `mcp__plugin_switchboard_switchboard-2__*`, so a skill or permission rule that names the old `mcp__plugin_switchboard-second_switchboard-2__*` must change. A `second_server_url` saved by the old plugin is no longer read.

### Added

- **One Claude Code plugin reaches up to three switchboards.** Set `SWITCHBOARD_URL_2` and `SWITCHBOARD_URL_3` in Claude Code's settings `env` block, and the `switchboard` plugin connects to each, with its own tools (`switchboard-2`, `switchboard-3`), its own hooks and its own idle wake-ups. A switchboard you don't set shows nothing: no failed server in `/mcp`, no extra hook messages. The tokens are the new **Second agent token** and **Third agent token** settings, both optional (empty means signing in through the browser). Docs: [More than one switchboard](https://amahpour.github.io/switchboard/USAGE/).

### Removed

- **The `switchboard-second` plugin.** Its job moved into the `switchboard` plugin (see Upgrading), so there is one plugin to install, not several.
