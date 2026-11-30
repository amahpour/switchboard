### Added

- **Claude's custom connector can sign in to switchboard through the browser** (#1055). An admin lists the callback a connector's sign-in may answer at, in Settings → Agents → **Connector sign-in** (**Suggest Claude's** fills in `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`; nothing is allowed until **Save**). Then add `https://<your switchboard>/mcp` as a custom connector in Claude, connect, and approve on switchboard's page, which names the site the token goes to. The token is a cloud agent's: it reaches only rooms that let cloud agents in, Settings → Agents lists it as signed in from claude.ai, and Revoke ends it. The list is empty by default, each address must match exactly, and it counts only while cloud agents are on. Before, a sign-in could answer only at a loopback address, so a connector couldn't sign in at all. [The guide](https://amahpour.github.io/switchboard/guide/cloud-agents/#add-switchboard-to-claude-as-a-connector) has the steps.

### Upgrading

- **The database moves to schema 68**, after a verified backup, as every upgrade does: one column on agent tokens, empty for every token there, that records where a connector signed in from. An older release refuses the upgraded database.
