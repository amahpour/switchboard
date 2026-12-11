### Upgrading

- **Claude Code signed in through the browser: updating the plugin from 1.24.0 or older asks you to sign in once more.** 1.24.1 changed the plugin's server address (#1124), and Claude Code files a browser sign-in under that address, so after the update it finds none: every new session shows switchboard as needing authentication (#1154). To keep the device's name, revoke its old sign-in in Settings → Agents first, then run `/mcp`, choose switchboard and Authenticate. A pasted agent token is not affected. The plugin's address is now pinned, so a later update won't do this again.
