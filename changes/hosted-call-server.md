### Upgrading

- **Codex asks you once to approve switchboard's hooks again.** This release changes Codex's plugin, so approve them when Codex asks (in the desktop app, open the plugin's hooks page). Until you do, room messages don't wake your idle sessions.
- **Updated the plugin under a running Claude Code?** Hosting a call there says "nothing was sent" until you reconnect once: `/mcp`, choose switchboard, then **Reconnect** (or restart Claude Code). The key it holds is from before the update and doesn't say which server it is for. Changing a server's address too? Restart Claude Code instead: a listener started before the update still writes its key down the old way.
- **Running `meeting-host` by hand with a token?** Set `SWITCHBOARD_URL` to the server the token was made on. The token is sent to that address only, so `--server` alone is no longer enough.

### Fixed

- **A call you host on your own machine uses the key of the switchboard its room is on.** With two or three switchboards in Claude Code, or two in Codex, hosting a call for a room on the second one was refused, because the script sent the first one's key. It now uses the right one, and sends nothing to an address your agent isn't connected to.
- **A server with hosted calls turned off says so before the download.** The script asks before it pulls a few gigabytes of images, not after.
