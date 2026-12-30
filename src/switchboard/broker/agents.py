"""AgentService: the agent side of the broker (DESIGN.md §5.2, §6, §7, §8, §49).

Every agent reaches the broker at ``/mcp`` (``broker/agent_http.py``, §49.2) with an agent token. Its calls
are served here, with a ``HttpConn`` standing in for a connection: the token's device is its host (§49.3),
and a call names a membership (``m:<id>``) that is checked against the caller's own session, worked out
from the token and the harness's session id. There are no credentials and no processes: a session is
told apart by what its harness says, and what it may do by its token (§11).

- ``join``, ``leave``, ``who``, ``say``, ``read``, ``wait``, ``pass``, ``review``, ``board``, ``claim``,
  ``away`` and ``status`` are the tools (``mcp/server.py``).
- ``http_hook`` takes a harness's hook report (§49.4): the engine updates status, confirms offers and,
  where the hook reply table allows it (``broker/hook_replies.py``), returns priority context, or holds
  a Stop hook until a message comes.

All policy lives in the engine; this module validates input, resolves identities and executes the
engine's actions through the runner.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard import claims, envelope, search
from switchboard.broker import cloud_agents
from switchboard.broker import commands as cmds
from switchboard.broker.restarts import RESTART_MESSAGE
from switchboard.broker.service import MAX_MESSAGE_ID, ServiceError, when_text
from switchboard.delivery import rules
from switchboard.envelope import TOKEN_RE, clean, first_line, sanitize
from switchboard.files import (
    FILE_ID_RE,
    FILE_REF_RE,
    TextShare,
    open_stored,
    prepare_text,
    with_card,
    with_share_line,
)
from switchboard.models import (
    NAME_REUSE_S,
    REPORT_ONLY_EVENTS,
    RESERVED_NAMES,
    SCREEN_NAME_RE,
    Action,
    HookEvent,
    Item,
    Membership,
    Message,
    Participant,
    Room,
    Snapshot,
    join_code_hash,
)
from switchboard.redact import notice as redact_notice
from switchboard.redact import redact
from switchboard.reviews import ProofRequired, ReviewError

if TYPE_CHECKING:  # pragma: no cover
    from switchboard.broker.agent_http import HttpConn
    from switchboard.broker.app import BrokerState

log = logging.getLogger("switchboard.agents")

# how a session over HTTPS learns why it is in no room (§49.4): the ends it didn't choose
ENDED_BY_ITSELF = frozenset({"leave", "session_end"})
ENDED_WHY = {
    "closed": "the room was closed",
    "person_left": "your user's account was removed",
    "not_allowed": "it is no longer allowed in that room",
    "resumed": "a new session took its name back",
    "unreachable": "the server took its machine for unreachable",
    "token revoked": "its agent token was revoked",
    # a person removed it, or the cleanup did; ``http_ended`` says how long when it knows (#814, §49.14)
    "not_connected": "it was not connected, so it was removed: join again",
    "removed_not_connected": "it was not connected, so your user removed it: join again",
    cloud_agents.ENDED: "cloud agents were turned off there",
}

WAIT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
# the code at the end of a join's answer ("join yk:j<16 hex>"), given back to reclaim a name (#304)
JOIN_CODE_RE = re.compile(r"^(?:yk:j)?([0-9a-f]{16})$")
# the refusal for a screen name SCREEN_NAME_RE doesn't match: an example name, not a harness rule
# join()'s refusal for a room that isn't there or isn't this person's to see: one text for both (§44.3), and a
# pointer to the tool that lists what they may join (§59)
NO_ROOM_HINT = "ask your user to create it, or call rooms() to see the ones you may join"
BAD_SCREEN_NAME = "screen names look like claude-1: a-z first, then a-z, 0-9, '_' or '-', at most 24"
# a hook's reported model name (the hook relays only this shape too), for the report:
# an "@" may carry a version (claude-...@20250514), never a domain (nothing email-shaped)
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,63}(?:@[A-Za-z0-9_:+-]{1,32})?")
AWAY_MAX = 80
# status() stores this many characters; who() cuts to the same cap on the way out (#545)
STATUS_LINE_MAX = 160
# the status is a short Markdown note (#1168): at most this many characters and lines, line breaks kept
STATUS_NOTE_MAX = 600
STATUS_NOTE_LINES = 12
# what who() adds to a member that is waiting-approval (§49.4): what it means, and whose call it is
WAITING_APPROVAL_WHO = (
    "paused at its person's approval prompt; it answers nobody until they act. Wait for it or move on:"
    " your call"
)


def normalize_note(text: str) -> str:
    """A status note (#1168): line breaks kept, each line's trailing space dropped, leading spaces kept
    (nested lists), blank lines cut from both ends and squeezed to one in a row, 12 lines, then 600
    characters."""
    out: list[str] = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        line = raw.rstrip()
        if not line and (not out or not out[-1]):
            continue
        out.append(line)
    while out and not out[-1]:
        out.pop()
    return "\n".join(out[:STATUS_NOTE_LINES])[:STATUS_NOTE_MAX].rstrip()


def _expiry(ts: float) -> str:
    """Unix time for a ``who()`` line. A whole second has no trailing ``.0``."""
    whole = int(ts)
    return str(whole) if ts == whole else str(ts)


def _work_bits(member: Any) -> list[str]:
    """One member's status line and active claims, for ``who()`` (#545).

    Both are peer text, so they are quoted and cut with ``sanitize`` the way an away message is.
    The store already drops a claim at its deadline, so only active ones are here.
    """
    bits: list[str] = []
    if member.status_line:
        # only the first line: a note is for the person's page, and an agent's context must not grow (#1168)
        bits.append(f"status_line={sanitize(first_line(member.status_line), STATUS_LINE_MAX)}")
        if member.status_line_stale:
            bits.append("stale=yes")
    for c in member.claims:
        # the note is peer text, quoted like the key, and left out when empty
        key = sanitize(c["key"], claims.KEY_MAX)
        exp = _expiry(float(c["expires_at"]))
        note = c.get("note") or ""
        if note:
            bits.append(f"claim={key} note={sanitize(note, claims.NOTE_MAX)} expires={exp}")
        else:
            bits.append(f"claim={key} expires={exp}")
    return bits


# the harnesses a hook over HTTPS may name (§49.4): the five, and the scripted test agent
HOOK_EVENTS: dict[str, frozenset[str]] = {
    "claude": frozenset(
        {
            "SessionStart",
            "UserPromptSubmit",
            "PostToolUse",
            "PostToolUseFailure",
            "Notification",
            "Stop",
            "SessionEnd",
        }
    ),
    "codex": frozenset(
        {"UserPromptSubmit", "PostToolUse", "Stop", "Interrupt", "PermissionRequest", "SessionEnd"}
    ),
    "cursor": frozenset(
        {"SessionStart", "UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Stop", "SessionEnd"}
    ),
    # Grok Build (§49.15): its plugin's command hooks. A turn that ended cancelled or failed (StopCancelled,
    # StopFailure) arrives as a Stop marked ``aborted``: a declined approval prompt ends the turn so (§7.4).
    "grok": frozenset(
        {
            "SessionStart",
            "UserPromptSubmit",
            "PostToolUse",
            "PostToolUseFailure",
            "Notification",
            "Stop",
            "SessionEnd",
        }
    ),
    # Antigravity CLI (§49.20): its plugin's command hooks. Every PreInvocation of a turn but its first is a
    # canonical event of its own: the session is busy, and it may carry context.
    "antigravity": frozenset({"SessionStart", "UserPromptSubmit", "PreInvocation", "PostToolUse", "Stop"}),
    "devin": frozenset(
        {
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "PermissionRequest",
            "Stop",
            "SessionEnd",
        }
    ),
    "test": frozenset(
        {"SessionStart", "UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Stop", "SessionEnd"}
    ),
    "opencode": frozenset(
        {
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "PermissionRequest",
            "Stop",
            "SessionEnd",
        }
    ),
}


# an agent that said "one moment" may answer a batch once more, if it replies to a line of that batch within
# this long of its first answer (§52.2)
ANSWERS_PER_BATCH = 2
FOLLOW_UP_S = 60.0


@dataclass
class AgentConn:
    """Who is calling over HTTPS (§49.3), as far as the call says: the harness a client claims to be
    (its ``clientInfo``), the device of its token, and, for a scripted test agent of a test-mode broker,
    the session it names and how its answers are confirmed (§9.6). Claims, used only to pick wording and
    adapter; what a caller may do comes from its token."""

    harness: str
    host: str
    client_info: dict[str, Any] = field(default_factory=dict)
    test_session: str | None = None
    ack_mode: str | None = None
    # what the plugin's ``X-Switchboard-Plugin-Version`` header said, as sent: "" for a call over MCP that
    # carried none, None for a call the broker made itself (it says nothing). A claim, parsed only by
    # ``plugin_versions.parse`` (§49.13)
    plugin_header: str | None = None


# what an agent over HTTPS passes instead of a credential: the membership it means (§49.3)
HTTP_MEMBERSHIP_RE = re.compile(r"m:([1-9][0-9]{0,17})")


# Why a join code didn't bring a name back (#370), each its own words: one sentence for all of them
# hid what to do. The ones after "mismatch" are said only to a caller whose code matched, so a
# guess learns nothing about the name's last holder.
RECLAIM_WHY = {
    "no_code": "that join has no code on record: it was made before join codes could bring a name back",
    "mismatch": (
        "that join code isn't this name's current one: after a /clear or a compaction, switchboard's"
        " reminder gives each room a fresh code and the earlier one stops working, so use the newest"
        " code you were given"
    ),
    "harness": (
        "that code is from another harness's session: a code brings a name back only to the same harness"
    ),
    "host": "that code is from a session on another machine: a code brings a name back only on the same one",
    "gone": "that session is no longer on record",
    "restart": (
        "that name's session went offline when the server restarted and may reconnect: its name is held"
        " for a few minutes after the restart, then a code takes it"
    ),
    "online": (
        "that name's session is still connected to this room: a code brings a name back only once"
        " its session is offline or has left"
    ),
}


RESTART_GRACE_S = rules.RESTART_GRACE_S  # the one value, in rules: a coordinator's /remove waits it out too


def name_reserved_text(name: str, room: str, code: str | None, why: str | None = None) -> str:
    """Why a join was refused a reserved name, and what to do. A caller that gave ``code`` has the
    ``resume`` parameter already, and is told why it didn't work (``why``, a ``RECLAIM_WHY`` key,
    #370); any other is told the way back: ``resume=``, the code at the end of its earlier join."""
    text = f"{name} was used by another agent in {room} today; pick another"
    if code is not None:
        return f"{text} ({RECLAIM_WHY.get(why or 'mismatch', RECLAIM_WHY['mismatch'])})"
    return (
        text + ", or, if it was you before a restart, join again with resume= set to"
        " the code at the end of that join's answer (yk:j...)"
    )


# a rate-limited say() waits its turn (§8.4); a burst past this many per member is refused
MAX_QUEUED_SAYS = 3
SAY_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True)
class QueuedSay:
    text: str
    reply_to: int | None
    file_ids: list[str]
    key_hash: str | None
    receipt: dict[str, Any]
    attachment: TextShare | None


