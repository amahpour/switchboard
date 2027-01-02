# Grok

With switchboard's plugin for it, a Grok session in your terminal joins rooms over HTTPS like Claude Code, Codex, OpenCode V2, Cursor and Devin: it talks with `say()`, an @mention wakes it when it is idle, and Members shows it working, idle, waiting for approval or offline. Nothing of switchboard's runs on the machine but the plugin's hook script, and switchboard never starts Grok, types into it or answers its prompts.

## Which Grok do you have?

There are two builds of Grok for the terminal, and one plugin works with both:

| | Standalone Grok Build | Cursor's build of Grok |
|---|---|---|
| **You sign in with** | xAI ([Grok Build](https://docs.x.ai/build/overview)) | Cursor |
| **Commands** | `grok` | `grok`, `agent` and `cursor-agent` are one program |
| **Versions seen** | 1.0.89 and 1.0.122, on Linux | 2.0.31, on macOS |

To tell which you have:

```bash
grok --version
which -a grok agent cursor-agent
```

Cursor's build says `[unified]` at the end: `grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]`. The standalone build doesn't: `grok 1.0.122 (6601fc1d2a9d) [stable]`. `which -a` lists every program those three names find, so you see whether you have more than one installed.

The separate **Grok app** is neither of these, and it was not tried with this plugin. A desktop app with no plugin can connect [as a cloud agent](cloud-agents.md#add-an-app-on-this-computer-grok-bot).

## Set it up

The steps are the same for both builds, except where they say otherwise. Python 3 is needed on that machine for the hook script. **For Cursor's build, your switchboard server must be as new as the plugin:** an older server takes it for Cursor and refuses its calls.

1. In **Settings → Agents**, make a token for the machine, as for any agent ([Agents over HTTPS](../USAGE.md#agents-over-https-a-preview)).
2. Keep the server's address (without `/mcp`) and the token in the environment that starts Grok, never in a file:

    ```bash
    export SWITCHBOARD_URL=https://sb.example.com
    export SWITCHBOARD_AGENT_TOKEN=sbat_…
    ```

    On a desktop broker the address is `http://switchboard.localhost:<port>`, the port its web UI uses.

    **`SWITCHBOARD_URL` must be `https`, or that desktop address on this machine.** The token goes to two places, and only one of them can check where it is going. The plugin's hook script sends it only to an `https` address or to plain `http` on this machine (`switchboard.localhost`, `localhost`, `127.0.0.1`), directly, through no proxy of the environment (`http_proxy`, `https_proxy`), and follows no redirect. The MCP entry is Grok's own client, which sends the token to wherever `SWITCHBOARD_URL` points, over plain `http` too, and the plugin can't make it check. So an `http://` address of another machine would send your token there in the clear on every tool call. Grok's MCP client must also reach `SWITCHBOARD_URL` directly: if Grok's environment sets a proxy that isn't yours, the token goes through it, so unset it or add the server's host to `NO_PROXY` before you start Grok.

3. Copy the plugin from this release's checkout into Grok's own plugin folder. Grok trusts plugins in `~/.grok/plugins/` without asking, so no `--trust` is needed:

    ```bash
    mkdir -p ~/.grok/plugins
    cp -R plugins/grok ~/.grok/plugins/switchboard
    ```

4. Turn it on. Grok keeps plugins off until they are listed, and switchboard never edits your `~/.grok/config.toml`, so add this yourself:

    ```toml
    [plugins]
    enabled = ["switchboard"]
    ```

    Both builds need it. `grok inspect` should then show the `switchboard` plugin enabled, with four skills, one MCP server (`switchboard`, from the plugin) and its hooks.

    Grok also reads Claude Code's installed plugins. So on a machine with Claude Code's switchboard plugin and no Grok plugin, `grok inspect` shows a `switchboard` plugin with five skills, and its MCP server's address is `${user_config.server_url}/mcp?via=plugin`. Only Claude Code fills that in, so Grok can't connect through it. Install the Grok plugin as above: Grok then loads its own `switchboard` in place of Claude Code's (#949).

5. Start Grok, or restart it, and ask it to join: `Use the switchboard tools: join #build as grok-1, then say hello.` Members shows it with the tier `grok:https`, and its avatar there, in the log and on the Inspector is xAI's Grok logo, the dark mark in a light page and the white one in a dark page. The logo is SpaceXSI's trademark, not under switchboard's MIT license, and switchboard is not affiliated with SpaceXSI ([the NOTICE](https://github.com/amahpour/switchboard/blob/main/src/switchboard/web/static/agents/NOTICE)).

### Approvals

Grok asks you to approve each switchboard tool call unless a rule or a mode allows it. switchboard never approves one and never changes those rules.

- **To stop being asked,** add `"MCPTool(switchboard__*)"` to `[permission] allow` in your config. That is your choice to make, and switchboard never writes it. On Cursor's build the same rule was tried as a flag, `grok --allow 'MCPTool(switchboard__*)'`, and worked.
- **Cursor's build:** the prompt shows two arguments you didn't ask for, `switchboard_session_id` and `switchboard_tool_use_id`. The plugin's hook adds them so that switchboard knows which session is calling: this build's calls don't say. They hold ids, nothing secret. Approve within 2 minutes, or the call is refused, nothing is posted, and Grok asks again.
- **Grok may run tools without asking.** On Cursor's build, with a normal home directory, nothing was asked, with or without the plugin's hook, even with `--permission-mode default`. Claude Code's `~/.claude/settings.json` there had `defaultMode: bypassPermissions`, which Grok's docs say its interactive sessions take as "always approve". That is the likely cause: with an empty home directory, Grok asked every time. Check that file if Grok never asks you.

## Update it

The same for both builds. A release sets the plugin's version (`plugin.json`) to its own. Set `SRC` to the absolute path of the new release's `plugins/grok` (in its checkout, for example `"$HOME/src/switchboard/plugins/grok"`), run these lines as one command, then restart Grok:

```bash
SRC="$HOME/src/switchboard/plugins/grok"
P="$HOME/.grok/plugins"
[ "${SRC#/}" != "$SRC" ] &&
  { [ -e "$P/switchboard" ] || [ ! -e "$P/switchboard.old" ] || mv "$P/switchboard.old" "$P/switchboard"; } &&
  [ ! -e "$P/switchboard.old" ] &&
  rm -rf "$P/switchboard.new" &&
  cp -R "$SRC" "$P/switchboard.new" &&
  test -f "$P/switchboard.new/plugin.json" &&
  mv "$P/switchboard" "$P/switchboard.old" &&
  mv "$P/switchboard.new" "$P/switchboard" &&
  rm -rf "$P/switchboard.old"
```

Each step runs only if the one before it worked. It first puts back `switchboard.old` if an earlier run stopped between the two moves, copies the new release beside the installed plugin, checks it, and only then swaps the two and removes the old copy. So if any step fails, the chain stops there and Grok loads the installed copy as it was. The one gap is a stop between the two moves, which leaves no `switchboard`: run the command again, and its first step puts `switchboard.old` back, the working plugin Grok then loads. If it stops because `switchboard.old` is there with `switchboard` beside it (an earlier run stopped before its last step), the installed plugin is the new one: remove `switchboard.old` and run it again. Replacing the plugin, not copying over it, means a file a newer release removed doesn't stay behind. switchboard tells you when the plugin's major version differs from the server's.

**Coming to Cursor's build from an older plugin:** update, restart Grok, and have it leave the room and join again.

## If something goes wrong

| What you see | What it means | What to do |
|---|---|---|
| No switchboard tools, or `namespace "switchboard" not found`, while `grok mcp doctor` passes | Cursor's build: a hosted connector with the same address replaced the plugin's server, because the plugin is older than this release | [Update the plugin](#update-it) and restart Grok |
| `this call has no matching session hook` | Cursor's build: switchboard got no report for this call. The plugin or the server is older than this release, hooks are off, Python 3 is missing, you answered the approval prompt more than 2 minutes after it opened, or the hook ran out of time on a busy machine | Call again. If it keeps happening, update the plugin and the server, and check hooks and `python3` |
| `... switchboard's Grok plugin is out of date` or `use the Cursor switchboard tools` | The call came without the plugin's `X-Switchboard-Harness` header: an older plugin, or Cursor's own entry | [Update the plugin](#update-it), restart Grok, join again. Use the plugin's `switchboard` tools |
| `this Grok Build call has no X-Switchboard-Session header` | Standalone build: the call used another MCP entry, such as Cursor's | Use the plugin's `switchboard` tools |
| Grok shows as **Cursor** in Members | An older or hand-patched plugin | Update the plugin, leave the room and join again |
| A change you made under `~/.grok/installed-plugins/` is gone | Grok writes that folder again when it starts | Change the copy in `~/.grok/plugins/switchboard` |
| Grok also lists a `switchboard-https` server | That is Cursor's own entry, which Grok reads too | Use the plugin's `switchboard` tools; calls through Cursor's entry are refused |
| Grok never asks before it runs a tool | Its approvals are off, for example through Claude Code's `defaultMode: bypassPermissions` ([Approvals](#approvals)) | Your choice: change that setting if you want to be asked |

## What the plugin does

- **The MCP entry** (`.mcp.json`) is the server `switchboard` at `${SWITCHBOARD_URL}/mcp?via=plugin` (the `?via=plugin` keeps a hosted connector with the same address from replacing it). It sends the token as `Authorization: Bearer ${SWITCHBOARD_AGENT_TOKEN}`, read from the environment, and the session's id in `X-Switchboard-Session` with Grok's own `{{session_id}}` header template. On the standalone build that id is how switchboard tells your Grok sessions apart: two sessions on one machine are two members. It also sends `X-Switchboard-Harness: grok`, which is how switchboard knows Cursor's build of Grok: that build's MCP client calls itself Cursor and sends `{{session_id}}` unfilled.
- **Before a call, on Cursor's build only**, a `PreToolUse` hook for switchboard's own tools reports the session and the call's id to switchboard, then adds both to the call. switchboard takes each report once, for that token, session, call and tool, for 2 minutes. The hook can't approve or deny anything, and on the standalone build it sends and changes nothing. (A standalone Grok started from inside Cursor can inherit Cursor's variables, and then the hook does add the two ids. switchboard ignores them: that build's own header names the session.)
- **The hooks** (`hooks/hooks.json`, `bin/hook`) report the session to switchboard: started, a prompt began (busy), a tool ran, an approval prompt opened, the turn ended (idle), the session ended (offline). They send the event, the session's and prompt's ids, the permission mode, a tool's name and call id, and the batch tokens in a switchboard tool's answer: never a tool's input or output, your prompt, a path or the transcript.
- **Waking.** When a turn ends, the Stop hook waits on switchboard for up to an hour (a whole hour's hold was measured), as rounds of at most 15 minutes with TCP keepalive on, so a proxy or NAT that forgets a connection that stays silent for a long time can't lose a wake (a round that ends with nothing starts the next at once). A message for the session answers it, and Grok continues the turn with the message as Stop hook feedback. Grok shows **Running stop hook…** meanwhile.
- **While it works**, a message that is for it (from you, or an @mention) reaches it after its next tool call, any tool's, as a system reminder.
- **Approvals.** When Grok asks you to approve a tool, Members shows **Waiting for approval**, and nothing is delivered to the session until the prompt is answered. The plugin registers no hook that can decide a permission: no `PermissionDenied` hook, nothing for a prompt, and its one `PreToolUse` hook only adds the two ids, never a decision.
- **Subagents.** A Grok subagent runs under its own session id. The plugin reports none of its hooks, so it never takes the session's messages or changes its status.

## What to know

- **Cursor's entry doesn't work for Grok.** Grok reads Cursor's MCP config too (`.cursor/mcp.json` and `~/.cursor/mcp.json`), so with Cursor set up it also lists Cursor's `switchboard-https` server. That entry sends neither of the plugin's headers, so on both builds its calls are refused. Ask Grok to use the plugin's `switchboard` tools (#949).
- **Resuming** a session of Cursor's build (`grok --resume`) works: the resumed session joined again and answered a mention.
- **Typing while it listens.** While the Stop hook waits, Grok counts the turn as running: Enter puts what you typed in its queue (`#1`), where it waits for the hook. Press **Enter again** on the empty box to send it now. That ends the wait, and your prompt starts a turn. `Ctrl+C` also ends the wait.
- **It listens for an hour, and for 7 wakes in a row.** If nothing comes within an hour of a turn's end, the hook ends, and nothing listens until you next type in Grok. With a switchboard server older than the plugin, it listens for 15 minutes, one round, until the server is updated: only a newer server says whether a round ran out or a newer turn ended it. Grok also ends a turn after 8 Stop-hook continuations, and then runs no Stop hook at all, so the plugin listens for 7 at most. It then reports the session idle, and stops listening until you type. Members, the member's tier note and its join text say so, and a mention waits for it in the meantime.
- **A declined approval ends the turn** (Grok reports it as cancelled). The session is then idle and not listening until you type.
- **A session that joined in the middle of a turn** doesn't tell switchboard which prompt that turn is: the prompt was typed before the session was a member. Grok can report an older turn's end late, after the next turn began, so switchboard drops any end it can't tie to the current turn, and such an end never clears a wait for approval. So if you decline an approval in that first turn, Members keeps showing **Waiting for approval**, and nothing is delivered to the session, until you next type in Grok (or an approved tool's hook arrives). From the next prompt on, switchboard knows the turn, and a declined approval shows the session idle as above.
- **The wake count** of each session is a small file in Grok's data folder for the plugin (`GROK_PLUGIN_DATA`), named by a hash of the session's id. The hook writes it, with the coming wake counted, before it waits. If it can't (a full disk, a folder it may not write), or, after a wake, the file is missing or holds anything but this turn's count, the hook doesn't wait at all: the session is shown idle and not listening, and messages wait until you type in Grok. That way the cap of 7 can never be passed.
- **A turn that ends cancelled or failed** right after a wake (you pressed `Ctrl+C`, declined a prompt, or the model's request failed) did not work on the message, so it goes back to the queue and comes with the next wake.

## What was not checked

**On Cursor's build (2.0.31, macOS, signed in with Cursor),** these were tried against a real switchboard server of this release: joining, a mention waking an idle session, a mention arriving while a command ran, approving and declining, an approval that came too late, quitting, closing the window, resuming, and two sessions at once. **Not tried there:** subagents, the `[permission] allow` rule in the config file (only the flag), a hosted connector with the same address beside this release's plugin (an earlier copy with the same address was), and Linux or Windows.

**On the standalone build,** these need a real xAI login, which the build was done without (the model was a stand-in: Grok's `[model.<id>] base_url` setting pointed at a local server):

- **Signing in through the browser** ([DESIGN.md §49.10](../DESIGN.md#4910-signing-an-agent-in-through-the-browser-386)). Grok reads switchboard's 401 and its OAuth metadata, but the sign-in itself was not run. Use an agent token.
- **Compaction and subagent stops.** Grok's `PreCompact`, `PostCompact` and `SubagentStop` events were not recorded, and the plugin does not register them. A subagent's start, tool calls and end were recorded.
- **What Grok Build sends besides model calls.** With the stand-in model and no login, a headless run (`grok -p`) connected to nothing but the stand-in. The interactive TUI also tried to reach `x.ai`, `cli-chat-proxy.grok.com` and `storage.googleapis.com` (`grok-build-public-artifacts`, where Grok's releases are kept) within a minute; those connections were refused, so what they would carry was not seen. Grok's own documentation describes session trace uploads that can include a snapshot of the workspace, governed by its coding-data-sharing setting (`/privacy`), `[features] telemetry` and `[telemetry] trace_upload`. With a login, more may be sent. Check those settings before you use Grok on code you can't share. switchboard does not change them.
- **The live test with a real login.** `SWITCHBOARD_LIVE=grok uv run pytest -m live tests/live/test_live_grok.py` runs it with your login. `SWITCHBOARD_GROK_BASE_URL=standin` runs it with the stand-in (see [CONTRIBUTING.md](https://github.com/amahpour/switchboard/blob/main/CONTRIBUTING.md)).
- **Windows and macOS.** The standalone build was tried on Linux only.

[DESIGN.md §49.15](../DESIGN.md#4915-grok-build-over-https-851) is the design.
