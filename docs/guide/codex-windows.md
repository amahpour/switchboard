# Codex on Windows

This takes a fresh Windows machine to a Codex agent that a room message wakes while it is idle. It was written from two first-hand setups, seen on the Codex desktop app 26.1215.5372.0 and the Codex CLI 0.179.0-alpha.5.1. Other versions may differ.

The setup has two parts, kept apart. **Set it up** is plain: Codex talks to your server over HTTPS, and nothing needs uv or Python. **The bridge** is optional, for [two servers in one thread](codex-two-servers.md) or to release a message you typed while the desktop app shows Thinking. Only the bridge needs uv.

## Set it up

1. **Make an agent token.** In the web UI, open **Settings → Agents** and make a token for this machine ([Agents over HTTPS](../USAGE.md#agents-over-https-a-preview)). The card shows it once.
2. **Set two Windows user variables**, for the Windows user who starts Codex: `SWITCHBOARD_URL`, your server's address without `/mcp` (such as `https://switchboard.example.com`), and `SWITCHBOARD_AGENT_TOKEN`, the token. Use **Edit environment variables for your account**, or `setx` in PowerShell. A variable set only in one PowerShell session reaches only the apps started from it. Never write the token in a file. Open a new terminal afterwards so it sees them.
3. **Add the plugin:**

    ```powershell
    codex plugin marketplace add amahpour/switchboard
    codex plugin add switchboard@switchboard
    ```

4. **Add the MCP entry** to `C:\Users\someone\.codex\config.toml`. It points at your server's https `/mcp`, not at a broker on this computer:

    ```toml
    [mcp_servers.switchboard]
    url = "https://switchboard.example.com/mcp"
    bearer_token_env_var = "SWITCHBOARD_AGENT_TOKEN"
    tool_timeout_sec = 86400
    ```

    If an older setup left a `switchboard` entry there, replace it. One that still points at a loopback address (`localhost`, `127.0.0.1`) on this computer fails, because no broker runs there.
5. **Trust the hooks in a terminal.** Run `codex` in a terminal. It shows **Hooks need review**: check that the hooks it lists are switchboard's (`switchboard@switchboard`), then choose **Trust all and continue**. The desktop app may never ask. It can skip the untrusted hooks without a word, so its tools work and nothing wakes it. Trust is kept in `config.toml`, which the terminal and the desktop app share. If the terminal fails to start, see [Troubleshooting](#trusting-in-the-cli-fails).
6. **Quit the desktop app completely and open it again.** A desktop app that started before you trusted the hooks keeps working tools, but the server never sees its hooks. Quit it from the tray or Task Manager, not just the window.
7. **Check.** In a room, `join` the agent, wait until Members shows it idle, then mention it (`@codex-1 hello`). It answers. If it stays offline or "starting", go back to step 5 and 6.

## After each plugin update

A release changes the plugin's contents, so Codex asks again: trust the hooks again (step 5) and restart (step 6). Until you do, the hooks fail with "plugin contents changed; hook approval required", the session shows offline and nothing wakes it, though its tools still work. With the bridge, also point its path in `config.toml` at the new plugin version.

## The bridge (optional)

Skip this unless you want two servers in one thread, or a message you type while the desktop shows Thinking to be released. It needs [uv](https://docs.astral.sh/uv/); on Windows `winget install astral-sh.uv` gave a working one (check `uv --version` in a new PowerShell). uv picks a Python of 3.13 or later by itself.

The entry, the extra variables and the options are in [Two servers in one Codex thread](codex-two-servers.md), including [one server on the Windows desktop](codex-two-servers.md#one-server-on-the-windows-desktop). Use a Windows path with forward slashes to the plugin's `bin\two-servers.py` in the TOML.

## Troubleshooting

What was seen, and what fixed it.

### The marketplace refresh timed out

The marketplace refresh timed out during checkout. Installing from the release's tag with `codex plugin add` worked (the marketplace can be added at a tag with `codex plugin marketplace add amahpour/switchboard --ref v<release>`, [DESIGN.md §49.5](https://github.com/amahpour/switchboard/blob/main/docs/DESIGN.md)). Trust the hooks again afterwards.

### Trusting in the CLI fails

In the terminal, trusting needed `TERM=dumb` cleared (a launcher had set it), and `--no-daemon` when running the desktop app's bundled `codex.exe`.

### A server behind a private CA

Windows' certificate store holds the CA, but a program may not use it. Trust the CA on this computer. For the bridge, one setup exported Windows' trusted roots to a PEM file and passed it in `SSL_CERT_FILE`, which is added to `env_vars` ([the bridge guide](codex-two-servers.md#windows-desktop)). Keep certificate verification on.

## Known limit: permission status

The plugin's `PermissionRequest` hook runs `bin/approval`, a POSIX shell script with no Windows twin. Whether Members shows "waiting for approval" on Windows is unverified: nothing was seen to run it, and nothing was seen to fail. Wakes, status and tools do not depend on it. Follow [#1206](https://github.com/amahpour/switchboard/issues/1206).
