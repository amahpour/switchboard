### Upgrading

- **Using Grok from Cursor's own build? Update the server and the Grok plugin.** Copy this release's `plugins/grok` over the old copy in `~/.grok/plugins/switchboard` ([Update it](https://amahpour.github.io/switchboard/guide/grok/#update-it)), restart Grok, and have it leave the room and join again.

### Fixed

- **The Grok plugin joins from Cursor's own build of Grok.** Before, every call was refused, or the switchboard tools did not load at all beside a hosted connector with the same address. The plugin's new `PreToolUse` hook tells switchboard which session is calling; it adds two ids to switchboard's own calls and never approves or denies anything, so Grok asks you as before. The standalone Grok Build works as it did.