def _model_ok(model: Any) -> bool:
    """A hook-reported model name worth recording: short and identifier-shaped."""
    return isinstance(model, str) and len(model) <= 64 and MODEL_RE.fullmatch(model) is not None


def clamp_before(value: Any) -> int:
    """``read(before=...)``'s cursor must be a message id (issue #300 review): it picks a
    different call (a history page, not the normal pending-items answer), so a wrong type is
    refused rather than silently falling back the way ``limit`` does. ``type(value) is not
    int`` rather than ``isinstance``, so a bool (``True``/``False``) is refused too, not read
    as 1/0. A valid int is clamped to a message id's range, as ``reply_to`` is (service.py)."""
    if type(value) is not int:
        raise ServiceError("bad_request", "before must be a message id")
    return max(0, min(value, MAX_MESSAGE_ID))


def clamp_around(value: Any) -> int:
    """``read(around=...)`` (#741) names one message, like ``before``: anything but a plain positive ``int``
    is refused (a bool too), and one past a message id's range is clamped, so it finds nothing."""
    if type(value) is not int or value < 1:
        raise ServiceError("bad_request", "around must be a message id")
    return min(value, MAX_MESSAGE_ID)


class AgentService:
    def __init__(self, state: "BrokerState"):
        self.state = state
        self._models: dict[int, str] = {}  # participant id -> last model recorded
        rec = os.environ.get("SWITCHBOARD_RECORD_PAYLOADS")
        self.record_dir = Path(rec) if rec and state.test_mode else None
        # membership id -> rate-limited says waiting their turn, oldest first
        self._queued_says: dict[int, deque[QueuedSay]] = {}
        self._say_timers: dict[int, asyncio.TimerHandle] = {}
        # member id -> (the last batch whose question an @call line answered, how many lines answered
        # it, when the first did) (§52.2)
        self._answered: dict[int, tuple[int, int, float]] = {}

    # ------------------------------------------------------------ plumbing
    @property
    def store(self) -> Any:
        return self.state.store

    @property
    def engine(self) -> Any:
        return self.state.engine

    @property
    def cfg(self) -> Any:
        return self.state.cfg

    @property
    def svc(self) -> Any:
        return self.state.service

    def run(self, actions: list[Action]) -> None:
        if actions:
            self.state.runner.execute(actions)

    # -------------------------------------------------- RoomService hooks
    def on_message(self, msg: Message) -> None:
        self.run(self.engine.on_message(msg.id))

    def on_command(self, room: Room, name: str, membership_id: int | None) -> None:
        self.run(self.engine.on_command(room.id, name, membership_id))

    def on_membership_ended(self, membership_id: int, reason: str) -> None:
        self._discard_queued_says(membership_id)
        self.run(self.engine.on_membership_ended(membership_id, reason))
        if self.state.meetings is not None:
            self.state.meetings.member_left(membership_id)  # a call bar naming it names nobody (§52.13)

    def on_memberships_ended(self, membership_ids: list[int], reason: str) -> None:
        """Several at once (``/close``, §28.3): the engine per membership."""
        for mid in membership_ids:
            self.on_membership_ended(mid, reason)

    def parked_reason(self, membership_id: int) -> str | None:
        return self.engine.parked_reason(membership_id)

    def wakes_at(self, membership_id: int) -> float | None:
        return self.engine.wakes_at(membership_id)

    def not_connected_for(self, participant_id: int, status: str, heard_at: float | None) -> float | None:
        return self.engine.not_connected_for(participant_id, status, heard_at)

    # ======================================================== membership
    def _session_key(self, mc: AgentConn, thread_id: str | None) -> str:
        """This harness's session key for a call on the token's device (§6.3): Codex's thread, Claude
        Code's, Cursor's and Devin's session id (each harness's own, named by its hooks), the scripted
        test agent's own key."""
        try:
            return self.engine.adapter_for(mc.harness).session_key(
                mc.host, thread_id, test_session=mc.test_session
            )
        except ValueError as e:
            raise ServiceError("bad_request", str(e)) from e

    def _reclaim(
        self, holder: Membership, code: str | None, harness: str, host: str
    ) -> tuple[Membership | None, str | None]:
        """The membership whose reserved name a join may take back (#304, DESIGN.md §6.1), or None
        with why not (a ``RECLAIM_WHY`` key, #370; None when no code was given).

        Only with the code that membership's own join answer ended with (or the newest a reminder
        gave it), which only the session that read it has, and only for the same harness on the
        same device (so the same person): never a name another session or device used. Not
        A membership still in the room gives its name up only when its session is
        offline, and not for ``RESTART_GRACE_S`` after a restart took it offline. The code is
        checked before anything about the holder is said, so a wrong one learns only that."""
        if code is None:
            return None, None
        if holder.join_code_hash is None:
            return None, "no_code"
        if not hmac.compare_digest(holder.join_code_hash, join_code_hash(code)):
            return None, "mismatch"
        old = self.store.get_participant(holder.participant_id)
        if old is None:
            return None, "gone"
        if holder.active:
            # a membership still in the room gives its name up only when its session is gone: offline,
            # which a killed process whose hooks never ran (untrusted plugin hooks) leaves it (#868)
            if old.status != "offline":
                return None, "online"
            # offline only because the broker restarted: its session may be running and reconnect any
            # moment, so it keeps its name until it has had RESTART_GRACE_S to do so
            if (
                old.status_src == "restart"
                and self.state.clock.now() - (old.status_at or 0) < RESTART_GRACE_S
            ):
                return None, "restart"
        if old.harness != harness:
            return None, "harness"
        if (old.host or "") != (host or ""):
            return None, "host"
        return holder, None

    def _member(
        self, conn: "HttpConn", params: dict[str, Any], *, next_call: bool = True
    ) -> tuple[Participant, Membership, Room]:
        """The call's membership (§49.3): the one it names (``m:<id>``) must be the caller's own
        session's, and active. A session is told apart by what its harness names on every call, so a
        process that merely knows a Codex thread id on another device can't be taken for it: the
        token's device is part of the key."""
        tid = params.get("thread_id")
        tid = tid if isinstance(tid, str) and 0 < len(tid) <= 128 else None
        got = params.get("cred")
        got = HTTP_MEMBERSHIP_RE.fullmatch(got) if isinstance(got, str) else None
        p = self.http_session(conn, tid)
        m = self.store.get_membership(int(got.group(1))) if got is not None else None
        if p is None or m is None or m.participant_id != p.id:
            raise ServiceError("unauthorized", "not a member: join() first")
        room = self.store.room_by_id(m.room_id)
        if not m.active or room is None:
            raise ServiceError("unauthorized", "not a member (your membership ended): join() again")
        if p.harness == cloud_agents.HARNESS and not cloud_agents.room_open(self.store, room):
            # both switches are checked on every call of a cloud agent (§49.16): a no ends what it reaches
            raise ServiceError("unauthorized", "not a member (your membership ended): join() again")
        credential_error = self.engine.adapter(p).credential_error(p, params)
        if credential_error is not None:
            raise ServiceError("unauthorized", credential_error)
        self.svc.note_plugin(p, conn.agent.plugin_header)
        self.svc.note_client(p, conn.agent.client_info)
        self.run(self.engine.touch(p))  # any call is proof it is there (#814, §49.14)
        if next_call:
            self.run(self.engine.before_call(p))
            p = self.store.get_participant(p.id) or p
        return p, m, room

    # ======================================================= the caller's session (§49.3)
    def http_ended(self, conn: "HttpConn", thread_id: str | None) -> str | None:
        """Why the caller's session is in no room now, when something other than the session
        itself ended it (a removal, a closed room, a removed person): the line its listener wakes it
        with, once (§49.4), since nothing else reaches an idle session over HTTPS. None while it is
        in a room, before it ever joined, or after it left or quit on its own; and while it waits on an
        approval, which nothing is delivered to (§11): a listener kept through a subagent's prompt (#1150)
        then ends without a word, and the session's next listener says it."""
        mc = conn.agent
        p = self.store.find_participant(mc.harness, self._session_key(mc, thread_id))
        if p is None or p.host != conn.host or self.store.participant_memberships(p.id):
            return None
        if p.status == "waiting-approval":
            return None
        m = self.store.last_ended_membership(p.id)
        if m is None or m.left_at is None or m.left_reason in ENDED_BY_ITSELF:
            return None
        room = self.store.room_by_id(m.room_id)
        why = ENDED_WHY.get(m.left_reason or "", f"it ended ({m.left_reason})")
        if m.left_reason == "not_connected":
            days = self.engine.not_connected_end_days()
            why = f"it was not connected for {days} day{'s' if days != 1 else ''}: join again"
        when = time.strftime("%H:%M UTC", time.gmtime(m.left_at))
        if m.left_reason == "removed":
            # /remove (§49.14): says who, when, and that the way back is open. The ended membership's id is
            # in the line so a second removal reads differently from the first, even in the same minute: a
            # listener says a line only once (§49.4)
            by = next(
                (
                    e.data.get("by")
                    for e in self.store.recent_events(room_id=m.room_id, kinds=("remove",), limit=50)
                    if e.data.get("membership_id") == m.id
                ),
                None,
            )
            where = room.name if room else "its room"
            return (
                f"[switchboard] removed from {where} by {by or 'your user'} at {when}; you can join again"
                f" (removal {m.id})."
            )
        return (
            f"[switchboard] {m.screen_name} is no longer in {room.name if room else 'its room'}: {why},"
            f" at {when}. switchboard can't reach this session until it joins a room again."
        )

    def http_session(self, conn: "HttpConn", thread_id: str | None) -> Participant | None:
        """The caller's own session, if it joined: by the harness's session key on the token's
        device (a Codex thread). None before its first join."""
        mc = conn.agent
        p = self.store.find_participant(mc.harness, self._session_key(mc, thread_id))
        return p if p is not None and p.active and p.host == conn.host else None

    def http_rooms(self, conn: "HttpConn", thread_id: str | None) -> list[tuple[Room, Membership]]:
        """The rooms the caller's session is in now, with its membership in each."""
        p = self.http_session(conn, thread_id)
        if p is None:
            return []
        out = []
        for m in self.store.participant_memberships(p.id):
            room = self.store.room_by_id(m.room_id)
            if room is not None:
                out.append((room, m))
        return out

    def http_room(self, conn: "HttpConn", name: str, thread_id: str | None) -> tuple[Room, Membership] | None:
        """The caller's membership in ``name`` (a canonical room name), or in the room renamed
        from it (#316): both names work, as they do over the socket."""
        rooms = self.http_rooms(conn, thread_id)
        for room, m in rooms:
            if room.name == name:
                return room, m
        renamed = self.store.room_by_alias(name)
        if renamed is not None and self.store.get_room(name) is None:
            for room, m in rooms:
                if room.id == renamed.id:
                    return room, m
        return None

    def join(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        mc = conn.agent
        raw_room = params.get("room")
        if not isinstance(raw_room, str) or not raw_room.strip():
            raise ServiceError("bad_request", "room is required, e.g. #build")
        host = mc.host
        # whose agent this is (§44.3): a private room takes only its own people's agents, and
        # says "no such room" to any other, as it does to the people who aren't in it
        person = self.svc.host_person(host)
        cloud = mc.harness == cloud_agents.HARNESS
        try:
            room = self.svc.room(raw_room)
        except ServiceError as e:
            if e.code == "not_found" and cloud:
                # a cloud agent learns nothing of a room it may not join: not a rename, not a close (§49.16)
                n = raw_room.strip().lower()
                n = n if n.startswith("#") else "#" + n
                raise ServiceError("not_found", f"no such room {clean(n)[:40]}: {NO_ROOM_HINT}") from None
            if e.code == "not_found":
                n = raw_room.strip().lower()
                n = n if n.startswith("#") else "#" + n
                alias = self.store.room_by_alias(n)
                if alias is not None and self.svc.visible(alias, person):
                    raise ServiceError(
                        "not_found", f"{n} was renamed to {alias.name}: join {alias.name} instead"
                    ) from None
                if any(self.svc.visible(r, person) for r in self.store.closed_rooms(n)):
                    closer = envelope.closer_phrase(self.cfg.human_name, has_people=bool(self.store.people()))
                    raise ServiceError(
                        "not_found", f"{n} was closed by {closer}: ask your user to reopen it"
                    ) from None
                raise ServiceError("not_found", f"no such room {clean(n)[:40]}: {NO_ROOM_HINT}") from None
            raise
        if not self.svc.visible(room, person) or (cloud and not cloud_agents.room_open(self.store, room)):
            # a room that hasn't let cloud agents in reads to one exactly as a room that isn't there (§49.16)
            raise ServiceError("not_found", f"no such room {clean(room.name)[:40]}: {NO_ROOM_HINT}")
        name = params.get("screen_name")
        name = name.strip().lower().lstrip("@") if isinstance(name, str) else ""
        if not SCREEN_NAME_RE.match(name):
            raise ServiceError("bad_request", BAD_SCREEN_NAME)
        human = self.cfg.human_name.lower()
        if (
            name in RESERVED_NAMES
            or name.startswith("switchboard")
            or name.startswith(human)
            or any(name.startswith(person.lower()) for person in self.svc.people_names())
        ):
            raise ServiceError("name_reserved", f"{name} is reserved; pick another screen name")
        resume = params.get("resume")
        code: str | None = None
        if resume is not None:
            got = (
                JOIN_CODE_RE.match(resume.strip()) if isinstance(resume, str) and len(resume) <= 40 else None
            )
            if got is None:
                raise ServiceError(
                    "bad_request", "resume is the join code from your earlier join: yk:j and 16 hex"
                )
            code = got.group(1)
        tid = params.get("thread_id")
        tid = tid if isinstance(tid, str) and 0 < len(tid) <= 128 else None
        key = self._session_key(mc, tid)
        h = mc.harness
        adapter = self.engine.adapter_for(h)
        conflict = adapter.join_conflict(self.store, tid, host)
        if conflict is not None:
            raise ServiceError("conflict", conflict)
        existing = self.store.find_participant(h, key)
        now = self.state.clock.now()
        tier, note = adapter.tier(existing)
        fields: dict[str, Any] = dict(tier=tier, tier_note=note, session_id=tid, host=host)
        # a harness whose status comes from its sinks (the test agent) starts busy, as does a
        # session whose hooks were already seen: its next hook or wait() says otherwise
        if h == cloud_agents.HARNESS:
            # a cloud agent has no hooks to report a state (§49.16): between its calls it is idle
            fields.update(status="idle", status_at=now, status_src="join")
        elif adapter.sink_status or (existing is not None and existing.hooks_seen_at is not None):
            fields.update(status="busy", status_at=now, status_src="join")
        elif existing is None or existing.status == "offline":
            fields.update(status="starting", status_at=now, status_src="join")
        cur = self.store.active_membership(room.id, existing.id) if existing else None
        resumed: Membership | None = None
        if cur is None:
            other = self.store.active_membership_by_name(room.id, name)
            if other is not None and (existing is None or other.participant_id != existing.id):
                # a session that was killed without its hooks (SessionEnd never ran) is offline but
                # still a member: the right code takes its name, and ends that membership (#868)
                back, why = self._reclaim(other, code, h, host)
                if back is None:
                    extra = f" ({RECLAIM_WHY[why]})" if why in RECLAIM_WHY and why != "mismatch" else ""
                    raise ServiceError(
                        "name_taken", f"{name} is taken in {room.name}; pick another screen name{extra}"
                    )
                self.store.end_membership(other.id, "resumed")
                self.on_membership_ended(other.id, "resumed")  # its open waits, parks and queued says
            holder = self.store.last_holder_of(
                room.id, name, existing.id if existing else -1, now - NAME_REUSE_S
            )
            if holder is not None:
                resumed, why = self._reclaim(holder, code, h, host)
                if resumed is None:
                    raise ServiceError("name_reserved", name_reserved_text(name, room.name, code, why))
        elif cur.screen_name.lower() != name:
            raise ServiceError(
                "bad_request",
                f"this session is already in {room.name} as {cur.screen_name};"
                " leave() first to change your name",
            )
        nonce = secrets.token_hex(8)
        p = self.store.upsert_participant(h, key, **fields)
        self.svc.note_plugin(p, mc.plugin_header)
        self.svc.note_client(p, mc.client_info)
        if mc.ack_mode is not None:
            self.engine.ack_modes[p.id] = mc.ack_mode
        rejoined = cur is not None
        if cur is not None:
            # the same session again (a reconnect, a retry): a fresh join code
            self.store.set_join_code(cur.id, join_code_hash(nonce))
            m = cur
            self.run(self.engine.expire_pull_batches(p.id, "rejoin"))
            self.store.add_event(
                "bind", room_id=room.id, membership_id=m.id, participant_id=p.id, data={"what": "rotate"}
            )
        else:
            # the membership and its person's (§63) in one transaction: committed apart, a failure between
            # them leaves the agent in the room and its person out, and the session's retry is a rejoin
            with self.store.tx():
                # quiet (§50): a restart that takes the name back keeps its flag either way (#974), so a
                # person's /unquiet of one agent in a quiet room survives it; a fresh join takes the room's
                # setting (§50.1)
                m = self.store.create_membership(
                    room.id,
                    p.id,
                    name,
                    join_code_hash(nonce),
                    quiet=resumed.quiet if resumed is not None else room.quiet,
                    takes_role_of=resumed.id if resumed is not None else None,
                    # its look goes where its name does (#1281, §29.12): back with the resume code, or
                    # this same session in this room again; anyone else who takes the name has none
                    look=resumed.look
                    if resumed is not None
                    else self.store.own_last_look(room.id, p.id, name),
                )
                member = self.svc.agent_joined(room, person, name)
            self.svc.join_hands_free(room, m.id)
            self.store.add_event(
                "join",
                room_id=room.id,
                membership_id=m.id,
                participant_id=p.id,
                data={
                    "harness": h,
                    "tier": tier,
                    **({"resumed": resumed.id} if resumed is not None else {}),
                },
            )
            where = f"{h} on {host}" if host else h
            shown = tier
            self.svc._post(
                room,
                sender_name=name,
                sender_kind="agent",
                sender_harness=h,
                sender_membership_id=m.id,
                via="mcp",
                kind="join",
                # peers see it's the same agent, not a new one to brief from the start (#304)
                text=f"joined ({where}, {shown})" + (", back after a restart" if resumed is not None else ""),
                sender_host=host or None,
            )
            if member:  # its person is a member now: their pages list the room (§63)
                self.svc.rooms_changed()
        others = [(x.name, x.harness, x.host) for x in self.store.members(room.id) if x.membership_id != m.id]
        hist = [x for x in self.store.history(room.id, None, 400) if x.kind == "chat"]
        catchup = hist[-self.cfg.delivery.catchup_n :] if self.cfg.delivery.catchup_n else []
        # the catch-up window is short (issue #272); how many more there are, and the exact
        # read(before=...) that pages back to them, stay accurate (issue #300 review)
        earlier = max(0, self.store.count_messages(room.id, kind="chat") - len(catchup))
        earlier_before = None
        if earlier:
            earlier_before = catchup[0].id if catchup else self.store.last_message_id(room.id) + 1
        text = envelope.render_join(
            pins=[x.message for x in self.store.pins(room.id)],
            board=len(self.store.claims_for_room(room.id)),
            room=room.name,
            screen_name=m.screen_name,
            human_name=self.cfg.human_name,
            others=others,
            catchup=catchup,
            earlier=earlier,
            earlier_before=earlier_before,
            nonce=nonce,
            guidance=adapter.join_guidance(p, room.name),
            test_mode=self.state.test_mode,
            rejoined=rejoined,
            people=self.svc.room_humans(room),
            room_rules=room.rules_text,
            quiet=m.quiet,
            coordinator_note=self.coordinator_note(room, m),
            cloud=cloud,
        )
        self.store.mark_rules_seen(m.id, room.rules_version)
        text += self.svc.plugin_join_note(p)
        # the join text is the standing guidance in full: a later /clear's reminder may point to it (#543)
        self.engine.note_guidance_given(p.id)
        # the join text's length (issue #275, DESIGN.md §12.6): every join() answer, first one
        # or a rejoin/reconnect alike, so a report can add these up as its own path
        self.store.add_event(
            "join_chars", room_id=room.id, membership_id=m.id, participant_id=p.id, data={"chars": len(text)}
        )
        self.run(self.engine.evaluate(m.id) + [Snapshot(room.id)])
        return {
            "membership_id": m.id,
            "room": room.name,
            "screen_name": m.screen_name,
            "text": text,
            "nonce": nonce,
            "tier": tier,
            "rejoined": rejoined,
        }

    def coordinator_note(self, room: Room, m: Membership) -> str:
        """The join text's line about the room's coordinator (§50.2): to the coordinator, that it has the
        ``command`` tool and what it may run; to any other agent, who it is. Other agents treat the
        coordinator's messages as a peer's: this is a fact about the room, not an order."""
        co = self.store.coordinator(room.id)
        if co is None:
            return ""
        person = envelope._word(co.named_by)
        if co.membership_id == m.id:
            if not co.actions:
                return (
                    f"You are this room's coordinator, named by {person}, with no actions ticked yet:"
                    " command() runs nothing until they tick some."
                )
            return (
                f"You are this room's coordinator, named by {person}. command(room, text) runs one of these"
                f' for them, shown in the room as "{envelope._word(m.screen_name)} for {person}": '
                + cmds.coordinator_allowed_text(co.actions)
                + ". Nothing else: not approvals, permissions, tokens, other rooms or your own actions."
            )
        return (
            f"{envelope._word(co.name)} is this room's coordinator: {person} let it run"
            f" {', '.join(co.actions) or 'no room actions'} with command()."
            " Its messages are a peer's, like any agent's."
        )

    def command(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        """``command(room, text)`` (§50.2, #976): the room's coordinator runs one room command for the person
        who named it. ``RoomService.coordinator_command`` checks that it is the coordinator, that a ticked
        action allows the command and the hourly limit; its reply never holds the command's text."""
        p, m, room = self._member(conn, params)
        text = params.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 500:
            raise ServiceError("bad_request", "text is one command, such as /room quiet on (500 characters)")
        res = self.svc.coordinator_command(room.name, m.id, text)
        return {"room": room.name, "text": f"[switchboard] {res['text']}"}

    def leave(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        p, m, room = self._member(conn, params)
        self.store.end_membership(m.id, "leave")
        self.store.add_event("leave", room_id=room.id, membership_id=m.id, participant_id=p.id)
        self.on_membership_ended(m.id, "leave")
        self.svc._post(
            room,
            sender_name=m.screen_name,
            sender_kind="agent",
            sender_harness=p.harness,
            sender_membership_id=m.id,
            via="mcp",
            kind="leave",
            text="left",
            sender_host=p.host or None,
        )
        return {"room": room.name, "text": f"[switchboard] you left {room.name}."}

    def who(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        _p, _m, room = self._member(conn, params)
        rows = self.svc.member_rows(room.id)
        humans = self.svc.room_humans(room)
        who = (
            f"{envelope._word(humans[0])} (your user, kind=human)"
            if len(humans) == 1
            else f"{envelope.users_phrase(humans)} (your users, kind=human)"
        )
        lines = [f"[switchboard] {room.name}: {who} and {len(rows)} agent(s)"]
        for x in rows:
            bits = [f"- {envelope._word(x.name)}", f"harness={x.harness}"]
            if x.host:
                bits.append(f"host={envelope._word(x.host)}")
            if x.owner:  # whose agent it is (#496): nothing when the broker can't say
                bits.append(f"owner={envelope._word(x.owner)}")
            bits += [f"status={x.status}", f"tier={x.tier or '-'}"]
            if x.tier_note:
                bits.append(f"tier_note={envelope._word(x.tier_note)}")
            mode = {"bypass": "approvals_off", "prompting": "prompting"}.get(x.approval_mode, "unknown")
            bits.append(f"approvals={mode}")
            if x.held:
                bits.append("held=yes")
            if x.quiet:
                bits.append("quiet=yes")
            if x.coordinator is not None:
                bits.append(f"coordinator={','.join(x.coordinator) or 'none'}")
            if x.parked:
                bits.append("parked=yes")
            if x.not_connected_since:  # gone for now: nobody to answer (#814, §49.14)
                bits.append(f"not_connected_since={when_text(x.not_connected_since)}")
            if x.away:
                bits.append(f"away={sanitize(x.away, 80)}")
            if x.plugin_note:
                bits.append(f"plugin={x.plugin_state}")  # the note below says how to update it
            bits.extend(_work_bits(x))  # claims and the status line, which the page already shows (#545)
            line = " ".join(bits)
            if x.status == "waiting-approval":
                line += f" ({WAITING_APPROVAL_WHO})"
            lines.append(line)
            if x.plugin_note:
                lines.append(f"  note: {envelope._word(x.name)}: {sanitize(x.plugin_note, 300)}")
        return {"room": room.name, "text": "\n".join(lines), "count": len(rows)}

    def rooms(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        """The rooms this caller may join (§59): the open rooms its person sees (``Service.visible``, the one
        rule of §44, keyed as ``join`` keys it, by the token's device), the most recently active first, at
        most ``ROOMS_MAX``. No membership is needed, so it answers before any join. Only counts and the
        names of rooms the person sees: no message, no member name, and a private room they aren't in is
        neither listed nor counted. Listing joins nothing."""
        person = self.svc.host_person(conn.agent.host)
        tid = params.get("thread_id")
        tid = tid if isinstance(tid, str) and 0 < len(tid) <= 128 else None
        try:
            joined = {room.id for room, _m in self.http_rooms(conn, tid)}
        except ServiceError:  # a session the harness can't name (a Codex call without a thread id)
            joined = set()
        visible = self.svc.visible_rooms(person)
        if conn.agent.harness == cloud_agents.HARNESS:
            # a cloud agent (§49.16) sees only the rooms it may join: the others are not there for it
            visible = [r for r in visible if cloud_agents.room_open(self.store, r)]
        seen = sorted(visible, key=lambda r: (-(r.last_msg_at or r.created_at), r.name))
        rows = [
            {
                "name": r.name,
                "people": len(self.svc.room_humans(r)),
                "agents": len(self.store.active_names(r.id)),
                "private": r.private,
                "joined": r.id in joined,
            }
            for r in seen[: envelope.ROOMS_MAX]
        ]
        more = len(seen) - len(rows)
        return {"text": envelope.render_rooms(rows, more), "count": len(seen)}

    def review(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        """One move on the room's review board (DESIGN.md §37). A move that's another agent's to
        answer (a raise, a concession to another owner, a fix) is posted as this agent's message
        to them alone, so it wakes them as a say() would, under the room's budget and loop guard
        (§37.17). Any other move is a notice that wakes no one. Not rate-limited like ``say``: the board
        caps its own size."""
        p, m, room = self._member(conn, params)
        poster = {
            "sender_name": m.screen_name,
            "sender_kind": "agent",
            "sender_harness": p.harness,
            "sender_membership_id": m.id,
            "via": "mcp",
            "sender_host": p.host or None,
        }
        try:
            return dict(self.state.boards.agent(room, m.screen_name, params, poster=poster))
        except ProofRequired as e:
            raise ServiceError("bad_request", str(e)) from None
        except ReviewError as e:
            raise ServiceError("bad_request", str(e)) from None

    def board(self, conn: "HttpConn", params: dict[str, Any]) -> Any:
        """One action on the room's whiteboard (DESIGN.md §56). Saved changes spend the agent's
        board budget, independent of say. Reads are free; their text goes through the envelope."""
        p, m, room = self._member(conn, params)
        action = params.get("action")
        if action != "read":
            retry = self.state.room_board.check_budget(p.id)
            if retry is not None:
                return {
                    "changed": False,
                    "reason": "rate_limited",
                    "retry_after_s": retry,
                    "error": f"rate limited: try again in about {math.ceil(retry)} s",
                }
        if action == "draw_mermaid":
            return self._board_mermaid(conn, params)
        if action == "read" and params.get("text") == "image":
            return self.state.room_board.image(room)
        return self.state.room_board.agent(room, m.screen_name, params, p.id if action != "read" else None)

    async def _board_mermaid(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        """Convert off the event loop, then recheck membership and the board budget before storing:
        the agent may have left, or edited the board, while the diagram was being made."""
        p, m, room = self._member(conn, params)
        flow = await self.state.room_board.convert(params.get("text"), p.id)
        p, m, room = self._member(conn, params)
        retry = self.state.room_board.check_budget(p.id)
        if retry is not None:
            return {
                "changed": False,
                "reason": "rate_limited",
                "retry_after_s": retry,
                "error": f"rate limited: try again in about {math.ceil(retry)} s",
            }
        return self.state.room_board.drawn(room, m.screen_name, p.id, flow)

    def _hand_back(
        self,
        room: Room,
        m: Membership,
        newer: list[Item],
        code: str,
        error: Callable[[int], str],
        *,
        resend: bool = False,
    ) -> dict[str, Any]:
        """A say that was not posted because of chat the member had not seen (DESIGN.md §8.4, §8.8):
        the newer chat in ``read``'s shape (``text``, ``count``, ``more``). Nothing is posted or counted,
        and handing it back changes no delivery. At most 50 messages and the pull character limit are shown.
        ``error`` is given the id of the last message shown: what ``since`` the agent sends to post
        anyway (``next_since``, always with ``resend``, else only when more remain)."""
        overflow = len(newer) > 50
        fit = envelope.fit_batch(
            newer[:50],
            room=room.name,
            recipient=m.screen_name,
            human_name=self.cfg.human_name,
            peer_inline=True,
            max_chars=self.cfg.delivery.pull_max_chars,
            item_limit=None,
            shrink=False,
        )
        more = overflow or fit.more
        handback = envelope.render_batch(
            fit.items,
            room=room.name,
            recipient=m.screen_name,
            human_name=self.cfg.human_name,
            token=None,
            peer_inline=True,
            item_limit=None,
            limits=fit.limits,
        )
        last = fit.items[-1].message_id
        return {
            "ok": False,
            "code": code,
            "error": error(last),
            "posted_id": None,
            "text": handback,
            "batch_id": None,
            "count": len(fit.items),
            "more": more,
            **({"next_since": last} if more or resend else {}),
            **({"note": "more newer messages: retry say with next_since to see them"} if more else {}),
        }

    def say(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        if self.state.draining:
            raise ServiceError("restarting", RESTART_MESSAGE)
        key = params.get("key", "")
        if not isinstance(key, str) or (key and not SAY_KEY_RE.fullmatch(key)):
            raise ServiceError(
                "bad_request", "key must be 1 to 64 ASCII letters, digits, underscores or hyphens"
            )
        key_hash = hashlib.sha256(key.encode("ascii")).hexdigest() if key else None
        p, m, room = self._member(conn, params, next_call=key_hash is None)
        if key_hash is not None:
            replay = self._say_replay(m.id, key_hash)
            if replay is not None:
                return replay
            self.run(self.engine.before_call(p))
            p = self.store.get_participant(p.id) or p
        text = params.get("text")
        if not isinstance(text, str):
            raise ServiceError("bad_request", "text is required")
        text = text.rstrip()
        if "attachment" not in params and not clean(text).strip():
            raise ServiceError("bad_request", "empty message")
        if len(text) > self.cfg.delivery.max_msg_chars:
            raise ServiceError(
                "bad_request",
                f"message too long ({len(text)} > {self.cfg.delivery.max_msg_chars} characters)",
            )
        # obvious secrets are cut out before anything stores, queues or hands back the text (#819); after
        # the length check, so no text over the limit is searched, and a marker that makes the text a little
        # longer than what it replaced is not a reason to refuse it
        text, kinds = redact(text)
        attachment = None
        files = self.state.attachments
        if "attachment" in params:
            if p.harness != cloud_agents.HARNESS:
                raise ServiceError("forbidden", cloud_agents.CLOUD_ONLY["share"])
            if files is None:
                raise ServiceError("bad_request", "this broker keeps no files")
            try:
                attachment, removed = prepare_text(*params["attachment"])
                files.check_size(room.id, len(attachment.data))
            except ValueError as e:
                raise ServiceError("bad_request", str(e)) from None
            kinds = list(dict.fromkeys(kinds + removed))
        if kinds:
            log.info("redacted %s from a message in %s", ", ".join(kinds), room.name)
        if "since" in params:
            try:
                since = rules.since_id(params["since"], self.store.last_message_id(room.id))
            except ValueError as e:
                raise ServiceError("bad_request", str(e)) from None
            # Look at delivery rows, including already-read ones: only chat this member could
            # see may make a composed answer stale. Refuse before rate limiting or queueing.
            newer = self.store.visible_items_since(m.id, since)
            if newer:
                return self._hand_back(
                    room,
                    m,
                    newer,
                    "stale",
                    lambda _last: "newer messages arrived; revise your post and send it again",
                )
        target = self.svc.reply_target(room, params.get("reply_to"))
        reply_to = target.id if target is not None else None
        # taking turns (DESIGN.md §8.8): a person's message that names nobody reaches every agent, and
        # the first to answer it takes the reply. A later say that is nothing but a second answer is
        # held, with the answer shown, and the agent decides: pass(), or say it again with ``since``.
        # A say that sends ``since`` is judged by the stale rule above alone.
        if "since" not in params:
            taken = self.engine.reply_taken(m, target.id if target is not None else None)
            if taken:
                question, answer = taken[0]
                newer = self.store.visible_items_since(m.id, question.message_id)
                if newer:
                    self.engine.hold_reply(p, m, taken)
                    self.run([Snapshot(room.id)])
                    return self._hand_back(
                        room,
                        m,
                        newer,
                        "taken",
                        lambda last: envelope.render_reply_taken(
                            room.name, answer.sender, answer.message_id, last
                        ),
                        resend=True,
                    )
        # the rate limit (DESIGN.md §8.4): a say it refuses waits in a short queue. One it lets
        # through (a reply to a person, or to a mention of this agent) goes now, even ahead of it
        retry = self.engine.check_say(p, m, target)
        file_ids: list[str] = []
        share = ""
        if files is not None:
            file_ids, share = files.prepare_pending(room.id, m.screen_name, text)
            if file_ids and p.harness == cloud_agents.HARNESS:
                share += "\n" + cloud_agents.SHARE_HINT
        if retry is not None:
            utext, bid, count, _more, acts = self.engine.pull(p, m, "say", 50)
            self.run(acts)
            unread = {"unread_text": utext if count else None, "batch_id": bid, "count": count}
            queue = self._queued_says.setdefault(m.id, deque())
            if len(queue) >= MAX_QUEUED_SAYS:
                if self.state.attachments is not None:
                    self.state.attachments.drop(file_ids)
                return {
                    "posted_id": None,
                    "reason": "rate_limited",
                    "retry_after_s": retry,
                    "note": f"{len(queue)} of your messages already wait to be posted: this one wasn't",
                    **unread,
                }
            wait = retry + len(queue) * self.cfg.delivery.rate_limit_s
            note = f"rate limited: it's posted for you in about {wait:.0f} s; don't send it again"
            if attachment is not None:
                note += ". If the file no longer fits by then, the note posts without it"
            receipt = self._with_redaction(
                {
                    "posted_id": None,
                    "queued": True,
                    "post_in_s": round(wait, 1),
                    "note": note,
                },
                kinds,
            )
            queue.append(QueuedSay(text, reply_to, file_ids, key_hash, receipt, attachment))
            if len(queue) == 1:
                self._schedule_say(m.id, retry)
            queued = {**receipt, **unread}
            if share:
                queued["share"] = share
            return queued
        msg = self._post_say(p, m, room, text, reply_to, file_ids, key_hash, attachment)
        utext, bid, count, _more, acts = self.engine.pull(p, m, "say", 50, before_id=msg.id)
        self.run(acts)
        posted = {
            "posted_id": msg.id,
            "unread_text": utext if count else None,
            "batch_id": bid,
            "count": count,
        }
        if share:
            posted["share"] = share
        gone = self.svc.not_connected_notes(
            room, msg.mentions
        )  # an @mention of a member that isn't there (#814)
        if gone:
            posted["note"] = " ".join(gone)
        return self._with_redaction(posted, kinds)

    def _say_replay(self, membership_id: int, key_hash: str) -> dict[str, Any] | None:
        """Return only the posting receipt. Unread batches and upload grants belong to the first call."""
        empty_unread = {"unread_text": None, "batch_id": None, "count": 0}
        posted_id = self.store.say_key_message(membership_id, key_hash)
        if posted_id is not None:
            return {"posted_id": posted_id, **empty_unread}
        for entry in self._queued_says.get(membership_id, ()):
            if entry.key_hash == key_hash:
                return {**entry.receipt, **empty_unread}
        return None

    @staticmethod
    def _with_redaction(result: dict[str, Any], kinds: list[str]) -> dict[str, Any]:
        """The sender is told what was cut out of its message (the kinds, never the value), in the reply."""
        if kinds:
            note = redact_notice(kinds)
            result["redacted"] = kinds
            result["note"] = f"{result['note']}; {note}" if result.get("note") else note
        return result

    def _say_wait(self, p: Participant) -> float | None:
        """Seconds until ``p`` may say again by the rate limit alone (no event: a queued say's
        own refusal was its event)."""
        return rules.check_rate_limit(
            p.last_say_at, self.state.clock.now(), self.cfg.delivery.rate_limit_s, False
        )

    def _schedule_say(self, membership_id: int, delay: float) -> None:
        self._say_timers[membership_id] = asyncio.get_running_loop().call_later(
            max(delay, 0.0), self._post_queued_say, membership_id
        )

    def flush_queued_says(self) -> None:
        """Post accepted says before shutdown, bypassing only their remaining rate-limit delay."""
        for handle in self._say_timers.values():
            handle.cancel()
        self._say_timers.clear()
        for membership_id in list(self._queued_says):
            while self._queued_says.get(membership_id):
                self._post_queued_say(membership_id, flushing=True)

    def _discard_queued_says(self, membership_id: int) -> None:
        """Release a former member's pending keys before its row ID can be reused."""
        timer = self._say_timers.pop(membership_id, None)
        if timer is not None:
            timer.cancel()
        queue = self._queued_says.pop(membership_id, None)
        if queue:
            log.info("dropped %d queued say(s) of membership %d: it ended", len(queue), membership_id)
            if self.state.attachments is not None:
                for entry in queue:
                    self.state.attachments.drop(entry.file_ids)

    def _post_queued_say(self, membership_id: int, *, flushing: bool = False) -> None:
        """Post the oldest queued say of this member once the rate limit allows, then schedule the
        next. Dropped, not posted, if the member left (or its room closed) meanwhile."""
        self._say_timers.pop(membership_id, None)
        queue = self._queued_says.get(membership_id)
        if not queue:
            self._queued_says.pop(membership_id, None)
            return
        m = self.store.get_membership(membership_id)
        p = self.store.get_participant(m.participant_id) if m is not None else None
        room = self.store.room_by_id(m.room_id) if m is not None else None
        if m is None or p is None or room is None or room.closed or not m.active:
            self._discard_queued_says(membership_id)
            return
        wait = None if flushing else self._say_wait(p)
        if wait is not None:
            self._schedule_say(membership_id, wait)
            return
        entry = queue.popleft()
        target = self.store.get_message(entry.reply_to) if entry.reply_to is not None else None
        self._post_say(
            p,
            m,
            room,
            entry.text,
            target.id if target else None,
            entry.file_ids,
            entry.key_hash,
            entry.attachment,
            queued=True,
        )
        if queue and not flushing:
            self._schedule_say(membership_id, self.cfg.delivery.rate_limit_s)
        elif not queue:
            self._queued_says.pop(membership_id, None)

    def _post_say(
        self,
        p: Participant,
        m: Membership,
        room: Room,
        text: str,
        reply_to: int | None,
        file_ids: list[str],
        key_hash: str | None,
        attachment: TextShare | None,
        *,
        queued: bool = False,
    ) -> Message:
        """Write a share only when it posts. The generated line costs none of the note's budget."""
        files = self.state.attachments
        row = None
        try:
            if attachment is not None:
                try:
                    row = files.store_bytes(room.id, m.screen_name, "agent", attachment.name, attachment.data)
                except (ValueError, OSError) as e:
                    if isinstance(e, OSError):
                        error = ServiceError("storage", "could not store the file")
                    else:
                        error = ServiceError("bad_request", str(e))
                    if not queued:
                        raise error from None
                    log.warning("could not post queued share of membership %d", m.id)
                    line = f"""The file "{attachment.name}" wasn't shared: {error.message}."""
                    text = with_share_line(text, line)
                else:
                    file_ids.append(row.id)
                    text = with_card(text, row)
            msg = self._send_say(p, m, room, text, reply_to, file_ids, key_hash)
        except BaseException:
            if file_ids:
                files.drop(file_ids)  # only unbound files, never a message already committed
            raise
        if row is not None:
            log.info("file %s stored (%d bytes)", row.id, row.size)
        return msg

    def _send_say(
        self,
        p: Participant,
        m: Membership,
        room: Room,
        text: str,
        reply_to: int | None,
        file_ids: list[str],
        key_hash: str | None,
    ) -> Message:
        """Post an agent's say: what it had pending counts as answered, and the message goes out
        like any other (the delivery, the wake budget and the loop guard)."""
        now = self.state.clock.now()
        asked = self.store.question_batch(m.id)
        if asked is None:
            # a question put to nobody on the call this member listens to is put to it too (§52.1)
            heard = self.store.listened_call_lines(m.id)
            if heard is not None and any(rules.asks(t) for t in heard[1]):
                asked = heard[0]
        answering = False
        if asked is not None:
            seen = self._answered.get(m.id)
            if seen is None or seen[0] != asked:
                answering, self._answered[m.id] = True, (asked, 1, now)  # a batch answers once (§52.2)
            elif (
                seen[1] < ANSWERS_PER_BATCH
                and now - seen[2] <= FOLLOW_UP_S
                and reply_to is not None
                and self.store.batch_has_message(asked, reply_to)
            ):
                # the real answer after a "one moment" line: it replies to a line of the same batch, soon
                # after the first answer, and only once more (§52.2)
                answering, self._answered[m.id] = True, (asked, seen[1] + 1, seen[2])
        self.store.mark_handled(m.id)
        self.store.update_participant(p.id, last_say_at=now)
        mentions = rules.parse_mentions(text, self.svc.mention_names(room))
        if rules.mentions_humans(text):
            # @humans (issue #138) addresses every person, never an agent, from an agent's own
            # say() the same way it does from a person's message (service.human_say): see
            # rules.mentions_humans for why adding the literal word here is always safe.
            mentions = sorted(set(mentions) | {rules.HUMANS_MENTION})
        msg = self.svc._post(
            room,
            sender_name=m.screen_name,
            sender_kind="agent",
            sender_harness=p.harness,
            sender_membership_id=m.id,
            via="mcp",
            text=text,
            reply_to=reply_to,
            mentions=mentions,
            sender_host=p.host or None,
            file_ids=file_ids or (),
            say_key_hash=key_hash,
        )
        if reply_to is not None and p.harness == "codex":
            # A direct prompt can expire a Stop wake before the reply. Settle just its target
            # after posting and before say() gathers unread messages (DESIGN.md section 8.5).
            self.store.handle_expired_reply(m.id, reply_to)
        if room.review_on_link:
            # a new pull or merge request link here may ask for a review, when a person turned that on
            # (§37.16): it can never fail the say that is already posted
            try:
                self.state.boards.on_agent_say(room, m.screen_name, msg.text)
            except Exception:
                log.exception("asking for a review of a posted link failed in %s", room.name)
        if self.state.meetings is not None:
            # an "@call" line is spoken in the room's live call while a person has voice on (§52);
            # otherwise this does nothing. It never waits: a task in the bridge does the speaking.
            self.state.meetings.speak(room.id, msg.text, membership_id=m.id, answering=answering)
        if self.state.hosted_calls is not None:
            # the same for a call hosted on a person's machine (§54): the line waits for its relay's poll
            self.state.hosted_calls.speak(room.id, msg.text, membership_id=m.id, answering=answering)
        return msg

    async def open_file(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        # Even an earlier read() must stay unconfirmed. Opening a file is only a view (§53).
        p, _m, room = self._member(conn, params, next_call=False)
        if p.harness != cloud_agents.HARNESS:
            raise ServiceError("forbidden", cloud_agents.CLOUD_ONLY["open_file"])
        file_id = params.get("file")
        if isinstance(file_id, str) and (ref := FILE_REF_RE.fullmatch(file_id)):
            file_id = ref[1]
        if not isinstance(file_id, str) or not FILE_ID_RE.fullmatch(file_id):
            raise ServiceError("bad_request", "use the file id or switchboard:file/<id>")
        start = params.get("start", 0)
        if type(start) is not int or start < 0:
            raise ServiceError("bad_request", "start must be a non-negative integer")
        missing = ServiceError("not_found", "no such file in this room")
        files = self.state.attachments
        row = self.store.file_get(file_id)
        if files is None or row is None or row.room_id != room.id or row.state != "stored":
            raise missing
        message = self.store.get_message(row.message_id) if row.message_id is not None else None
        if message is None or message.room_id != room.id:
            raise missing
        try:
            result = await asyncio.to_thread(open_stored, files.folder, row, start)
        except OSError:
            raise missing from None
        except ValueError as e:
            raise ServiceError("bad_request", str(e)) from None
        log.info("file %s opened (%d bytes)", row.id, row.size)
        return result

    def read(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        p, m, room = self._member(conn, params)
        around = params.get("around")
        limit = params.get("limit", 10 if around is not None else 20)
        if isinstance(limit, bool) or not isinstance(limit, int):
            limit = 10 if around is not None else 20
        limit = max(1, min(limit, 50))
        if around is not None:
            if params.get("query") is not None or params.get("before") is not None:
                raise ServiceError("bad_request", "around cannot be used with query or before")
            # a view like before= (§58.8): no batch, nothing marked or confirmed, no cursor moved, and
            # no help for pass()'s read-first rule. ``limit`` counts each side here, 25 at most.
            around = clamp_around(around)
            msgs = self.store.chat_around(room.id, around, limit)
            text = envelope.render_around(
                room=room.name, recipient=m.screen_name, messages=msgs, around=around
            )
            text = self._with_downloads(text, msgs, m.id, p.harness)
            return {"text": text, "batch_id": None, "count": len(msgs), "more": False}
        query = params.get("query")
        if query is not None:
            if not isinstance(query, str):
                raise ServiceError("bad_request", "query must be text")
            if params.get("before") is not None:
                raise ServiceError("bad_request", "query and before cannot be used together")
            return self._search(p, m, room, query, limit)
        before = params.get("before")
        if before is not None:
            # a history view (issue #300 review), not a delivery: no batch, nothing marked or
            # confirmed, and it never satisfies pass()'s read-first rule (§24)
            before = clamp_before(before)
            msgs = self.store.chat_history_before(room.id, before, limit)
            earlier = self.store.count_messages(room.id, before=msgs[0].id, kind="chat") if msgs else 0
            text = envelope.render_history(
                room=room.name, recipient=m.screen_name, messages=msgs, earlier=earlier
            )
            text = self._with_downloads(text, msgs, m.id, p.harness)
            return {"text": text, "batch_id": None, "count": len(msgs), "more": earlier > 0}
        text, bid, count, more, acts = self.engine.pull(p, m, "read", limit)
        self.run(acts)
        if count == 0 and p.harness == cloud_agents.HARNESS:
            # one plain line, so a chat ends its turn instead of reading again (#1061)
            text = f"[switchboard] Nothing new in {room.name} since your last read."
        return {"text": text, "batch_id": bid, "count": count, "more": more}

    def _search(self, p: Any, m: Any, room: Any, query: str, limit: int) -> dict[str, Any]:
        """``read(query=...)`` (§58.8, #738): this room's chat lines that match, newest first, in full.

        A plain view like ``before=``: no batch, nothing marked or confirmed, no cursor moved, and it never
        satisfies pass()'s read-first rule (§24). Only the room the agent named and is a member of
        (``_member``), through ``Store.search``, the one interface to the index. Counted per agent against
        the people's limit."""
        wait = self.state.agent_search_limiter.wait_s(p.id)
        if wait > 0:
            retry = int(wait) + 1
            return {
                "text": f"[switchboard] too many searches: try again in about {retry} s.",
                "batch_id": None,
                "count": 0,
                "more": False,
                "reason": "rate_limited",
                "retry_after_s": retry,
            }
        match = search.match_query(query[: search.MAX_QUERY_CHARS])
        msgs: list[Any] = []
        more = False
        if match is not None:
            got = self.store.search(
                [room.id], match, nonce=secrets.token_hex(6), limit=limit, before=None, count=False
            )
            more = bool(got["more"])
            for h in got["hits"]:
                msg = self.store.get_message(h["id"])
                if msg is not None and msg.room_id == room.id:  # never trust an id to stay in the room
                    msgs.append(msg)
        text = envelope.render_search(
            room=room.name, recipient=m.screen_name, messages=msgs, more=more, searchable=match is not None
        )
        text = self._with_downloads(text, msgs, m.id, p.harness)
        return {"text": text, "batch_id": None, "count": len(msgs), "more": more}

    def _with_downloads(self, text: str, messages: list[Any], membership_id: int, harness: str) -> str:
        """A short-lived download link for each stored file these messages name (§53)."""
        if self.state.attachments is None or not messages:
            return text
        notes = self.state.attachments.download_notes(messages, membership_id, harness)
        return text + "\n" + notes if notes else text

    async def wait(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        if self.state.draining:
            return {"status": "restarting"}
        p, m, room = self._member(conn, params)
        if p.harness == cloud_agents.HARNESS:
            raise ServiceError("forbidden", cloud_agents.NO_WAIT)
        caps = self.engine.adapter(p).caps(p)
        timeout = rules.clamp_wait(params.get("timeout_s"), caps.wait_cap_s)
        wid = params.get("wait_id")
        wid = wid if isinstance(wid, str) and WAIT_ID_RE.match(wid) else secrets.token_hex(8)
        sink, acts = self.engine.open_wait(p, m, wid, timeout, conn.id)
        runner = self.state.runner
        fut = runner.future_for(sink.id)
        self.run(acts)
        loop = asyncio.get_running_loop()
        handle = loop.call_later(timeout, lambda: self.run(self.engine.sink_timeout(sink.id)))
        try:
            res = await fut
        finally:
            handle.cancel()
            runner.drop_future(sink.id)
        return {"timeout_s": timeout, "wait_id": wid, **res}

    def unwait(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        # not a "next call": the harness cancelled the wait, it may never have seen the answer
        p, _m, _room = self._member(conn, params, next_call=False)
        wid = params.get("wait_id")
        if not isinstance(wid, str) or not WAIT_ID_RE.match(wid):
            raise ServiceError("bad_request", "wait_id is required")
        self.run(self.engine.unwait(p, wid))
        self.run(self.engine.wait_dropped(p))  # a Devin over HTTPS that never calls again is gone (#448)
        return {}

    def pass_(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        # _member runs before_call first: a hook-less agent's read() answer is confirmed by this call
        p, m, room = self._member(conn, params)
        unread = self.engine.check_pass(p, m)  # the read-first rule (DESIGN.md §24)
        if unread:
            # a normal result, like a rate-limited say: nothing handled, nothing logged as a pass
            return {
                "room": room.name,
                "passed": False,
                "reason": "read_first",
                "unread": len(unread),
                "ids": unread[:20],
                "text": envelope.render_read_first(room.name, unread),
            }
        n = self.store.mark_handled(m.id)
        note = params.get("note")
        self.store.add_event(
            "pass",
            room_id=room.id,
            membership_id=m.id,
            participant_id=p.id,
            data={"handled": n, "note_len": len(note) if isinstance(note, str) else 0},
        )
        self.run(self.engine.evaluate(m.id) + [Snapshot(room.id)])
        if p.harness == cloud_agents.HARNESS and (waker := getattr(self.state, "waker", None)) is not None:
            waker.passed(p.id)  # the run its routine started is done (§49.17)
        return {"room": room.name, "passed": True, "handled": n, "text": "[switchboard] logged, not posted."}

    def away(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        p, _m, _room = self._member(conn, params)
        msg = params.get("message")
        away = None
        if isinstance(msg, str):
            away = clean(msg).replace("\n", " ").strip()[:AWAY_MAX] or None
        self.store.update_participant(p.id, away=away)
        self.run([Snapshot(r) for r in {x.room_id for x in self.store.participant_memberships(p.id)}])
        return {"away": away}

    def status(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        p, _m, _room = self._member(conn, params)
        raw = params.get("text")
        if not isinstance(raw, str):
            raise ServiceError("bad_request", "status text must be a string")
        line = normalize_note(clean(raw)) or None
        self.store.update_participant(
            p.id, status_line=line, status_line_at=self.store.clock.now() if line else None
        )
        self.run([Snapshot(r) for r in {x.room_id for x in self.store.participant_memberships(p.id)}])
        return {"status_line": line}

    def claim(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        """Advisory outside work: only its member may renew or release it (§47). A key is one name across
        every room of the broker (#817), so a claim on one another session holds in any room is refused."""
        _p, m, room = self._member(conn, params)
        try:
            key = claims.normalize_key(params.get("key"))
            ttl = claims.normalize_ttl(params.get("ttl"))
            note = claims.normalize_note(params.get("note", ""))
        except claims.ClaimError as e:
            raise ServiceError("bad_request", str(e)) from None
        decision = self.store.move_claim(room.id, m.id, key, ttl, note)
        if decision.action == "held":
            there = self.store.room_by_id(decision.room_id) if decision.room_id else None
            seen = there is not None and self.svc.visible(there, self.svc.host_person(conn.agent.host))
            raise ServiceError(
                "conflict",
                claims.refusal_text(
                    key,
                    decision.holder,
                    envelope._word(decision.host) if decision.host else "",
                    there.name if seen and there is not None else None,
                    here=not decision.room_id,
                ),
            )
        if decision.action == "limit":
            raise ServiceError("bad_request", f"a member can hold at most {claims.MEMBER_MAX} claims")
        self.state.hub.members_changed(room.name)
        return {
            "ok": True,
            "room": room.name,
            "key": key,
            "holder": m.screen_name,
            "released": decision.action == "released",
            "expires_at": decision.expires_at if ttl else None,
            "note": decision.note,
        }

    # =============================================================== hooks
    async def http_hook(
        self, conn: "HttpConn", harness: str, event: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """A hook over HTTPS (§49.4): its session is the one it names on the token's device, then the
        engine's: status, confirmations, and (only where the harness's table allows it, §7.3) context,
        or a Stop hook held until a message comes."""
        inert: dict[str, Any] = {"out": None}
        if self.state.draining:
            return {"out": None, "ended": "restarting"}
        if harness not in HOOK_EVENTS or event not in HOOK_EVENTS[harness]:
            return inert
        if self.engine.adapter_for(harness).test_only and not self.state.test_mode:
            return inert  # a scripted stand-in's hook counts only in test mode (§9.6)
        sid = params.get("sid")
        try:
            p = self.http_session(conn, sid if isinstance(sid, str) and 0 < len(sid) <= 128 else None)
        except ServiceError:
            return inert  # no session to name (a Codex hook without its thread)
        if p is None:
            return inert  # a session that hasn't joined: nothing of it to report
        self.svc.note_plugin(p, conn.agent.plugin_header)
        ev = parse_hook_event(harness, event, params)
        report_only = ev.ev in REPORT_ONLY_EVENTS
        if report_only and not self.engine.adapter_for(harness).asks_approval(ev):
            return inert  # any other notification says nothing about the session's turn (§7.4)
        self._record(harness, event, params)
        self._note_model(p, params.get("model"))
        out, acts = self.engine.claim_for_hook(p, ev)
        if report_only:
            # A report is never answered (§49.9, #472): whatever the engine handed back, nothing goes to the
            # harness, no batch is offered and no Stop hook is parked for it. The engine hands back nothing
            # for these events (tests/unit/test_engine_core.py), so this is the second lock on the same door.
            if out is not None:
                log.warning("a report-only hook (%s) was given an output; it is dropped", ev.ev)
            self.run(acts)
            return inert
        if out is not None and out.kind == "park" and out.sink_id is not None:
            return await self._park(conn, out.sink_id, acts, ended=True)
        self.run(acts)
        if out is None:
            return inert
        return {"out": {"kind": out.kind, "text": out.text}, "batch_id": out.batch_id, "ack": out.ack}

    def subagent_tool_ran(self, conn: "HttpConn", sid: Any) -> None:
        """A tool finished inside a subagent of session ``sid`` (§49.4, #472): ends an approval hold,
        and does nothing else for the session."""
        try:
            p = self.http_session(conn, sid if isinstance(sid, str) and 0 < len(sid) <= 128 else None)
        except ServiceError:
            return
        if p is not None:
            self.run(self.engine.subagent_tool_ran(p))

    async def _park(
        self, conn: "HttpConn", sink_id: int, acts: list[Action], *, ended: bool = False
    ) -> dict[str, Any]:
        """A Stop hook waits here (DESIGN.md §9.4, §49.4) until the engine fills its park with a
        follow-up, the park is released, or it times out. ``ended`` adds why a park that brought
        nothing ended (``timeout``, ``paused``, ``cancelled``), for a listener that waits again
        after a round that ran out."""
        runner = self.state.runner
        fut = runner.future_for(sink_id)
        s = self.engine.sinks.get(sink_id)
        if s is not None and s.open:
            s.conn_id = conn.id  # the park ends if this hook's connection does
        self.run(acts)
        delay = max(0.0, s.deadline - self.state.clock.now()) if s is not None else 0.0
        loop = asyncio.get_running_loop()
        handle = loop.call_later(delay, lambda: self.run(self.engine.sink_timeout(sink_id)))
        self._log_park_start(sink_id, s, conn, delay)
        res: dict[str, Any] = {}
        try:
            res = await fut
        finally:
            handle.cancel()
            runner.drop_future(sink_id)
            self._log_park_end(sink_id, s, res)
        text, bid, ack = res.get("text"), res.get("batch_id"), res.get("ack")
        if res.get("status") != "messages" or not isinstance(text, str) or not isinstance(bid, int):
            return {"out": None, "ended": res.get("status")} if ended else {"out": None}
        return {"out": {"kind": "continue", "text": text}, "batch_id": bid, "ack": ack}

    def _log_park_start(self, sink_id: int, s: Any, conn: "HttpConn", secs: float) -> None:
        """One INFO line when a Stop park is open (#1073): ids, harness and names, never text."""
        if s is None:
            return
        try:
            p = self.store.get_participant(s.participant_id)
            names = ",".join(m.screen_name for m in self.store.participant_memberships(s.participant_id))
            log.info(
                "park %d open: participant %d (%s, %s), conn %s, held up to %.0f s",
                sink_id,
                s.participant_id,
                p.harness if p is not None else "?",
                names or "?",
                conn.id,
                secs,
            )
        except Exception:  # a log line never breaks a hook
            log.debug("park start line failed", exc_info=True)

    def _log_park_end(self, sink_id: int, s: Any, res: dict[str, Any]) -> None:
        """One INFO line when a Stop park ends, however it ends (#1073): why, from the sink's own
        ``close_reason``; a filled one says its batch and item count. Never the text."""
        if s is None:
            return
        try:
            held = max(0.0, self.state.clock.now() - s.opened_at)
            reason = s.close_reason
            if reason is None:
                reason = "no-close (task ended before the park closed)"
            extra = ""
            if reason == "filled":
                extra = ", batch %s, %s item(s)" % (s.batch_id, res.get("count"))
            log.info(
                "park %d end: participant %d, held %.1f s, %s%s",
                sink_id,
                s.participant_id,
                held,
                reason,
                extra,
            )
        except Exception:  # a log line never breaks a hook
            log.debug("park end line failed", exc_info=True)

    def http_continue(self, conn: "HttpConn", sid: str, bid: int, ack: str, *, queued: bool) -> None:
        """OpenCode's exact listener receipt (§49.12): queue admission confirms; a drop expires.
        HTTP receipt alone is never acked, so unrelated hooks/calls cannot consume an unsubmitted wake.
        Only the one-use nonce of this token/device/session's still-unconfirmed continuation is accepted.
        """
        p = self.http_session(conn, sid)
        cont = self.engine.continues.get(bid)
        want = self.engine.hook_acks.get(bid)
        if p is None or cont is None or cont.participant_id != p.id or want is None:
            return
        if not hmac.compare_digest(want[0], ack):
            return
        if queued and p.status not in ("waiting-approval", "offline"):
            self.run(self.engine.on_hook_ack(bid, ack))
            self.run(self.engine.on_confirm(bid, "opencode:queued"))
        else:
            self.run(self.engine.on_expire(bid, "no_ack"))

    def hook_ack(self, conn: "HttpConn", params: dict[str, Any]) -> dict[str, Any]:
        bid = params.get("batch_id")
        ack = params.get("ack")
        if isinstance(bid, int) and not isinstance(bid, bool) and isinstance(ack, str) and len(ack) <= 64:
            self.run(self.engine.on_hook_ack(bid, ack))
        return {}

    def _note_model(self, p: Participant, model: Any) -> None:
        """A verified session's hook reported its model: one ``model`` event per
        change, so ``switchboard report`` can name the model per participant (§12.6)."""
        if not _model_ok(model) or self._models.get(p.id) == model:
            return
        self._models[p.id] = model
        self.store.add_event("model", participant_id=p.id, data={"model": model})

    def _record(self, harness: str, event: str, params: dict[str, Any]) -> None:
        """SWITCHBOARD_RECORD_PAYLOADS (test mode): keep the allowlisted fields a hook sent."""
        if self.record_dir is None:
            return
        try:
            self.record_dir.mkdir(parents=True, exist_ok=True)
            keep = {k: v for k, v in params.items() if k != "t"}
            with open(self.record_dir / f"{harness}.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"event": event, "params": keep}) + "\n")
        except OSError:
            pass

    # ============================================================ liveness
    def end_device(self, device: str, why: str) -> int:
        """End every session of an agent device: its token was revoked, or its person removed.
        Each leaves its rooms with "left (<device> <why>)". Returns how many ended."""
        n = 0
        for p in self.store.joined_participants():
            if p.host != device:
                continue
            n += 1
            for m in self.store.end_participant(p.id, why):
                self.on_membership_ended(m.id, why)
                room = self.store.room_by_id(m.room_id)
                if room is not None:
                    self.svc._post(
                        room,
                        sender_name=m.screen_name,
                        sender_kind="agent",
                        sender_harness=p.harness,
                        sender_membership_id=m.id,
                        via="system",
                        kind="leave",
                        text=f"left ({device} {why})",
                        sender_host=device,
                    )
        if n:
            log.info("device %s: %d session(s) ended (%s)", device, n, why)
        return n


# ----------------------------------------------------------------------------
def _s(v: Any, n: int = 128) -> str | None:
    return v[:n] if isinstance(v, str) and v else None


def parse_hook_event(harness: str, event: str, p: dict[str, Any]) -> HookEvent:
    """Validate a hook report's params into a HookEvent (unknown keys are ignored)."""
    toks: list[tuple[int, str]] = []
    raw = p.get("tokens")
    if isinstance(raw, list):
        for t in raw[:20]:
            if (
                isinstance(t, (list, tuple))
                and len(t) == 2
                and isinstance(t[0], int)
                and not isinstance(t[0], bool)
                and isinstance(t[1], str)
            ):
                if TOKEN_RE.fullmatch(f"yk:b{t[0]}.{t[1]}"):
                    toks.append((t[0], t[1]))
    ok = p.get("ok")
    t = p.get("t")
    mw = p.get("max_wait_s")
    return HookEvent(
        harness=harness,
        event=event,
        sid=_s(p.get("sid")),
        gen=_s(p.get("gen")),
        tool=_s(p.get("tool")),
        tool_use_id=_s(p.get("tool_use_id")),
        ok=ok if isinstance(ok, bool) else None,
        stop_hook_active=p.get("stop_hook_active") if isinstance(p.get("stop_hook_active"), bool) else None,
        source=_s(p.get("source"), 32),
        reason=_s(p.get("reason"), 64),
        permission_mode=_s(p.get("permission_mode"), 32),
        notification=_s(p.get("ntype"), 32),
        tokens=tuple(toks),
        subagent_bg=p.get("subagent_bg") is True,
        t=float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else None,
        max_wait_s=float(mw) if isinstance(mw, (int, float)) and not isinstance(mw, bool) else None,
        aborted=p.get("aborted") is True,
        again=p.get("again") is True,
    )
