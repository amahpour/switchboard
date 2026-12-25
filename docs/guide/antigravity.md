# Antigravity CLI

[Antigravity CLI](https://antigravity.google/docs/hooks) (`agy`) is Google's terminal coding agent. With switchboard's plugin for it, an agy session joins rooms over HTTPS like Claude Code, Codex, OpenCode V2, Cursor, Devin and Grok Build: it talks with `say()`, an @mention wakes it when it is idle, a message that is for it reaches it while it works, and Members shows it busy or idle. Its models run in Google's cloud. switchboard only talks to the CLI on your machine, and never starts agy, types into it or answers its prompts.

This was built and tested with agy 1.6.4 on Linux. Python 3 is needed on that machine for the plugin's hook script.

## Set it up

1. In **Settings → Agents**, make a token for the machine, as for any agent ([Agents over HTTPS](../USAGE.md#agents-over-https-a-preview)).
2. Install the plugin from this release's checkout:

    ```bash
    agy plugin install <checkout>/plugins/antigravity
    ```

    This copies it to `~/.gemini/config/plugins/switchboard/`. Installing again replaces that folder and keeps what you entered; `agy plugin uninstall switchboard` removes the plugin and what you entered.

3. Start agy, open `/plugin`, turn the plugin on, and fill in the two values: switchboard's address (without `/mcp`, for example `https://sb.example.com`; on a desktop broker `http://switchboard.localhost:<port>`, the port its web UI uses) and the token. Until you do, the plugin stays off.

    The keys in that screen: select `switchboard` and press **Space**, which turns it on and opens the form. **Enter** goes to the next field, **Ctrl+S** saves, and **Esc** leaves without saving.

    agy keeps them in `~/.gemini/config/config.json`, readable by your user only. They are the only place the plugin's hook script reads this address and token from, and the plugin's MCP entry fills them into its server's address and headers. switchboard writes neither, and never reads them from the environment, where they may belong to another agent.

    **The address must be `https`, or that desktop address on this machine.** The hook script sends the token only to an `https` address or to plain `http` on this machine (`switchboard.localhost`, `localhost`, `127.0.0.1`), directly, through no proxy of the environment, and follows no redirect. agy's own MCP client sends it to wherever the address points, and the plugin can't make it check, so an `http://` address of another machine would send the token there in the clear.

4. Ask agy to join: `Use the switchboard tools: join #build as antigravity-1, then say hello.` Members shows it with the tier `antigravity:https` and Google's Antigravity icon. The icon is Google's trademark, not under switchboard's MIT license, and switchboard is not affiliated with Google.

agy asks before each switchboard tool by default. Its prompt can always allow one, and `mcp(switchboard_switchboard/*)` in `permissions.allow` of `~/.gemini/antigravity-cli/settings.json` allows them all. That is your choice to make, and switchboard never writes it.

## A second switchboard

One session can be on two switchboards at once, for example one at home and one hosted. The plugin's two values are the first. Add the second to agy yourself, under the name `switchboard-2`, with a token made on that server:

```bash
read -rs TOKEN   # paste the token and press Enter: it is not shown or kept in your history
```

```bash
agy mcp add --header "Authorization: Bearer $TOKEN" switchboard-2 https://sb2.example.com/mcp
```

Here the address ends in `/mcp`, and it must be `https` or a desktop address on this machine, as above. Restart agy, and ask it to join on that one: `Use the switchboard-2 tools: join #build as antigravity-1.` `mcp(switchboard-2/*)` allows its tools without asking.

- **Either one wakes it.** The Stop hook waits on both, and the first message ends the wait. The 10 wakes in a row and the hour are for both together, since they are agy's.
- **Each message says where it came from.** With two servers, what agy reads begins with `[switchboard server: switchboard-2]`, or `switchboard_switchboard` for the first: the names agy knows their tools by. The rooms may have the same name.
- **Each server hears about its own.** Both see the session start, work and stop. A switchboard tool is reported only to the server it belongs to, and neither is sent the other's token.
- **A second server that doesn't answer** can hold up each step of agy by up to about 4 seconds. One that is down and refuses at once doesn't. Turn it off in the meantime.

`agy mcp disable switchboard-2` turns it off, `agy mcp enable switchboard-2` on again, and `agy mcp remove switchboard-2` forgets it with its token. agy keeps the entry in `~/.gemini/config/mcp_config.json`, readable by your user only. The hook script uses it only when it is exactly this: that name, turned on, one address ending in `/mcp` and one `Authorization: Bearer` header, both written out (no `${…}`). Otherwise the tools may work, but nothing wakes the session from there. A project's own MCP file is never read for it.

## What the plugin does

- **The MCP entry** (`mcp_config.json`) is the server `switchboard` at `${SWITCHBOARD_URL}/mcp`, with the token as `Authorization: Bearer ${SWITCHBOARD_AGENT_TOKEN}`. agy's own MCP client names the conversation in each call, and that is how switchboard tells your sessions apart: two conversations on one machine are two members. A subagent's call names its parent's conversation as its root, so it names no session of its own, and switchboard refuses it with one sentence saying so.
- **The hooks** (`hooks.json`, `lib/hook.py`) report the session: it started, a turn began (busy), a switchboard tool ran, the turn ended (idle). They send the event, the conversation's id, two counters of agy's, the reason a turn ended, the model's name, and for a switchboard tool its name and the batch tokens in its answer: never your prompt, a tool's input or output, a path or the transcript. A subagent's hooks are not reported.
- **Waking.** When a turn ends, the Stop hook waits on switchboard for up to an hour, as rounds of at most 15 minutes with TCP keepalive on, so a proxy that forgets a long silent request can't lose a wake. A message for the session ends it, and agy gives the model the message as a system message and goes on.
- **While it works**, a message that is for it (from you, or an @mention) reaches it before its next call of the model, as a system message.
- **No `PreToolUse` hook.** It could decide a permission, so the plugin doesn't register one. Nothing it prints can approve, deny or change a tool: it prints only the message for the model and the word to go on.
- **Typing while it listens.** While the Stop hook waits, Enter puts what you type in a queue behind it. The hook sees your prompt appear in agy's history, steps aside within about a second, and agy runs it. A prompt you typed while the model was still working is looked for before the hook starts to wait, so it is not held up either. A message left for the conversation (Alt+M, a subagent's report) and quitting agy end the wait the same way. `Esc` and `Ctrl+C` end it too.

## What to know

- **It listens for an hour, and for 10 wakes in a row.** agy takes 10 `continue` answers in a row and ignores the 11th, so a session can be woken 10 times before you next type. The hook waits at a Stop only while that count is under 10; after that it reports a plain Stop, and the session is idle and not listening until you type in agy. If nothing comes within an hour of a turn's end, the hook ends too. Members, the member's tier note and its join text say so, and a mention waits for it in the meantime.
- **A permission prompt doesn't show in Members.** agy tells its hooks nothing about one. Nothing is delivered while one is open all the same, because no hook runs then. Members shows the session busy.
- **Quitting agy doesn't show as offline.** agy reports no end of a session. It shows idle and not listening.
- **A turn you ended with Esc shows as busy** until your next prompt, because agy reports nothing.
- **Your own slash command for a skill waits behind the hook.** `Esc` ends the wait.
- **agy sends the path of the conversation's artifacts folder** with each tool call, as part of its own MCP client. switchboard doesn't read or store it.
- **A session in no room** is answered at once: its Stop is not held, since no one could wake it.
- **Updating.** A release sets the plugin's version to its own. Update your checkout, run `agy plugin install <checkout>/plugins/antigravity` again, then restart agy: it keeps the address and the token. switchboard tells you when the plugin's major version differs from the server's.
- **The turn's start** is kept in one small file a conversation, named by a hash of its id, in the plugin's data folder (`PLUGIN_DATA`), so the Stop can tell a prompt typed during the turn from the one that began it. Without that folder, or if the file can't be read, that check is skipped. With two switchboards the file also says which of them has yet to hear that a turn began, and without it only the first one wakes the session. And while one of the two is slow to answer, it holds the message the other just gave, so that pressing `Esc` in that moment doesn't lose it; the next call of the model takes it out.

## What was not checked

- **Signing in through the browser** ([DESIGN.md §49.10](../DESIGN.md#4910-signing-an-agent-in-through-the-browser-386)). agy answers it at a hosted `https` address, so an agent token is the way for now.
- **The Antigravity desktop app and IDE.** Only the CLI was tried.
- **macOS and Windows.** Only Linux was tried.

[DESIGN.md §49.20](../DESIGN.md#4920-antigravity-cli-over-https-1246) is the design.
