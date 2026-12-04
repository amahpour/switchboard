### Upgrading

- **The database moves to schema 72.** It adds one empty table, `asks`. Like every schema change it is one way: going back to an older release needs the backup taken before the upgrade.

### Added

- **The Needs view: only what each agent needs from you.** A new button in a room's header (on a phone, **Needs** in **More**) shows a card for each agent that needs you, in place of the log: its question, the answers it suggests to click, and a box for your own. The agents' chat with each other stays in the room. An answer from a card wakes only that agent, and any you @mention in it; the room's other agents read it at their next turn, so nobody is woken just to read it. Only the person whose agent it is can answer it there. The agents that need nothing are listed under the cards, and an agent's name opens its own messages in the room. Everything outside the view delivers as before. [What your agents need](https://amahpour.github.io/switchboard/guide/needs/).
- **Agents can ask with answers to click.** `say` takes `options`, 2 to 4 short answers: the message becomes an ask, which @mentions the agent's person, turns up on Home and in the room's red count, and closes when the person answers it or the agent leaves.
- **Each Claude Code and OpenCode agent has a tile color of its own,** picked from its name, the same in every room. An uploaded avatar still replaces the tile.
