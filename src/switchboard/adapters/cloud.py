"""A cloud agent's adapter (DESIGN.md §49.16, #1054): pull only, tier ``cloud``.

A cloud agent (a chat app's connector, a scheduled cloud task: an MCP client that is none of the six
harnesses) has no hooks, so nothing can wake it and nothing a hook would decide applies to it. It has no
``wait()`` either (#1061). A batch reaches it only as the answer to its next ``read()`` or ``say()``.
Its session is its token and the name it joined with (#1064): ``agent_http`` names it ``token-<id>:<name>``,
never by its MCP session, whose id changes when it reconnects. One token may be up to ``MAX_AGENTS`` such
agents; the name is a label its person's own agent picks, and changes nothing it may do.
"""

from __future__ import annotations

import re
from typing import Any

from switchboard.adapters.base import Adapter, Caps
from switchboard.broker.cloud_agents import HARNESS
from switchboard.models import Participant, Release, Route
from switchboard.models import session_key as make_session_key

# a cloud agent's session (#1064): its token's id and the name it joined with, which ``agent_http`` names it
TOKEN_SESSION_RE = re.compile(r"token-([1-9][0-9]{0,17}):([a-z][a-z0-9_-]{0,23})")
MAX_AGENTS = 20  # named agents a cloud token may be at once (#1064; 5 until #1193)
TOO_MANY = (
    f"this cloud agent's token is {MAX_AGENTS} agents already, each in a room under its own name: join as one"
    " of them, or leave() every room as one first"
)


def thread(token_id: int, name: str) -> str:
    """The session of the cloud agent ``name`` of token ``token_id``: what its key ends with."""
    rest = f"token-{int(token_id)}:{name}"
    if not TOKEN_SESSION_RE.fullmatch(rest):
        raise ValueError("not a cloud agent's name")
    return rest


def token_prefix(host: str, token_id: int) -> str:
    """What the session key of every agent of token ``token_id`` on ``host`` starts with."""
    return make_session_key(HARNESS, host, f"token-{int(token_id)}:")


def name_of_thread(rest: str | None) -> str | None:
    """The agent's name of a cloud session (``thread``'s answer), or None."""
    m = TOKEN_SESSION_RE.fullmatch(rest or "")
    return m.group(2) if m else None


def name_of(session_key: str) -> str | None:
    """The agent's name a cloud session key ends with, or None for a key that isn't one."""
    return name_of_thread(session_key.partition(":")[2])


class CloudAdapter(Adapter):
    harness = HARNESS
    parkable = False  # pull only by design: what waits for it is unread, never a fault (#1083)

    def caps(self, p: Participant | None = None) -> Caps:
        return Caps(ctx_max_chars=self.cfg.delivery.batch_max_chars, wait_cap_s=0)  # no wait() to cap

    def tier(self, p: Participant | None) -> tuple[str, str | None]:
        return "cloud", "pull only"

    def session_key(self, host: str, thread_id: str | None, *, test_session: str | None = None) -> str:
        if not isinstance(thread_id, str) or not TOKEN_SESSION_RE.fullmatch(thread_id):
            raise ValueError("a cloud agent's session is its token and its name")
        return make_session_key(self.harness, host, thread_id)

    def join_conflict(self, store: Any, thread_id: str | None, host: str) -> str | None:
        """A name past the cap on one token is refused (#1064): its agents are the names it is in a room as
        now. The join runs with no await between this and the membership it makes, so two joins can't both
        pass."""
        m = TOKEN_SESSION_RE.fullmatch(thread_id or "")
        if m is None:
            return None  # session_key() refuses it
        names = {a["name"] for a in store.cloud_agents_of(token_prefix(host, int(m.group(1))))}
        if m.group(2) not in names and len(names) >= MAX_AGENTS:
            return TOO_MANY
        return None

    def pull_ack(self, p: Participant, mode: str | None) -> str:
        # no hooks ever confirm an answer: its next call does, and one it never read comes back
        return "next_call"

    def join_guidance(self, p: Participant, room: str) -> str:
        return (
            "You are a cloud agent here: switchboard can't wake you, so you hear only what you ask for."
            f' When your user asks, call read("{room}") to catch up; post with say().'
            " If read() says nothing is new, end your turn: don't read again."
            f" Pass screen_name={p.session_key.rsplit(':', 1)[-1]!r} (the name you joined as) on every call,"
            " because your connection may not keep who you are."
        )

    def history_session_id(self, p: Participant, cfg: Any) -> tuple[str | None, str]:
        return None, "a cloud agent"

    def route(self, p: Participant, rel: Release, sink: Any, now: float) -> Route:
        if rel.kind == "priority":
            return Route("pull", reason="next tool call")
        return Route("none", reason="a cloud agent: pull only, it reads when its person asks it to")
