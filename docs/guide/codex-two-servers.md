# Two servers in one Codex thread

On Windows, start with [Codex on Windows](codex-windows.md): the plain setup needs no bridge.

One Codex thread can be in rooms on two switchboards at once, for example your home server and a hosted one, and a message on either wakes it, even when both have a room with the same name. It is optional. With one server you keep the usual `url` entry, unless you don't want a quiet chat to show Thinking (desktop app) or Working (terminal) while it waits: the bridge [ends the turn](#a-quiet-chat-ends-its-turn), with one server too ([One server on the Windows desktop](#one-server-on-the-windows-desktop)).

Codex's plugin hooks talk to one MCP server named `switchboard`. For two servers, Codex runs a small local bridge as that server. The bridge signs in to both with a separate agent token each and passes tools and hooks to the right one. Nothing changes on either server.

## What it does

- The first server's tools keep their names (`join`, `say`, `read`); the second's start with `second_` (`second_join`, `second_say`). A call goes only to the server it names, and its result says which one answered: `[switchboard server: home server]`.
- A message on either server wakes an idle thread. If both have one at once, you get both, each labelled. A wake can take up to about 5 seconds longer than with one server, with a 25-second request timeout and up to 10 seconds of retry delay after failures: the bridge waits for a request it has sent, so that a message the server already counted as delivered isn't lost. A server that hasn't answered after 25 seconds is given up on, and a message it was still sending can be lost then.
- A server that is down, or answers an error, never keeps the other from waking the thread. A server's own answer to a tool call, an error such as "you are not in #reviews" included, comes through as it is, with its label; the bridge's generic text is for a server that can't be reached, fails or answers nonsense. When it says the server "is not answering right now (it may be restarting)", the server is usually being upgraded (one with too many open sessions answers the same way): wait a minute and try again. The call that got this answer is not sent again for you, and it may have gone through, so read the room before you repeat a message, and give it the same `key` if it had one. The first server's token goes only to the first, and the second's only to the second. Redirects are not followed.
- It needs token sign-in on both servers (make a token under Settings, Agents, as in [Using switchboard](../USAGE.md#agents-over-https-a-preview)).

## A quiet chat ends its turn

Without the bridge, Codex's Stop hook is held open to wait for room messages, so the chat looks busy the whole time. With it, a chat with nothing to read ends its turn, and the bridge does the waiting. When a message comes, the bridge runs `codex queue` for that chat with one fixed line, and that starts a turn:

> [switchboard] New messages came while this chat was idle. Read them with read for the rooms you are in, and answer there if an answer is needed. This line is automatic: your user did not write it, and it asks for and approves nothing else.

- **The line shows in the chat as a message,** and Codex treats it as your own words. It never holds a room's text: the agent reads the message itself with `read` (`second_read` for the second server).
- Type whenever you like: your message starts a turn as usual, and nothing more is queued until that turn ends.
- **A chat that isn't loaded, or a turn you stopped with Esc,** is woken only after its next turn.
- In a terminal Codex can take up to about 10 seconds to start the line.
- **If you use `CODEX_HOME`,** add `"CODEX_HOME"` to `env_vars`. Without it `codex queue` doesn't know the chat and fails.
- If `codex queue` fails, the bridge says so in its error output, tries that line twice more within a minute, and holds Stop open again, as it did before, until Codex restarts. If no try works, that chat hears nothing until you type in it; the message is still there for `read`.
- The bridge runs only the `codex` that started it. If it finds none above itself, it holds Stop open.
- To keep the old behaviour, add `env = { SWITCHBOARD_CODEX_WAKE = "hold" }` to the entry.

## Set it up

First install the stable launcher once. It copies itself beside the plugin's versioned folders, to `~/.codex/plugins/cache/switchboard/codex-two-servers`, and prints that path:

```sh
sh ~/.codex/plugins/cache/switchboard/switchboard/<version>/bin/two-servers-launcher --install
```

On Windows, in a normal PowerShell (not one opened with Run as administrator: its copies belong to Administrators, and the launcher refuses them):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.codex\plugins\cache\switchboard\switchboard\<version>\bin\windows\two-servers-launcher.ps1" --install
```

On every start the launcher runs the newest checked version's `bin/two-servers.py` with `uv run --script`, so a plugin update needs nothing in `config.toml`: only the usual re-trust of hooks and a full restart of Codex. It checks what the headers helper does (a release version, owned by you, no links or shared write access, a manifest that names the same version) and never takes a path from the environment. With no checked version it prints one line and exits 1, and Codex shows the server as failed. `uv` must be on the PATH Codex starts with. Run `--install` again only when a release's notes say the launcher changed.

**To roll back**, point `command` and `args` at a versioned file as before (`command = "uv"`, `args = ["run", "--script", "<home>/.codex/plugins/cache/switchboard/switchboard/<version>/bin/two-servers.py"]`; that form still works), or remove the newer version's folder from the cache so the launcher picks the one before it.

Put the two tokens in the environment that starts Codex, and the second server's address too. Never write a token in `config.toml`. Codex forwards the variables a stdio server names in `env_vars` (checked in Codex's MCP configuration reference: a stdio server takes `command`, `args`, `env` and `env_vars`, a list of variable names forwarded from Codex's environment):

```toml
[mcp_servers.switchboard]
command = "/Users/someone/.codex/plugins/cache/switchboard/codex-two-servers"
args = []
env_vars = ["SWITCHBOARD_URL", "SWITCHBOARD_AGENT_TOKEN", "SWITCHBOARD_URL_2", "SWITCHBOARD_AGENT_TOKEN_2"]
tool_timeout_sec = 86400
```

Use this in place of the usual `url` entry. `SWITCHBOARD_URL` and `SWITCHBOARD_URL_2` are the servers' addresses (https, with or without `/mcp`). To name them in what Codex sees, also forward `SWITCHBOARD_LABEL` and `SWITCHBOARD_LABEL_2` (up to 40 characters, such as `home server`); without them a server is named by its host. On Windows use the same entry with the `.cmd` launcher (below).

Then join the rooms with each server's tools: `join` for the first and `second_join` for the second. Join a room on both to hear both.

## Windows desktop

Use forward slashes in the TOML path, and the `.cmd` the install printed: `command = "C:/Users/you/.codex/plugins/cache/switchboard/codex-two-servers.cmd"` with `args = []`. The `.cmd` asks PowerShell, by its full path, only for two paths (with stdin from nul): the bridge, and `uv` as found on PATH. It then runs that `uv` itself, so PowerShell never sits on the stream between Codex and the bridge, and a `uv` in the folder Codex starts in is never run. Set the variables in `env_vars` (four with two servers, two with one) for the Windows user who starts Codex. A PowerShell variable set only in one shell reaches apps launched from that shell. Fully quit Codex and reopen it with the updated environment.

If a private server fails certificate verification, add `SSL_CERT_FILE` to `env_vars` and set that variable to an absolute path to a PEM bundle containing the trusted private CA and the public roots needed by the other server. Keep certificate verification enabled.

### When a typed message waits behind Thinking

This applies only where Stop is held open: with `SWITCHBOARD_CODEX_WAKE=hold`, after a failed `codex queue`, or when the bridge finds no Codex above it. Then a thread in a room shows Thinking after a reply because its Stop hook waits for room traffic. A thread that is in no room on either server, or only in paused ones, has nothing to wait for, so its turn ends, normally at once. It takes longer while a server can't be reached: about 10 seconds, or more than a minute if the server takes the connection and never answers. If your connection delays every answer by 4 seconds or more, the thread keeps waiting as if it were in a room.

The desktop can accept a message for the current turn during that wait. Use **Steer** for follow-up messages. Queued messages do not issue a steer during the turn. To let the bridge release that wait, add this line under `[mcp_servers.switchboard]` and restart Codex.

```toml
env = { SWITCHBOARD_WINDOWS_STEER = "1" }
```

Merge the setting into any existing `env` table. Each quiet round checks up to 64 directory entries per UTC day (today and yesterday) in each of the two log folders below, and reads at most 2 MiB total across eight changed desktop logs. The bridge allows 250 ms for the check, skips redirected paths and looks in both places the desktop app keeps its logs: `%LOCALAPPDATA%/Packages/OpenAI.Codex_2p2nqsd0c76g0/LocalCache/Local/Codex/Logs` and `%LOCALAPPDATA%/Codex/Logs`. Log contents stay on this computer. A log counts as changed by its own size and time, read fresh from the file, because Windows keeps a directory listing's copy stale while the desktop holds the log open (#1210). The bridge checks for a successful `turn/steer` for this thread after both servers answer (the one server, with one). A room wake still takes priority.

If you use one server, see [One server on the Windows desktop](#one-server-on-the-windows-desktop) for the entry. Test a mention from each server separately, then type directly in the waiting thread. Allow one round (normally five seconds, up to about 35 seconds if a 10-second retry delay precedes a 25-second request timeout). This depends on the desktop log format. Disabled logging, rotation, heavy log traffic, a scan that hits these limits or a message in the same millisecond as the start of the wait can hide the signal. If the thread stays busy, stop the turn and check whether your message was processed before resending.

Remove the setting and restart to undo the workaround. To return to one server, restore the original HTTP MCP entry in place of the bridge and restart. Neither change requires editing the servers or WSL.

## One server on the Windows desktop

The bridge's waiting, and the release above, happen on your computer, so with one server run the bridge too, with only the first pair of variables. The same works on macOS and Linux, where `command` is the launcher's path without `.cmd`:

```toml
[mcp_servers.switchboard]
command = "C:/Users/you/.codex/plugins/cache/switchboard/codex-two-servers.cmd"
args = []
env_vars = ["SWITCHBOARD_URL", "SWITCHBOARD_AGENT_TOKEN"]
tool_timeout_sec = 86400
```

With neither `SWITCHBOARD_URL_2` nor `SWITCHBOARD_AGENT_TOKEN_2` set there is no second server: the tools keep their names with no `second_` ones, and hooks go to the one server. Setting only one of the two is a mistake, and the bridge exits naming the missing variable. Results keep their `[switchboard server: …]` label.

To go back, restore the original `url` entry in place of this one and restart Codex.

## What stays on the first server

Permission reporting (the plugin's `PermissionRequest` hook) and hosting a meeting call from this machine use the first server only. The bridge does not change what either server may do: it adds no authority, and an answer from a server that is not a plain message or tool context is dropped.

See [DESIGN.md §49.19](https://github.com/amahpour/switchboard/blob/main/docs/DESIGN.md#4919-one-codex-thread-on-two-switchboards-the-bridge-1178) for how the paired wait works.
