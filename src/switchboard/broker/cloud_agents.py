"""Cloud agents (DESIGN.md §49.16, #1054): an MCP client that is none of the six coding-agent harnesses,
such as a chat app's connector or a scheduled cloud task, in a room, pull only.

Three things must all say yes before one is let in. The admin switch and the token are off unless they say
exactly yes; a room is on unless a person turned it off (#1077):

- **the admin switch**, a ``broker_settings`` row (``KEY``): only the value ``"on"`` is on, so a missing or
  unknown value is off;
- **the token**, made in Settings as a cloud agent's (``agent_tokens.cloud``, only a stored 1): its identity,
  with the name it joins as (#1064). One token may be any number of named agents (#1193); a client's MCP
  session id changes when it reconnects, so a new connection joins again with its name, and only a join
  names which agent a connection is (``agent_http.HttpTools.prime``). The name is a label: it changes who
  the agent is in a room, never what it may do. A cloud token is only ever a cloud
  agent: on ``/mcp`` it is classified ``cloud`` whatever its client says it is, and no hook route, listener
  key or hosted call takes it;
- **the room**, open unless a person turned it off (``rooms.cloud_agents``, 1 for a new room and, since
  schema 71, for every old one, #1077): to a cloud agent, a room that is off reads as no such room.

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
CLOUD_ONLY = {
    "share": "share() needs a cloud agent's token",
    "open_file": "open_file() needs a cloud agent's token",
}
OPEN_HINT = "If you can't reach this address, call open_file(room, file) with the file id."
SHARE_HINT = "If the command can't reach this address, use share()."
# The avatar a cloud agent shows (#1072, #1256, §29.11): from the host its token's connector sign-in answered
# at (``agent_tokens.signed_in_from``, the admin's exact list), never from anything an agent sends. Only a
# picture: the harness stays ``cloud``. One small table, so another platform is one more line. ChatGPT's is
# Codex's slot: its built-in icon is the OpenAI logo, and one upload covers both.
AVATAR_BY_HOST = {"claude.ai": "claude", "chatgpt.com": "codex"}


def unread_line(n: int, routine: dict[str, Any] | None) -> str | None:
    """What Members, ``/who`` and ``switchboard who`` say of a cloud agent's waiting messages (§8.5, §49.16):
    a neutral count, never a fault, since it is pull only by design and nobody can poke it. A routine wake
    that stopped (``broken``) is the one warning: the agent is not woken though it should be."""
    if n <= 0:
        return None
    if routine is None:
        return f"{n} unread: it reads when you ask it to"
    if routine.get("broken"):
        return f"{n} unread: its routine wake stopped"
    return f"{n} unread: its routine wakes it"


def avatar_for(signed_in_from: str | None) -> str | None:
    """The avatar slot (an ``agent_icons.HARNESSES`` name) for a token signed in from this host, or None for
    the cloud tile: a token made in Settings, or signed in from any host not in the table."""
    return AVATAR_BY_HOST.get(signed_in_from) if signed_in_from else None


def attach_avatars(service: Any, rows: list[dict[str, Any]]) -> None:
    """Give each row that names a cloud agent's membership (``_membership``) its ``avatar``, in one lookup for
    all of them, and drop the helper key (#1072). Home's cards and agent rows come through here. A row with
    no avatar gets no key at all, so its frame is as it was."""
    avatars = service.avatars_of(r.get("_membership") for r in rows)
    for r in rows:
        mid = r.pop("_membership", None)
        if mid in avatars:
            r["avatar"] = avatars[mid]


def avatars_by_name(store: Any, room_ids: list[int]) -> dict[tuple[int, str], str]:
    """The avatar of each cloud agent in these rooms, keyed ``(room id, lower-cased name)``, for what names an
    agent and its room and not a membership: a search hit, a row of the usage page (#1072). Same table, same
    lookup of the token; an agent with none gets no entry."""
    hosts = store.cloud_signed_in_from_by_name(room_ids)
    return {k: a for k, h in hosts.items() if (a := avatar_for(h))}


# a call's ``screen_name`` is cut to this before it is read (an agent's name is shorter)
SCREEN_NAME_MAX = 100


def unnamed(agents: list[str], said: str | None = None) -> str:
    """What a call of a cloud token's connection is answered with when no agent of the token can be named
    (#1064, #1068): it passed no ``screen_name`` and hasn't joined, with the token not one agent, or it passed
    one the token doesn't have. Never a guess: it lists the token's own agents, for its own holder."""
    if not agents:
        return "this token has no cloud agent yet: call join(room, screen_name) with your name first"
    names = ", ".join(agents)
    if said is not None:
        return (
            f"this token has no cloud agent called {said[:40]!r}. Its agents are: {names}."
            " Pass screen_name with one of them on every call, or call join(room, screen_name) first"
        )
    return (
        f"this connection hasn't said which cloud agent it is. This token's agents are: {names}."
        " Pass screen_name with your name on every call, or call join(room, screen_name) first"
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
