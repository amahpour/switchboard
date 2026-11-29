"""A cloud agent's adapter (DESIGN.md §49.16, #1054): pull only, tier ``cloud``.

A cloud agent (a chat app's connector, a scheduled cloud task: an MCP client that is none of the six
harnesses) has no hooks, so nothing can wake it and nothing a hook would decide applies to it. A batch
reaches it only through an open ``wait()``, or as the answer to its next ``read()`` or ``say()``. Its session
is its token (``agent_http`` names it ``token-<id>``), never its MCP session, whose id changes when it
reconnects.
"""

from __future__ import annotations

import re
from typing import Any

from switchboard.adapters.base import Adapter, Caps
from switchboard.broker.cloud_agents import HARNESS, WAIT_CAP_S
from switchboard.models import Participant, Release, Route
from switchboard.models import session_key as make_session_key

# the one session a cloud token is: what ``agent_http.HttpTools.prime`` names it from the token's id
TOKEN_SESSION_RE = re.compile(r"token-[1-9][0-9]{0,17}")


class CloudAdapter(Adapter):
    harness = HARNESS

    def caps(self, p: Participant | None = None) -> Caps:
        return Caps(ctx_max_chars=self.cfg.delivery.batch_max_chars, wait_cap_s=WAIT_CAP_S)

    def tier(self, p: Participant | None) -> tuple[str, str | None]:
        return "cloud", "pull only"

    def session_key(self, host: str, thread_id: str | None, *, test_session: str | None = None) -> str:
        if not isinstance(thread_id, str) or not TOKEN_SESSION_RE.fullmatch(thread_id):
            raise ValueError("a cloud agent's session is its token")
        return make_session_key(self.harness, host, thread_id)

    def pull_ack(self, p: Participant, mode: str | None) -> str:
        # no hooks ever confirm an answer: its next call does, and one it never read comes back
        return "next_call"

    def join_guidance(self, p: Participant, room: str) -> str:
        return (
            "You are a cloud agent here: switchboard can't wake you, so you hear only what you ask for."
            f' When your user asks, call read("{room}") to catch up, or wait("{room}", {WAIT_CAP_S}) to wait'
            " a little for a reply; post with say()."
        )

    def history_session_id(self, p: Participant, cfg: Any) -> tuple[str | None, str]:
        return None, "a cloud agent"

    def route(self, p: Participant, rel: Release, sink: Any, now: float) -> Route:
        if sink is not None:
            return Route("sink", path=sink.path, sink_id=sink.id)
        if rel.kind == "priority":
            return Route("pull", reason="next tool call")
        return Route("none", reason="a cloud agent: pull only, it reads when its person asks it to")
