"""Cloud agents (DESIGN.md §49.16, #1054): an MCP client that is none of the six coding-agent harnesses,
such as a chat app's connector or a scheduled cloud task, in a room, pull only.

Three things must all say yes before one is let in, and each is off unless it says exactly yes:

- **the admin switch**, a ``broker_settings`` row (``KEY``): only the value ``"on"`` is on, so a missing or
  unknown value is off;
- **the token**, made in Settings as a cloud agent's (``agent_tokens.cloud``, only a stored 1): its identity,
  with the name it joins as (#1064). One token may be up to five named agents; a client's MCP session id
  changes when it reconnects, so a new connection joins again with its name, and only a join names which
  agent a connection is (``agent_http.HttpTools.prime``). The name is a label: it changes who the agent is in
  a room, never what it may do. A cloud token is only
  ever a cloud agent: on ``/mcp`` it is classified ``cloud`` whatever its client says it is, and no hook
  route, listener key or hosted call takes it;
- **the room**, which a person opted in (``rooms.cloud_agents``): to a cloud agent, any other room reads as
  no such room.

It is pull only: no hook, no listener, no wake, and no ``wait()``: a held call is a model turn for nothing
while the room is quiet (#1061). It hears through ``read()`` and what ``say()`` answers.
Its text is an agent's (``sender_kind='agent'``), never a person's.
Turning either switch off ends the cloud agents' memberships it covers at once (``end``), and every call
checks both switches again, so nothing that was let in outlives a no.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from switchboard.broker.app import BrokerState
    from switchboard.models import AgentTokenRow, Room

HARNESS = "cloud"  # a cloud agent's participants: never a harness a client can claim (``agent_http.CLIENTS``)
KEY = "cloud_agents"  # the admin switch's ``broker_settings`` row
ON = "on"
# what a membership a switch ended says (``agents.ENDED_WHY``), and the room's leave line
ENDED = "cloud_off"
OFF = "cloud agents are off on this switchboard: an admin turns them on in Settings, Agents"
# what a cloud agent's wait() is answered with (#1061): the tool isn't listed for it either
NO_WAIT = (
    "a cloud agent has no wait(): it hears with read(), when its person asks it to or a routine wakes it."
    " End your turn."
)
# what a call of a cloud token's connection that hasn't joined is answered with, when the token is several
# agents or none (#1064): only a join names which agent a connection is
UNNAMED = (
    "this connection hasn't said which cloud agent it is: call join(room, screen_name) with your name first."
    " A cloud agent's token may be several agents, each joining with its own name"
)
NOT_CLOUD = (
    "this token is a coding agent's, not a cloud agent's: a person makes a cloud agent's token in Settings,"
    " Agents, with Cloud agent ticked"
)


def enabled(store: Any) -> bool:
    """The admin switch: on only when its row says exactly ``"on"`` (a missing or unknown value is off)."""
    return store.setting_get(KEY) == ON


def room_open(store: Any, room: "Room") -> bool:
    """Whether a cloud agent may be in ``room`` now: the admin switch and the room's own, both on."""
    return room.cloud_agents is True and enabled(store)


def is_cloud(token: "AgentTokenRow | None") -> bool:
    return token is not None and token.is_cloud


def set_enabled(state: "BrokerState", on: bool, by: str) -> int:
    """Turn the admin switch on or off. Off ends every cloud agent's membership; how many ended."""
    state.store.setting_set(KEY, ON if on else "off")
    state.store.add_event("cloud_agents", data={"what": "admin", "on": on, "by": by})
    return 0 if on else end(state, None)


def end(state: "BrokerState", room_id: int | None) -> int:
    """End the cloud agents' memberships of one room (``room_id``) or of every room (None), each with a leave
    line in its room: a switch said no. How many ended."""
    return state.service.end_cloud(room_id, ENDED)
