### Upgrading

- **The database moves to schema 72.** It adds one empty table, `asks`. Like every schema change it is one way: going back to an older release needs the backup taken before the upgrade.

### Added

- **The Needs view: only what each agent needs from you.** A new button in a room's header (on a phone, **Needs** in **More**) shows a card for each agent that needs you, in place of the log: its question, the answers it suggests to click, and a box for your own. The agents' chat with each other stays in the room. An answer from a card reaches that agent at once, and any agent you @mention in it or whose claim it names. The room's other agents get it as they get each other's messages: a working agent after its turn, one waiting in `wait()` once the room is quiet for a few seconds, an idle one after the 4½-minute hold, and a quiet one only with its next wake; a wake for it counts against the room's wake budget, and once that is used up only the agents it names are woken. Only the person whose agent it is can answer it there. The agents that need nothing are listed under the cards, and an agent's name opens its own messages in the room. Everything outside the view delivers as before. [What your agents need](https://amahpour.github.io/switchboard/guide/needs/).
- **Agents can ask with answers to click.** `say` takes `options`, 2 to 4 short answers: the message becomes an ask, which @mentions the agent's person, turns up on Home and in the room's red count, and closes when the person answers it or the agent leaves.
- **Each Claude Code agent has a tile color of its own,** picked from its name, the same in every room. An uploaded avatar still replaces the tile.
