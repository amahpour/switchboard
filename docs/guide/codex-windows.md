# Codex on Windows

This takes a fresh Windows machine to a Codex agent that a room message wakes while it is idle. It was written from two first-hand setups, seen on the ChatGPT desktop app (Codex's desktop app on Windows; its package is still named OpenAI.Codex) 26.1215.5372.0 and the Codex CLI 0.179.0-alpha.5.1. Other versions may differ.

The setup has two parts, kept apart. **Set it up** is plain: Codex talks to your server over HTTPS, and nothing needs uv or Python. **The bridge** is optional, for [two servers in one thread](codex-two-servers.md) or so that a quiet chat doesn't show Thinking. Only the bridge needs uv, or a Python of its own.

## Set it up

1. **Sign in, by one of two routes.** Both make an agent token, and the plugin's hooks and wakes work with either ([Agents over HTTPS](../USAGE.md#agents-over-https-a-preview), DESIGN §49.10).
    - **Browser sign-in.** You add the MCP entry in step 4 without `bearer_token_env_var`, and sign in at the end of step 4, once `codex` answers and the plugin is added. You approve it in the browser on this machine. No token and no variables. One install's plain setup worked this way. What it can't do: the `PermissionRequest` report is a command that reads `SWITCHBOARD_URL` and `SWITCHBOARD_AGENT_TOKEN` from the environment, so without both Members can't show "waiting for approval".
    - **A token.** In the web UI, open **Settings → Agents** and make a token for this machine (the card shows it once). Set it, and `SWITCHBOARD_URL` (your server's address without `/mcp`, such as `https://switchboard.example.com`), as user variables. Use **Edit environment variables for your account** for the token: a literal `setx` command leaves it in the shell's history. `setx SWITCHBOARD_URL "https://switchboard.example.com"` is fine. A variable set in one PowerShell session reaches only the apps started from it. Open a new terminal afterwards. The bridge needs a token on each server ([two servers](codex-two-servers.md)).
2. **Check `codex`.** In a fresh terminal, `codex --version` must answer. Note which `codex.exe` it is (`Get-Command codex`): on one machine it was the desktop app's bundled one. The steps below write `& $codex`, so set it: `$codex = "codex"`.

    **If PowerShell can't find `codex`,** you probably have only the ChatGPT desktop app (Codex's desktop app on Windows; its package is still named OpenAI.Codex). It brings its own `codex.exe` and doesn't put it on the PATH. Set `$codex` to that one instead:

    ```powershell
    $codex = "$((Get-AppxPackage OpenAI.Codex).InstallLocation)\app\resources\codex.exe"
    & $codex --version
    ```

    The folder is named after the app's version, so it moves with every app update: look it up each time, and don't save the path. (Seen with the app at 26.1218.14179.0, whose `codex.exe` is 0.180.0-alpha.5.1.)
3. **Add the plugin,** in the same PowerShell window (`$codex` is gone in a new one):

    ```powershell
    & $codex plugin marketplace add amahpour/switchboard
    & $codex plugin add switchboard@switchboard
    ```

4. **Add the MCP entry** to `C:\Users\someone\.codex\config.toml`. The `url` is typed out here: your server's address plus `/mcp`, the same as `SWITCHBOARD_URL` plus `/mcp` if you set it:

    ```toml
    [mcp_servers.switchboard]
    url = "https://switchboard.example.com/mcp"
    bearer_token_env_var = "SWITCHBOARD_AGENT_TOKEN"
    tool_timeout_sec = 86400
    ```

    With browser sign-in alone, leave out `bearer_token_env_var` and keep `tool_timeout_sec = 86400`, which the Stop hook's day-long wait needs ([USAGE.md](../USAGE.md#agents-over-https-a-preview)). Browser sign-in users: now run `& $codex mcp login switchboard` and approve it in the browser. If an older setup left a `switchboard` entry, replace it. An entry that points at a different broker, such as one on this computer, gives working tools while the server you meant sees no hooks. Check the entry's host before you blame trust.
5. **Trust the hooks.** In that window run `& $codex` (the desktop app's own: `& $codex --no-daemon`). If it shows **Hooks need review**, check that the hooks it lists are switchboard's (`switchboard@switchboard`) and choose **Trust all and continue**. Codex may also show this in the desktop app; neither setup could confirm a prompt there, so trust in a terminal. Trust is kept in `config.toml`, which both share. If the terminal fails to start, see [Troubleshooting](#trusting-in-the-cli-fails).
6. **Quit the desktop app completely and open it again.** This was essential: an app that started before you trusted the hooks keeps working tools, but the server never sees its hooks. Quit it from the tray or Task Manager, not just the window.
7. **Check.** In a room, `join` the agent and let its turn end, so Members shows it idle. From another client, such as the web UI, mention it by the name it joined as (`@<its name> hello`). It answers. If it stays offline or "starting", go back to steps 4 to 6.

## After each plugin update

With the ChatGPT desktop app, run this in PowerShell:

```powershell
$codex = "$((Get-AppxPackage OpenAI.Codex).InstallLocation)\app\resources\codex.exe"
& $codex plugin marketplace upgrade
& $codex --no-daemon
```

Then:

1. If it shows **Hooks need review** and every hook listed is switchboard's (`switchboard@switchboard`), choose **Trust all and continue**.
2. Type `/exit`.
3. Quit the desktop app from the tray.
4. Open it again.

With `codex` on the PATH, use it in place of `& $codex`, without `--no-daemon`. Codex also installs a newer plugin by itself when a session starts.

A release that changed the Codex plugin makes Codex ask about its hooks again (one that didn't leaves the plugin, and your approval, as they are). Check hook trust in a terminal, even if the desktop app shows no prompt, and restart: a session that was already open keeps failing until then, although a new one shows the hooks as trusted. Until you do, the hooks fail with "plugin contents changed; hook approval required", the session shows offline and nothing wakes it, though its tools still work. With the bridge run through the stable launcher (`codex-two-servers.cmd`), nothing needs editing: the next start runs the newest checked version. A `config.toml` that still names a versioned `two-servers.py` must be pointed at the new version. A standalone copy of the bridge is not updated by the plugin: refresh it yourself.

## The bridge (optional)

Skip this unless you want two servers in one thread, or a quiet chat that doesn't show Thinking: with the bridge the turn ends, and a room message starts the next one with [a fixed line in the chat](codex-two-servers.md#a-quiet-chat-ends-its-turn). The documented launch is `uv run --script`, which needs [uv](https://docs.astral.sh/uv/) (`winget install astral-sh.uv` gave a working one; check `uv --version` in a new PowerShell). The script itself needs Python 3.13 or later and `httpx` 0.27 or later (its header says so), so another launch works: one machine used a venv.

The entry, the extra variables and the options are in [Two servers in one Codex thread](codex-two-servers.md), including [one server](codex-two-servers.md#one-server-on-the-windows-desktop). Install the stable launcher once (`two-servers-launcher.ps1 --install`, from a normal PowerShell, not an elevated one) and put the `codex-two-servers.cmd` it prints, with forward slashes, in the TOML as `command`; a plugin update then needs no edit.

After you turn it on, check it: fully restart Codex and let the agent join and answer. The chat goes quiet, with no Thinking. Mention the agent (on each server separately, with two): the fixed line appears and it answers. Then type while it's idle: it answers you at once.

## Troubleshooting

What was seen, and what fixed it.

### The marketplace refresh timed out

The marketplace refresh timed out during checkout, after 30 seconds. What worked: in the existing marketplace checkout, fetch the release's tag and check it out, then run `codex plugin add switchboard@switchboard`. (`codex plugin marketplace add amahpour/switchboard --ref v<release>` is the documented way to pin a tag, [DESIGN.md §49.5](https://github.com/amahpour/switchboard/blob/main/docs/DESIGN.md); it was not the one tried.) Trust the hooks again afterwards.

### switchboard's tools are gone after an update

A chat that had the room tools has none, and nothing wakes it. Look at the `switchboard` entry in `config.toml`: with [the bridge](#the-bridge-optional), it may name `two-servers.py` inside one version's folder, which an update removed (seen going from 1.32.0 to 1.40.1). Install the stable launcher and put the `codex-two-servers.cmd` it prints as `command`, so the next update needs no edit. Then quit Codex completely and open it again: an open chat keeps the old connection.

### Trusting in the CLI fails

In the terminal, trusting needed `TERM=dumb` cleared (a launcher had set it), and `--no-daemon` when running the desktop app's bundled `codex.exe`. The PowerShell workaround: `$env:TERM=$null`, then start `codex.exe --no-daemon` in a visible console window.

### A server behind a private CA

Windows' certificate store holds the CA, but a program may not use it. Trust the CA on this computer. For the bridge, `env_vars` forwards an `SSL_CERT_FILE` set outside Codex ([the bridge guide](codex-two-servers.md#windows-desktop)). One launcher instead set it inside its own process, to a temporary PEM of Windows' trusted roots. Keep certificate verification on.

## Permission status

The plugin's `PermissionRequest` hook has a Windows twin: Codex runs the hook's `commandWindows`, `bin\approval.cmd`, which starts a PowerShell script. Like the shell script, it only reports that the thread has an approval prompt open, so Members shows "waiting for approval". It can never approve or deny anything and prints nothing. It needs `SWITCHBOARD_URL` and `SWITCHBOARD_AGENT_TOKEN` in Codex's environment. After updating the plugin, trust its hooks again. Follow [#1206](https://github.com/amahpour/switchboard/issues/1206).
