# Notes for agents

## Installing or updating switchboard's plugin for someone

Don't search this repository. Go straight to the page:

| | Install | Update |
|---|---|---|
| **Windows, ChatGPT desktop app** (Codex) | [Set it up](https://amahpour.github.io/switchboard/guide/codex-windows/#set-it-up) | [After each plugin update](https://amahpour.github.io/switchboard/guide/codex-windows/#after-each-plugin-update) |
| **Windows, Claude desktop app** | [In PowerShell](https://amahpour.github.io/switchboard/USAGE/#claude-desktop-windows) | [Update the plugin](https://amahpour.github.io/switchboard/USAGE/#update-claude-code) |
| **Grok** (standalone Grok Build, or Cursor's `grok`) | [Set it up](https://amahpour.github.io/switchboard/guide/grok/#set-it-up) | [Update it](https://amahpour.github.io/switchboard/guide/grok/#update-it) |
| **Anything else** | [Each agent's steps](https://amahpour.github.io/switchboard/USAGE/#agents-over-https-a-preview) | the same page, under your agent |

- On Windows these apps bring their own `codex.exe` and `claude.exe` and don't put them on the PATH. "`codex` is not recognized" means that, not a missing install: the pages above find the program.
- Two steps are your user's, not yours: typing the agent token, and approving Codex's hooks.
- In a checkout, the same pages are [docs/guide/codex-windows.md](docs/guide/codex-windows.md), [docs/guide/grok.md](docs/guide/grok.md) and [docs/USAGE.md](docs/USAGE.md).

## Changing the code

Read [CLAUDE.md](CLAUDE.md) first, whichever agent you are: it has the rules for every change here.
