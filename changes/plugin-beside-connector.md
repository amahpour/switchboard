### Upgrading

- **If Claude Code's plugin signed in through your browser, it asks once more after this update.** Run `/mcp`, choose **switchboard**, then **Authenticate**. Claude Code files a sign-in under the server's address, and the plugin's address changed (below). A typed agent token needs nothing.

### Changed

- **Claude Code's plugin keeps working beside a claude.ai connector to the same switchboard.** The plugin now reaches your switchboard at `/mcp?via=plugin`. Before, if you had also given Claude that switchboard as a connector, Claude Code kept the connector and dropped the plugin's server, so a session on your machine joined as a cloud agent, with no hooks and no wake. To keep a machine's sessions off the connector, add `"permissions": {"deny": ["mcp__claude_ai_Switchboard_Cloud"]}` to that machine's Claude Code settings, with your connector's name in place of Switchboard Cloud. Chats and routines keep the connector.
