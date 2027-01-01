"""RoomService: the broker's room operations (DESIGN.md §3, §10; a room's members, §63).

The human side: rooms, history, the member list (and one member's detail, for
the web UI's Inspector), human messages and commands. Agent operations live in
``broker/agents.py`` (AgentService) and
plug into the same persist-then-publish flow through ``self.delivery``.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from switchboard import __version__, build_info, db, plugin_versions, store_engine
from switchboard.broker import agent_icons, catchup, cloud_agents
from switchboard.broker import commands as cmds
from switchboard.broker.commands import Actor, CommandError
from switchboard.broker.hub import Hub
from switchboard.clock import Clock, SystemClock
from switchboard.config import Config, DeliveryCfg
from switchboard.delivery.rules import (
    HUMANS_MENTION,
    broadcast_targets,
    mentions_humans,
    parse_broadcast,
    parse_mentions,
)
from switchboard.envelope import clean
from switchboard.files import FILE_ID_RE, MESSAGE_FILES_MAX, clean_name, with_card
from switchboard.meeting import voices
from switchboard.meeting.keys import PLATFORMS, fingerprint
from switchboard.models import (
    AGENT_PICTURES_MAX,
    CONTINUE_PATHS,
    HOOK_PATHS,
    MAX_PINS,
    PRIO_LABEL,
    PULL_PATHS,
    SCREEN_NAME_RE,
    AgentIcon,
    Coordinator,
    InvalidName,
    Meeting,
    Member,
    Membership,
    Message,
    Participant,
    Pin,
    Room,
    StoredFile,
    closed_room_name,
    display_room,
    look_field,
    normalize_room,
    parse_picture,
    tier_label,
)
from switchboard.redact import redact
from switchboard.report import _safe
from switchboard.store import NO_ROOM_DELETE_ON_POSTGRES, Ambiguous, Conflict, NotFound, Store, StoreError

log = logging.getLogger("switchboard.service")
MAX_MESSAGE_ID = 2**63 - 1  # SQLite INTEGER; larger Python ints raise OverflowError at the query


def is_member(room: Room, joined: Iterable[int] | dict[int, Any], one_person: bool) -> bool:
    """Is a person a member of ``room``, someone ``@humans``, Home's "waiting on you", the unread badges
    and notifications reach there (§63, #843)? ``joined``: the ids of the rooms they are in
    (``room_people``). A private room's people are its members (§44). A public room's members are the
    people who joined it, except on a broker with one person, where that person is in every room as
    before, and nothing on their screen changes. Who an agent answers to is not this: see
    ``RoomService.room_humans``."""
    return room.id in joined or (not room.private and one_person)


class ServiceError(Exception):
    """Maps onto RPC error codes and HTTP statuses."""

    HTTP = {
        "bad_request": 400,
        "unauthorized": 401,
        "forbidden": 403,
        "not_found": 404,
        "name_taken": 409,
        "conflict": 409,
        "paused": 409,
        "internal": 500,
    }

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    @property
    def http_status(self) -> int:
        return self.HTTP.get(self.code, 400)


@dataclass
class BrokerInfo:
    """Facts about the running broker that /status and sys.status report."""

    pid: int = field(default_factory=os.getpid)
    port: int = 0
    started_at: float = field(default_factory=time.time)
    test_mode: bool = False
    home: str = ""
    url: str = ""  # the web UI's address, as browsers reach it


class DeliveryHooks(Protocol):
    """What RoomService tells the delivery side (implemented by AgentService)."""

    def on_message(self, msg: Message) -> None: ...

    def on_command(self, room: Room, name: str, membership_id: int | None) -> None: ...

    def on_membership_ended(self, membership_id: int, reason: str) -> None: ...

    def on_memberships_ended(self, membership_ids: list[int], reason: str) -> None: ...

    def parked_reason(self, membership_id: int) -> str | None: ...

    def wakes_at(self, membership_id: int) -> float | None: ...

    def not_connected_for(self, participant_id: int, status: str, heard_at: float | None) -> float | None: ...


def _hhmmss(ts: float | None) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "--:--:--"


# Engine warnings that open with a fixed phrase (loop guard, wake budget, watchdog), and
# the broker's "⚠ " notices (/catchup's approvals-off warning, §26). A notice's level isn't a
# column, so these are recognised by text to keep them styled as warnings in history and
# replays too (§22). Only the broker writes system notices.
WARN_NOTICE_PREFIXES = ("loop guard:", "the wake budget for this hour is used up", "watchdog:", "⚠ ")


def message_dict(m: Message) -> dict[str, Any]:
    """The §5.5 client shape. Text is display-cleaned (control characters dropped)."""
    d: dict[str, Any] = {
        "id": m.id,
        "ts": m.ts,
        "from": m.sender_name,
        "harness": m.sender_harness,
        "sender_kind": m.sender_kind,
        "via": m.via,
        "kind": m.kind,
        "text": clean(m.text),
        "reply_to": m.reply_to,
        "mentions": m.mentions,
        # the device host of an agent sender (DESIGN.md §49); None on this machine
        "host": m.sender_host,
    }
    if m.kind == "notice" and m.sender_kind == "system" and m.text.startswith(WARN_NOTICE_PREFIXES):
        d["level"] = "warn"
    return d


def with_files(d: dict[str, Any], files: list[Any]) -> dict[str, Any]:
    """Stored files this message names, so the page can turn the card into a download link.

    Messages are not edited. A local path stays in the text; the page matches it to this list.
    A ``switchboard:file/<id>`` line is itself the link. Tokens are never included.
    """
    shown = [{"id": f.id, "name": f.name, "state": f.state} for f in files if f.state == "stored"]
    if shown:
        d["files"] = shown
    return d


PIN_TEXT_MAX = 300  # a pin's text in the room header: the strip shows its first line


def pin_dict(p: Pin) -> dict[str, Any]:
    """One pinned message as the web UI's header strip shows it (#292, DESIGN.md §48): who said
    it, who pinned it, and its text display-cleaned and cut (the message itself has the rest)."""
    m = p.message
    text = clean(m.text)
    return {
        "id": m.id,
        "ts": m.ts,
        "from": m.sender_name,
        "harness": m.sender_harness,
        "sender_kind": m.sender_kind,
        "host": m.sender_host,
        "text": text[:PIN_TEXT_MAX],
        "cut": len(text) > PIN_TEXT_MAX,
        "pinned_by": p.pinned_by,
        **_sender_look(m),
    }


def _sender_look(m: Message) -> dict[str, Any]:
    """An agent's line's ``look``, or nothing: people, system lines and calls never have one (#1281)."""
    return look_field(m.sender_look) if m.sender_kind == "agent" else {}


def member_dict(m: Member) -> dict[str, Any]:
    d = _member_dict(m)
    d.update(look_field(m.look))  # present only when set (#1281)
    if m.avatar:  # present only when set, so every other member's frame is as it was (#1072)
        d["avatar"] = m.avatar
    return d


def _member_dict(m: Member) -> dict[str, Any]:
    return {
        "name": m.name,
        "harness": m.harness,
        "status": m.status,
        "tier": m.tier,
        "tier_note": m.tier_note,
        "away": clean(m.away) if m.away else None,
        "status_line": clean(m.status_line) if m.status_line else None,
        "status_line_at": m.status_line_at,
        "status_line_stale": m.status_line_stale,
        "status_line_remaining_s": m.status_line_remaining_s,
        "approval_mode": m.approval_mode,
        "held": m.held,
        "listen": m.listen,  # opt-in to call chatter (§52.1)
        # the Kokoro voice its @call lines are spoken in (§52.6): the one a person pinned, else its default
        "voice": voices.effective(m.call_voice, m.name),
        "voice_pinned": m.call_voice is not None,
        "quiet": m.quiet,  # wake only for what is addressed (#548, §50)
        # a cloud agent its Claude routine wakes (§49.17): the last fire's time and result; None for the rest
        "routine": None if m.routine is None else dict(m.routine),
        # the room's coordinator (§50.2): the actions ticked for it (empty: none yet); None for the rest
        "coordinator": None if m.coordinator is None else list(m.coordinator),
        "queued": m.queued,
        # when the hold on unaddressed chatter (#137) lets the queued messages wake it, or None
        "wakes_at": m.wakes_at,
        "inflight": m.inflight,
        "parked": m.parked,
        "parked_reason": m.parked_reason,
        # a cloud agent's waiting messages, neutral (§8.5, §49.16); ``shown_as`` is "claude" for a Claude Code
        # client name: the text label only, never the tile. The client name and version stay in the detail
        "unread_note": m.unread_note,
        "shown_as": m.shown_as,
        # the member's device (§49.1): '' only for a scripted test agent
        "host": m.host,
        # whose agent it is, by display name (#496, §29.10), or None: the page then shows no owner
        "owner": m.owner,
        "claims": list(m.claims),
        # the plugin's version and whether its major matches this server's (§49.13); "" when nothing is known
        "plugin_state": m.plugin_state,
        "plugin_version": m.plugin_version,
        "plugin_note": m.plugin_note,
        # when it was last heard from, if it is not connected: no wait open, quiet too long (#814, §49.14)
        "not_connected_since": m.not_connected_since,
    }


def member_label(m: Member) -> str:
    """``bench@laptop`` for a member on a device, the plain name on this machine."""
    return f"{m.name}@{m.host}" if m.host else m.name


# ------------------------------------------------------ the Inspector (§29)
# ``RoomService.member_detail`` answers the web UI's GET /api/rooms/{slug}/members/{name}.
# It is human-only (the web session) and read-only. Security reasoning:
#  - Events carry engine-internal ``data`` (reasons, statuses, ids). Nothing of it is passed
#    through: each timeline entry is rebuilt from a per-kind whitelist of plain numbers,
#    known path names and scrubbed, capped strings (``report._safe``: paths and emails out).
#  - No message text ever leaves here: queued items and ``said`` entries are ids only, and
#    the browser resolves them against the history it already shows the human.
#  - The session id is shown to the human only, as in /who (``session_handles``).
TIMELINE_LIMIT = 6
QUEUED_LIMIT = 50
# every delivery path the engine uses (models.py, report.py); anything else is reported as "other"
# rather than echoed. Older databases also hold the paths of the pushes of earlier releases.
KNOWN_PATHS = PULL_PATHS | HOOK_PATHS | CONTINUE_PATHS


def _num(v: Any) -> int | float | None:
    """A plain number from event data, else None (bools and strings are not numbers here)."""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _text(v: Any, cap: int) -> str | None:
    """A free-form string from event data or the participant row: scrubbed and capped."""
    return clean(_safe(v))[:cap] if isinstance(v, str) else None


def when_text(ts: float) -> str:
    """A time for a sentence the broker writes, in UTC with the weekday: ``Tue 14:02 UTC``."""
    return time.strftime("%a %H:%M UTC", time.gmtime(ts))


def _sender_label(name: str, host: str | None) -> str:
    return f"{name}@{host}" if host else name


# The status sources a real turn end writes: the engine's Stop and Interrupt hooks set the
# member idle with ``f"hook:{E}"``. The ``stop:*`` sources (engine.STOP_BUSY_SRCS: followup,
# block, rearm) are the opposite: switchboard kept the turn going and marked the agent busy.
TURN_END_SRCS = frozenset({"hook:Stop", "hook:Interrupt"})


def _last_seen(t: dict[str, Any]) -> tuple[float | None, str | None]:
    """The member's newest sign of life and what it was: ``said`` (its last say()),
    ``passed`` (a pass() in this room), ``turn ended`` (a Stop or Interrupt hook was the last
    status report, ``TURN_END_SRCS``), else ``seen``. ``(None, None)`` when nothing is known."""
    seen, said, passed = t.get("last_seen"), t.get("last_say_at"), t.get("last_pass_at")
    known = [x for x in (seen, said, passed) if x is not None]
    if not known:
        return None, None
    top = max(known)
    if said is not None and said == top:
        return top, "said"
    if passed is not None and passed == top:
        return top, "passed"
    src = t.get("status_src")
    if src in TURN_END_SRCS and seen == top:
        return top, "turn ended"
    return top, "seen"


# what a desktop broker, with one person, says to a private room (§44.1)
PRIVATE_NEEDS_PEOPLE = "private rooms are for a hosted broker, with people"


class RoomService:
    def __init__(
        self,
        store: Store,
        hub: Hub,
        cfg: Config,
        info: BrokerInfo,
        clock: Clock | None = None,
    ):
        self.store = store
        self.hub = hub
        self.cfg = cfg
        self.info = info
        self.clock = clock or SystemClock()
        self.on_room_changed: list[Callable[[Room, str], None]] = []
        # The delivery side (AgentService); None in unit tests of the human side.
        self.delivery: DeliveryHooks | None = None
        # what a cloud agent's routine wake says for Members (§49.17, #1060): set once the broker is up
        self.routine_status: Callable[[int], dict[str, Any] | None] = lambda participant_id: None
        self.boards: Any = None  # the review boards (broker/reviews.py Boards), for /review (§37.8)
        self.meetings: Any = None  # the call bridge (meeting/bridge.py), for /meeting (§52)
        self.hosted_calls: Any = None  # the calls hosted on people's machines (meeting/hosted.py, §54)
        # open calls across the apps sharing a HostPolicy (§52); the lifespan sets it, else this home's own
        self.open_calls_across_host: Callable[[], int] | None = None
        self.talker: Any = (
            None  # the calls' fast talker (meeting/talker.py, §52.11), when the lifespan wires it
        )
        self.attachments: Any = None  # files a room holds (files.py, §53)
        # participant id -> the plugin version its last MCP call reported (None: none that parses), §49.13
        self.plugin_seen: dict[int, str | None] = {}
        # participant id -> the client name and version a cloud agent's last call reported (a claim, §49.16)
        self.client_seen: dict[int, dict[str, str]] = {}
        hub.set_members_source(self._members_snapshot)
        hub.set_settings_source(self._settings_snapshot)

    # ---------------------------------------------------------------- lookups
    def room(self, name: str) -> Room:
        try:
            n = normalize_room(name)
        except InvalidName as e:
            raise ServiceError("bad_request", str(e)) from None
        room = self.store.get_room(n)
        if room is None:
            if self.store.closed_rooms(n):
                raise ServiceError(
                    "not_found",
                    f"no such room: {n} (it is closed: reopen it from Closed rooms in the web UI)",
                )
            raise ServiceError("not_found", f"no such room: {n}")
        return room

    def settings(self, room: Room) -> dict[str, Any]:
        room = self.store.refill_budget(room.id)
        return {
            "paused": room.paused,
            "paused_reason": room.paused_reason,
            "budget_remaining": room.budget_remaining,
            "budget_per_hour": room.budget_per_hour,
            "budget_reset_at": room.budget_reset_at,
            "hop_count": room.hop_count,
            "hop_limit": room.hop_limit,
            "test_mode": self.info.test_mode,
            "meeting": self.meeting_state(room),
            # the room's hands-free calls (§52.3): shown to everyone in the room, so nobody is surprised
            "hands_free": {"voice": room.call_voice, "listen": room.call_listen},
            "quiet": room.quiet,  # agents that join here join quiet (§50.1, #975)
            "review_on_link": room.review_on_link,  # an agent's new PR link asks for a review (§37.16)
            "cloud_agents": room.cloud_agents,  # a cloud agent may join here (§49.16)
        }

    def room_dict(self, room: Room) -> dict[str, Any]:
        return {
            "id": room.id,  # a room closed and re-created keeps its name, not its id (§28.4)
            "name": room.name,
            "slug": room.slug,
            "created_at": room.created_at,
            "members": len(self.store.active_names(room.id)),
            "last_id": self.store.last_message_id(room.id),
            "settings": self.settings(room),
            "rules": room.rules_text,
            "pins": self.pins_payload(room),
            # a private room's people, who alone see it (§44); a public room's members, who are pinged
            # there (§63)
            "private": room.private,
            "people": self.room_people_names(room),
        }

    # ------------------------------------------------------ pinned decisions (#292, §48)
    def pins_payload(self, room: Room) -> list[dict[str, Any]]:
        pins = self.store.pins(room.id)
        cloud = cloud_agents.HARNESS
        avatars = self.avatars_of(
            p.message.sender_membership_id for p in pins if p.message.sender_harness == cloud
        )
        out = []
        for p in pins:
            d = pin_dict(p)
            if p.message.sender_membership_id in avatars:
                d["avatar"] = avatars[p.message.sender_membership_id]
            out.append(d)
        return out

    def pin_message(self, room: Room, message_id: int, by: str) -> tuple[bool, Message]:
        """Pin a chat message of ``room`` (a person's call: only ``/pin`` reaches this, and an
        agent's ``say`` is never parsed). ``(False, msg)`` if it already was. A room has at most
        ``MAX_PINS``; a sixth is refused, with what to do. The page is told on the next
        ``pins_changed``."""
        msg = self._chat_message(room, message_id)
        try:
            return self.store.pin_add(room.id, msg.id, by), msg
        except Conflict:
            raise ServiceError(
                "conflict",
                f"{room.name} has {MAX_PINS} pinned messages already: unpin one first (/unpin <message id>)",
            ) from None

    def unpin_message(self, room: Room, message_id: int) -> tuple[bool, Message]:
        msg = self._chat_message(room, message_id)
        return self.store.pin_remove(room.id, msg.id), msg

    def _chat_message(self, room: Room, message_id: int) -> Message:
        msg = self.store.get_message(message_id) if 0 < message_id <= MAX_MESSAGE_ID else None
        if msg is None or msg.room_id != room.id or msg.kind != "chat":
            raise ServiceError("not_found", f"no chat message {message_id} in {room.name}")
        return msg

    def rooms(self, viewer: int | None = None) -> list[dict[str, Any]]:
        """The open rooms ``viewer`` sees (§44): every public one, and the private ones they're in."""
        return [self.room_dict(r) for r in self.visible_rooms(viewer)]

    def visible_rooms(self, viewer: int | None) -> list[Room]:
        """The open rooms ``viewer`` sees, by name: ``visible`` applied to each, the one rule (§44). The
        web's list and an agent's ``rooms()`` (§59) both come from here."""
        return [r for r in self.store.list_rooms() if self.visible(r, viewer)]

    # ------------------------------------------------------------ private rooms (§44)
    def visible(self, room: Room, viewer: int | None) -> bool:
        """Can ``viewer`` see ``room``: a person's id, 0 the owner, as a web session is keyed?
        None is the local CLI and the broker itself, run by the machine's owner, who holds the
        database anyway (§44.4). A public room, everyone signed in; a private one, its people."""
        return not room.private or viewer is None or viewer in self.store.room_people(room.id)

    def room_for(self, name: str, viewer: int | None) -> Room:
        """``room(name)``, for ``viewer``: a private room they aren't in is "no such room", in the
        words of one that doesn't exist, so its name isn't confirmed either."""
        try:
            room = self.room(name)
        except ServiceError as e:
            # a closed private room's "reopen it from Closed rooms" hint would confirm it too
            closed = self.store.closed_rooms(normalize_room(name)) if e.code == "not_found" else []
            if closed and not any(self.visible(r, viewer) for r in closed):
                raise ServiceError("not_found", f"no such room: {normalize_room(name)}") from None
            raise
        if not self.visible(room, viewer):
            raise ServiceError("not_found", f"no such room: {room.name}")
        return room

    @staticmethod
    def person_key(person_id: int | None) -> int:
        """A web session's person as ``room_people`` keys them: 0 for the owner."""
        return 0 if person_id is None else person_id

    def open_calls(self) -> int:
        """Calls joining or live, across every app sharing this one's host policy (§52)."""
        if self.open_calls_across_host is not None:
            return self.open_calls_across_host()
        return self.store.count_open_meetings()

    def person_name(self, key: int) -> str | None:
        if key == 0:
            return self.cfg.human_name
        p = self.store.person(key)
        return p.name if p is not None and p.removed_at is None else None

    def person_by_name(self, name: str) -> int | None:
        """The key of the person called ``name`` (any case), or None."""
        n = name.strip().lower().lstrip("@")
        if n == self.cfg.human_name.lower():
            return 0
        p = self.store.person_named(n)
        return p.id if p is not None else None

    def room_people_names(self, room: Room) -> list[str]:
        return [n for k in self.store.room_people(room.id) if (n := self.person_name(k)) is not None]

    def room_humans(self, room: Room) -> list[str]:
        """The people an agent in ``room`` answers to: everyone in a public room (§32), the
        room's own people in a private one (§44). Not a public room's members (§63): joining or
        leaving one changes who is pinged there, never who agents answer to."""
        return self.room_people_names(room) if room.private else self.people_names()

    # ------------------------------------------------------------ a public room's members (§63)
    def one_person(self) -> bool:
        """One person on this broker (a desktop, or a hosted one with only its admin): every public
        room is theirs, and nothing about joining or leaving shows (§63)."""
        return not self.store.people()

    def solo_room(self, room: Room) -> bool:
        """A public room on a broker with one person: theirs with or without a row (``is_member``), so what
        they open or post there is recorded as a row (``Store.room_person_used``), and the day a second
        person is added their rooms are the ones they used, as day one counts them (§63)."""
        return not room.private and self.one_person()

    def agent_joined(self, room: Room, key: int, agent: str) -> bool:
        """An agent of the person ``key`` joined ``room``: they are a member of it now (§63, the
        maintainer's call on #843), and their sidebar says "joined with <agent>" until they open it.
        Nothing is posted: the agent's own join line is in the room. A private room's agents are its
        people's already (§44.3). With one person, the row is kept quietly for the day a second
        person comes, and nothing is shown or moved. Only writes, so ``AgentService.join`` makes them
        part of the agent's own membership's transaction: the agent and its person are in the room
        together or not at all (a join tried again by the same session is a rejoin, which never adds
        its person). True when pages should be told, with ``rooms_changed`` after the commit."""
        if room.private:
            return False
        one = self.one_person()
        with self.store.tx():
            if not self.store.room_person_add(room.id, key, key, None if one else agent[:64]):
                return False
            self.store.add_event(
                "room_people", room_id=room.id, data={"what": "join", "person": key, "with": agent}
            )
            if not one:
                self._member_from_now(room, key)
        return not one

    def _member_from_now(self, room: Room, key: int) -> None:
        """A new member starts from now: what was said before they joined is the room's history, read when
        they open it, not waiting on them or counted unread (their seen mark, §55.8, moves to the newest
        message). Leaving does the same: nothing of the room waits on them any more."""
        self.store.home_mark_seen(key, room.id, self.store.last_message_id(room.id))

    def _public_people(self, room: Room, key: int | None, name: str, by: int, add: bool) -> str:
        """Join, add someone to, or leave a public room (§63). Anyone who sees the room may join it; a
        member may add another person; a person leaves only themself. Either way their seen mark moves
        to the newest message (``_member_from_now``): leaving clears their unread there, so nothing of it
        waits on them. Their agents stay. With one person every public room is theirs, so there is
        nothing to join or leave."""
        if self.one_person():
            raise ServiceError(
                "bad_request", f"{room.name} is everyone's: there is only one person on this switchboard"
            )
        who = None if key is None else self.person_name(key)
        if key is None or who is None:
            raise ServiceError("not_found", f"no such person: {name.strip().lstrip('@')}")
        by_name = self.person_name(by) or "someone"
        # the row, its event, the notice and the seen mark are one transaction: a member who joined without
        # their mark moving would see old questions, and trying again would only say "you're in already"
        with self.store.tx():
            people = self.store.room_people(room.id)
            if add:
                if key != by and by not in people:
                    raise ServiceError("bad_request", f"join {room.name} first to add someone to it")
                if not self.store.room_person_add(room.id, key, by):
                    raise ServiceError(
                        "conflict",
                        f"you're in {room.name} already" if key == by else f"{who} is in {room.name} already",
                    )
                if key == by:
                    what, text, reply = "join", f"{who} joined {room.name}", f"you joined {room.name}"
                else:
                    what, text, reply = "add", f"{by_name} added {who} to {room.name}", f"added {who}"
            else:
                if key not in people:
                    raise ServiceError("not_found", f"{who} isn't in {room.name}")
                if key != by:
                    raise ServiceError(
                        "bad_request", f"people leave {room.name} themselves: you can't take {who} out of it"
                    )
                self.store.room_person_remove(room.id, key)
                what, text, reply = "leave", f"{who} left {room.name}", f"you left {room.name}"
            self.store.add_event("room_people", room_id=room.id, data={"what": what, "person": key, "by": by})
            notice = self.store.insert_message(
                room.id,
                sender_name="switchboard",
                sender_kind="system",
                via="system",
                kind="notice",
                text=text,
            )
            self._member_from_now(room, key)
        # published once it is all stored (as /close and a rename do)
        self.hub.message(room.name, self.message_frame(notice))
        self.rooms_changed()
        return reply

    def host_person(self, host: str) -> int:
        """Whose agents run on ``host`` (§44.3): a device with a live agent token is its person's
        (§49.1); this machine, and a host nothing vouches for any more, is the owner's."""
        if not host:
            return 0
        t = self.store.agent_token_for_device(host)
        if t is not None:
            return t.person_id if t.person_id is not None else 0
        return 0

    def agent_owner(self, host: str, room: Room | None = None) -> str | None:
        """The display name of the person whose agent runs on ``host``, to show next to it (#496,
        §29.10), or None. Stricter than ``host_person``, which falls back to the machine's owner so a
        private room's gate fails closed: a name on screen is a claim about someone, so it needs
        something to stand on. That is a live agent token for the device (§49.1), whose person is
        still here and whose name is a screen name, never an email. In a private room (§44) the
        person has to be one of its people: a name is shown only where the agent already is."""
        t = self.store.agent_token_for_device(host) if host else None
        if t is None:
            return None
        key = self.person_key(t.person_id)
        if room is not None and room.private and key not in self.store.room_people(room.id):
            return None
        name = self.person_name(key)
        return name if name is not None and SCREEN_NAME_RE.fullmatch(name) else None

    def add_room_person(self, room: Room, name: str, by: int) -> str:
        """Add a person to a private room (any of its people may, §44.2), or join or add someone to a
        public one (§63)."""
        if not room.private:
            return self._public_people(room, self.person_by_name(name), name, by, add=True)
        key = self.person_by_name(name)
        if key is None:
            raise ServiceError("not_found", f"no such person: {name.strip().lstrip('@')}")
        who, by_name = self.person_name(key), self.person_name(by) or "someone"
        if not self.store.room_person_add(room.id, key, by):
            raise ServiceError("conflict", f"{who} is in {room.name} already")
        self.store.add_event("room_people", room_id=room.id, data={"what": "add", "person": key, "by": by})
        self.post_notice(room, f"{by_name} added {who} to {room.name}")
        self.rooms_changed()
        return f"added {who}"

    def remove_room_person(self, room: Room, name: str, by: int) -> str:
        """Take a person out of a private room, with their agents (§44.3). A person may leave. In a
        public room a person only leaves, and their agents stay (§63)."""
        if not room.private:
            return self._public_people(room, self.person_by_name(name), name, by, add=False)
        key = self.person_by_name(name)
        people = self.store.room_people(room.id)
        if key is None or key not in people:
            raise ServiceError("not_found", f"{name.strip().lstrip('@')} isn't in {room.name}")
        if people == [key]:
            raise ServiceError(
                "bad_request", f"the last person can't leave {room.name}: /close it instead, from the room"
            )
        self._drop_person(room, key)
        who, by_name = self.person_name(key), self.person_name(by) or "someone"
        self.store.add_event("room_people", room_id=room.id, data={"what": "remove", "person": key, "by": by})
        self.post_notice(
            room, f"{who} left {room.name}" if key == by else f"{by_name} removed {who} from {room.name}"
        )
        self.rooms_changed()
        return f"removed {who}" if key != by else f"you left {room.name}"

    def _drop_person(self, room: Room, key: int) -> None:
        """``key`` out of ``room``: their row, their pages' subscriptions, their agents' memberships and a
        call hosted from their machine (§54): it would keep posting into a room they no longer have."""
        self.hub.unsubscribe_person(room.name, key)  # first, so no frame below reaches their pages
        self.store.room_person_remove(room.id, key)
        for m in self.store.members(room.id):
            p = self.store.get_participant(m.participant_id)
            if p is None or self.host_person(p.host) != key:
                continue
            self.store.end_membership(m.membership_id, "person_left")
            if self.delivery is not None:
                self.delivery.on_membership_ended(m.membership_id, "person_left")
            self._post(
                room,
                sender_name=m.name,
                sender_kind="agent",
                sender_harness=m.harness,
                sender_membership_id=m.membership_id,
                via="system",
                kind="leave",
                text="left: its person is no longer in the room",
                sender_host=m.host or None,
            )
        call = self.store.open_meeting(room.id)
        if (
            self.hosted_calls is not None
            and call is not None
            and call.hosted
            and (call.owner_person_id or 0) == key  # a kept person's call, and the broker's bot, run on
        ):
            self.hosted_calls.end(call, "host_left")
        self.hub.members_changed(room.name)

    def make_room_private(self, room: Room, admin_key: int, *, hosted: bool) -> Room:
        """An admin turns a public room private (§44.1, #1185): its people (§63) keep it, and the admin
        joins them; everyone else loses it as a person leaving a private room does (``_drop_person``).
        One way: nothing sets ``rooms.private`` back. The route has checked that the caller is an admin."""
        if not hosted:
            raise ServiceError("bad_request", PRIVATE_NEEDS_PEOPLE)
        if room.closed:
            raise ServiceError("bad_request", f"{room.name} is closed")
        if room.private:
            raise ServiceError("conflict", f"{room.name} is private already")
        by_name = self.person_name(admin_key) or "an admin"
        with self.store.tx():
            if not self.store.set_room_private(room.id):
                raise ServiceError("conflict", f"{room.name} is private already")
            self.store.room_person_add(room.id, admin_key, admin_key)
            keep = set(self.store.room_people(room.id))
            self.store.add_event(
                "room_private", room_id=room.id, data={"by": admin_key, "people": sorted(keep)}
            )
        private = self.store.room_by_id(room.id)
        assert private is not None
        drop = [k for k in [0] + [p.id for p in self.store.people()] if k not in keep]
        # agents whose person the room never listed and who isn't on that list either (a gone token)
        for m in self.store.members(private.id):
            p = self.store.get_participant(m.participant_id)
            if p is not None and (gone := self.host_person(p.host)) not in keep and gone not in drop:
                drop.append(gone)
        for key in drop:  # every page first: the leave lines below are the room's, not theirs
            self.hub.unsubscribe_person(private.name, key)
        for key in drop:
            self._drop_person(private, key)
        self.post_notice(private, f"{private.name} was made private by {by_name}")
        self.rooms_changed()
        return private

    def person_gone(self, person_id: int) -> None:
        """Someone removed from switchboard leaves every private room, with their agents (§44.3), and
        every public room they were a member of, quietly (§63): their agents there leave because their
        tokens were revoked, not because of this."""
        for rid in self.store.rooms_of_person(person_id):
            room = self.store.room_by_id(rid)
            if room is not None and room.private:
                self._drop_person(room, person_id)
                self.post_notice(room, f"a person removed from switchboard left {room.name}")
            elif room is not None:
                self.store.room_person_remove(room.id, person_id)
        self.rooms_changed()

    def private_rooms(self) -> list[dict[str, Any]]:
        """For the admin (§44.4): every private room's name and people, never its contents."""
        out = []
        for r in self.store.list_rooms():
            if r.private:
                out.append({"name": r.name, "people": self.room_people_names(r), "created_by": r.created_by})
        return out

    def can_reopen(self, room: Room, viewer: int | None) -> bool:
        """The existing Reopen conditions (§28.4, §44): closed, visible, and its name is free.
        The write still checks these at the route and store, since the name can be taken meanwhile."""
        return room.closed and self.visible(room, viewer) and self.store.get_room(room.display_name) is None

    def closed_room_dicts(self, viewer: int | None = None) -> list[dict[str, Any]]:
        """The closed rooms ``viewer`` sees, newest first (the web's Closed rooms panel,
        ``switchboard rooms --closed``; DESIGN.md §28.4, §44)."""
        out = []
        for r in self.store.list_rooms(closed=True):
            if not self.visible(r, viewer):
                continue
            ev = self.store.latest_close_event(r.id)
            out.append(
                {
                    "id": r.id,
                    "name": r.name,
                    "display": r.display_name,
                    "created_at": r.created_at,
                    "closed_at": ev.ts if ev is not None else None,
                    "closed_by": ev.data.get("by") if ev is not None else None,
                    "messages": self.store.count_messages(r.id),
                    "reopenable": self.can_reopen(r, viewer),
                }
            )
        return out

    def avatars_of(self, membership_ids: Iterable[int | None]) -> dict[int, str]:
        """The avatar a cloud agent shows in place of the cloud tile (#1072, §29.11), by membership: where
        its token's connector sign-in answered, through the one table in ``cloud_agents``. Never from what the
        agent sent. Only cloud agents' memberships are asked about; the rest get no entry."""
        hosts = self.store.cloud_signed_in_from([i for i in membership_ids if i is not None])
        return {i: a for i, h in hosts.items() if (a := cloud_agents.avatar_for(h))}

    def message_frame(self, m: Message) -> dict[str, Any]:
        return self.message_frames([m])[0]

    def message_frames(self, msgs: list[Message]) -> list[dict[str, Any]]:
        grouped = self.store.files_by_message([m.id for m in msgs])
        cloud = [m.sender_membership_id for m in msgs if m.sender_harness == cloud_agents.HARNESS]
        avatars = self.avatars_of(cloud) if cloud else {}
        out = []
        for m in msgs:
            d = with_files(message_dict(m), grouped.get(m.id, []))
            d.update(_sender_look(m))
            if m.sender_membership_id in avatars:
                d["avatar"] = avatars[m.sender_membership_id]
            out.append(d)
        return out

    def history(self, name: str, after: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        room = self.room(name)
        return self.message_frames(self.store.history(room.id, after, limit))

    def history_around(
        self, room: Room, message_id: int, before: int = 20, after: int = 20
    ) -> list[dict[str, Any]]:
        """The window of ``room`` around one message (§58.5). A message that is not this room's is
        "no such message", whatever room it is in."""
        msgs = self.store.history_around(room.id, message_id, before, after)
        if not msgs:
            raise ServiceError("not_found", f"no message {message_id} in {room.name}")
        return self.message_frames(msgs)

    def agent_in(self, room: Room, name: str) -> tuple[Membership, Participant]:
        """The membership and the session of the agent ``name`` in ``room``: whose look or picture this is."""
        m = self.store.active_membership_by_name(room.id, name.lower())
        p = self.store.get_participant(m.participant_id) if m is not None else None
        if m is None or p is None:
            raise ServiceError("not_found", f"no agent called {clean(name)[:40]} in {room.name}")
        return m, p

    def _look_event(self, room: Room, m: Membership, p: Participant, data: dict[str, Any]) -> None:
        self.store.add_event(
            "look",
            room_id=room.id,
            membership_id=m.id,
            participant_id=p.id,
            data=data,
        )

    def _agent_changed(self, m: Membership, p: Participant, shown: str | None) -> None:
        """A members frame to every room the agent is in now, and to each it has left a ``look`` frame with
        what its tiles show from here on: ``shown``, a picture's id or a look. Only a room's own viewers get
        either."""
        agent = {"name": m.screen_name, "host": p.host, "harness": p.harness, **look_field(shown)}
        for room, here in self.store.agent_rooms(m.screen_name, p.harness, p.host):
            if here:
                self.hub.members_changed(room)
            else:
                self.hub.look(room, agent)

    def set_look(self, room: Room, name: str, look: str | None, by: str) -> None:
        """Give the agent ``name``, found in ``room``, its colour and letters, or take them away (#1281,
        §29.12): in every room, since a look is its name, harness and device's. An admin's act, which the
        route checked; ``look`` is ``parse_look``'s answer. One event, in ``room``; a frame to every room the
        agent is or was in. Setting what it has already writes no event and sends no frame."""
        m, p = self.agent_in(room, name)
        if m.look == look:
            return
        with self.store.tx():
            self.store.set_look(m.screen_name, p.harness, p.host, look)
            self._look_event(room, m, p, {"by": by, "agent": m.screen_name, "old": m.look, "new": look})
        self._agent_changed(m, p, m.picture or look)

    def set_picture(
        self, room: Room, name: str, scheme: str, checked: agent_icons.Checked, data: bytes, by: str
    ) -> AgentIcon:
        """Give the agent ``name``, found in ``room``, one scheme of a picture of its own (#1281, §29.12), in
        every room. An admin's act, which the route checked; ``checked`` is ``agent_icons.check``'s answer
        for ``data``. The first file gives the agent a new id, and so does a change to a picture another agent
        has too (§29.12), with the other scheme's file copied to it, unless there are ``AGENT_PICTURES_MAX``
        ids already. One event, then the ``icons`` frame (the stylesheet changed) and a look's frames. The
        file it has already writes no event and sends no frame."""
        m, p = self.agent_in(room, name)
        picture = m.picture
        with self.store.tx():
            if picture is not None:
                for had in self.store.agent_pictures(picture):
                    if had.scheme == scheme and had.sha256 == checked.sha256:
                        return had
            if picture is None or self.store.picture_shared(picture, m.screen_name, p.harness, p.host):
                if self.store.agent_picture_count() >= AGENT_PICTURES_MAX:
                    raise ServiceError(
                        "conflict",
                        f"this server has {AGENT_PICTURES_MAX} pictures already, which is the most: "
                        "remove one first, from every agent that has it",
                    )
                new = secrets.token_hex(16)
                self.store.set_picture(m.screen_name, p.harness, p.host, new)
                if picture is not None:
                    self.store.agent_picture_copy(picture, new, scheme)
                picture = new
            icon = self.store.agent_picture_set(
                picture, scheme, checked.mime, data, checked.width, checked.height, checked.sha256
            )
            self._look_event(
                room,
                m,
                p,
                {
                    "by": by,
                    "agent": m.screen_name,
                    "picture": "set",
                    "scheme": scheme,
                    "type": icon.mime,
                    "bytes": icon.size,
                    "sha": icon.version,
                },
            )
        self.hub.publish("icons", None, {})
        self._agent_changed(m, p, picture)
        return icon

    def remove_picture(self, room: Room, name: str, by: str) -> bool:
        """Take the agent's picture away, both schemes, in every room, and delete its files (§29.12). False
        when it had none: then nothing is written or sent."""
        m, p = self.agent_in(room, name)
        if m.picture is None:
            return False
        with self.store.tx():
            self.store.set_picture(m.screen_name, p.harness, p.host, None)
            self.store.agent_picture_drop(m.picture)
            self._look_event(room, m, p, {"by": by, "agent": m.screen_name, "picture": "removed"})
        self.hub.publish("icons", None, {})
        self._agent_changed(m, p, m.look)
        return True

    def members(self, name: str) -> list[dict[str, Any]]:
        room = self.room(name)
        return [member_dict(m) for m in self.member_rows(room.id)]

    # ---------------------------------------------------- the plugin's version (§49.13)
    def note_plugin(self, p: Participant, raw: str | None) -> None:
        """A call of session ``p`` over MCP carried ``raw`` in the plugin-version header ("" when it carried
        none; None for a call the broker made itself, which says nothing). Kept in memory, last call wins:
        a restart forgets it until the session's next call, and a session never heard from says nothing."""
        if raw is None or p.harness not in plugin_versions.PINNED:
            return
        if raw == "" and p.harness in plugin_versions.HEADER_NOT_ON_MCP:
            return  # an MCP call of a plugin whose MCP connection can't carry it: not a plugin without one
        self.plugin_seen[p.id] = plugin_versions.parse(raw)

    def note_client(self, p: Participant, info: dict[str, str] | None) -> None:
        """A cloud agent's call carried this ``clientInfo`` (cut as ``agent_http.client_info`` cuts it). Kept
        in memory, last call wins, and used only for what Members shows (§49.16): never for what it may do."""
        if p.harness != cloud_agents.HARNESS or not info or not info.get("name"):
            return
        self.client_seen[p.id] = {"name": info["name"], "version": info.get("version", "")}

    def client_fields(self, participant_id: int) -> dict[str, Any]:
        """A cloud agent's reported client, and the harness a Claude Code name shows it as (label and tile
        only: a cloud token is only ever a cloud agent, so its tier is still cloud)."""
        from switchboard.broker.agent_http import harness_of  # late: agent_http imports this module

        seen = self.client_seen.get(participant_id)
        if seen is None:
            return {}
        shown = "claude" if harness_of(seen["name"]) == "claude" else None
        return {"client_name": seen["name"], "client_version": seen["version"], "shown_as": shown}

    def plugin_check(self, participant_id: int, harness: str) -> plugin_versions.PluginCheck | None:
        if participant_id not in self.plugin_seen:
            return None
        return plugin_versions.check(harness, self.plugin_seen[participant_id])

    def plugin_fields(self, participant_id: int, harness: str) -> dict[str, Any]:
        got = self.plugin_check(participant_id, harness)
        if got is None:
            return {}
        return {"plugin_state": got.state, "plugin_version": got.version, "plugin_note": got.note}

    def plugin_join_note(self, p: Participant) -> str:
        """What a ``join`` answer adds when the caller's plugin is another major, or unknown (§49.13)."""
        got = self.plugin_check(p.id, p.harness)
        if got is None or not got.nags:
            return ""
        if got.state == "major":
            head = (
                f"your switchboard plugin is from release {got.version}, a different major version than"
                f" {got.pinned}, this server's"
            )
            why = "so it may not work with this server"
        else:
            head = (
                f"your switchboard plugin's version is unknown (older than {got.pinned}, or not the plugin)"
            )
            why = "so newer tools may be missing"
        ask = f" Ask your user to update it: {got.update}." if got.update else ""
        return f"\n\n[switchboard] {head}, {why}.{ask}"

    def member_rows(self, room_id: int) -> list[Member]:
        """Buddy-list rows, with the engine's parked state, and whether each can use the review
        board, overlaid."""
        by_member: dict[int, list[dict[str, Any]]] = {}
        now = self.clock.now()
        for claim in self.store.claims_for_room(room_id):
            by_member.setdefault(claim.membership_id, []).append(
                {
                    "key": claim.key,
                    "note": claim.note,
                    "expires_at": claim.expires_at,
                    "remaining_s": max(0.0, claim.expires_at - now),
                }
            )
        room = self.store.room_by_id(room_id)
        owners: dict[str, str | None] = {}
        rows = []
        members = self.store.members(room_id)
        avatars = self.avatars_of(m.membership_id for m in members if m.harness == cloud_agents.HARNESS)
        for m in members:
            if m.host not in owners:
                owners[m.host] = self.agent_owner(m.host, room)
            rows.append(
                dataclasses.replace(
                    m,
                    claims=tuple(by_member.get(m.membership_id, ())),
                    owner=owners[m.host],
                    routine=self.routine_status(m.participant_id) if m.harness == "cloud" else None,
                    avatar=avatars.get(m.membership_id),
                    **self.plugin_fields(m.participant_id, m.harness),
                    **(self.client_fields(m.participant_id) if m.harness == "cloud" else {}),
                )
            )
        if self.delivery is None:
            return rows
        out = []
        for m in rows:
            if m.harness == cloud_agents.HARNESS:
                m = dataclasses.replace(m, unread_note=cloud_agents.unread_line(m.queued, m.routine))
            why = self.delivery.parked_reason(m.membership_id)
            if why:
                m = dataclasses.replace(m, parked=True, parked_reason=why)
            out.append(
                dataclasses.replace(
                    m,
                    wakes_at=self.delivery.wakes_at(m.membership_id),
                    not_connected_since=self.delivery.not_connected_for(
                        m.participant_id, m.status, m.heard_at
                    ),
                )
            )
        return out

    def member_row(self, room_id: int, name: str) -> Member | None:
        """One member of a room as ``member_rows`` gives it, with ``not_connected_since`` derived (the
        store's raw row never has it): the one place Remove asks whether a member is connected."""
        n = name.strip().lower().lstrip("@")
        return next((x for x in self.member_rows(room_id) if x.name.lower() == n), None)

    def member_detail(self, room_name: str, name: str) -> dict[str, Any]:
        """One member for the web UI's Inspector (DESIGN.md §29): its ``member_dict`` plus
        times, its session id (human-only), its queued message ids, its delivery counts and
        the last few delivery events. Read-only; nothing here is published or stored, and
        ``member_dict`` (the broadcast ``members`` frame) is unchanged."""
        room = self.room(room_name)
        n = name.strip().lower().lstrip("@")
        if not SCREEN_NAME_RE.fullmatch(n):
            raise ServiceError("bad_request", "not a valid screen name")
        m = next((x for x in self.member_rows(room.id) if x.name.lower() == n), None)
        if m is None:
            raise ServiceError("not_found", f"{n} is not in {room.name}")
        t = self.store.member_times(m.membership_id) or {}
        last_seen, what = _last_seen(t)
        sid, why = catchup.session_id(self.store.get_participant(m.participant_id), self.cfg)
        picture = parse_picture(m.look)
        own = (
            {
                # what the picture's dialog shows (§29.12), and the colour and letters under it
                "pictures": [agent_icons.picture_json(i) for i in self.store.agent_pictures(picture)],
                **({"own_look": o["look"]} if (o := look_field(m.own_look)) else {}),
            }
            if picture
            else {}
        )
        return {
            **own,
            "room": room.name,
            "member": {
                **member_dict(m),
                # scrubbed here too: the Inspector shows it in full, in a note box
                "parked_reason": _text(m.parked_reason, 200),
                "joined_at": m.joined_at,
                # what a cloud connection said its client is (a claim, #1083): the detail's only
                "client_name": m.client_name,
                "client_version": m.client_version,
                "held_at": t.get("held_at"),
                "status_at": t.get("status_at"),
                "status_src": _text(t.get("status_src"), 40),
                "last_seen": last_seen,
                "last_seen_what": what,
            },
            "session": {"id": sid, "why": why, "where": m.host or catchup.THIS_MACHINE},
            "queued": [
                {"id": mid, "prio": PRIO_LABEL.get(prio, "chatter")}
                for mid, prio in self.store.pending_deliveries(m.membership_id, QUEUED_LIMIT)
            ],
            "counts": self.store.membership_delivery_counts(m.membership_id),
            "timeline": [
                self._timeline_entry(m, e)
                for e in self.store.member_timeline(m.membership_id, since=m.joined_at, limit=TIMELINE_LIMIT)
            ],
        }

    def _timeline_entry(self, m: Member, e: dict[str, Any]) -> dict[str, Any]:
        """One Inspector timeline row, rebuilt field by field from a per-kind whitelist
        (DESIGN.md §29): the event's own ``data`` is never passed through."""
        kind, d = e["kind"], e["data"]
        out: dict[str, Any] = {"ts": e["ts"], "kind": kind}
        path = d.get("path")
        path = path if isinstance(path, str) and path in KNOWN_PATHS else "other"
        if kind == "offer":
            ids = [i for i in d.get("ids") or [] if isinstance(i, int) and not isinstance(i, bool)][:20]
            senders = self.store.offer_senders(m.membership_id, ids)
            labels: list[str] = []
            for _prio, sname, shost in senders:
                lab = _sender_label(sname, shost)
                if lab not in labels:
                    labels.append(lab)
            top = max((p for p, _n, _h in senders), default=None)
            out.update(
                path=path,
                n=_num(d.get("n")),
                counted=bool(d.get("counted")),
                prio=PRIO_LABEL.get(top, "chatter") if top is not None else None,
                **{"from": labels[:3]},
            )
        elif kind in ("expire", "cancel"):
            out.update(path=path, reason=_text(d.get("reason"), 200))
        elif kind == "parked":
            out.update(reason=_text(d.get("reason"), 200))
        elif kind == "unparked":
            out.update(seconds=_num(d.get("seconds")))
        elif kind == "rearm":
            out.update(n=_num(d.get("n")))
        elif kind == "requeue":
            reason = d.get("reason")
            out.update(
                reason="redeliver" if reason == "redeliver" else _text(reason, 200), n=_num(d.get("n"))
            )
        elif kind in ("watchdog_remind", "watchdog_escalate"):
            out.update(n=_num(d.get("n")), why=_text(d.get("why"), 40))
        elif kind == "said":
            out.update(id=e["id"])
        # "pass": the kind and the time say it all
        return out

    def _members_snapshot(self, room_name: str) -> list[dict[str, Any]] | None:
        # a timer's callback, not a task: one step of the store's cache of its own (#1029)
        with self.store.step():
            room = self.store.get_room(room_name)
            if room is None:
                return None
            return [member_dict(m) for m in self.member_rows(room.id)]

    def _settings_snapshot(self, room_name: str) -> dict[str, Any] | None:
        with self.store.step():
            room = self.store.get_room(room_name)
            return self.settings(room) if room is not None else None

    def wake_defaults(self, person_id: int | None) -> dict[str, dict[str, Any]]:
        """What a new room this person creates starts with, and where it comes from (#131):
        their own default from Settings if they set one, else ``[delivery]`` in config.toml,
        else the built-in default. Shown in Settings so it's clear what applies; reused by
        ``create_room`` so the precedence is computed in exactly one place."""
        prefs = self.store.preferences(person_id)
        out: dict[str, dict[str, Any]] = {}
        builtin = DeliveryCfg()
        for key in ("budget_per_hour", "hop_limit"):
            own = prefs[key]
            if own is not None:
                out[key] = {"value": own, "source": "your default"}
            else:
                val = getattr(self.cfg.delivery, key)
                source = "built-in default" if val == getattr(builtin, key) else "config.toml"
                out[key] = {"value": val, "source": source}
        return out

    # ---------------------------------------------------------------- writes
    def create_room(
        self, name: str, *, creator: str | None = None, person_id: int | None = None, private: bool = False
    ) -> Room:
        """``private`` (§44): seen only by its people, the creator first; it stays private."""
        try:
            n = normalize_room(name)
        except InvalidName as e:
            raise ServiceError("bad_request", str(e)) from None
        defaults = self.wake_defaults(person_id)
        try:
            room = self.store.create_room(
                n,
                creator or self.cfg.human_name,
                defaults["budget_per_hour"]["value"],
                defaults["hop_limit"]["value"],
                self.store.preferences(person_id)["room_rules"],
                private_for=self.person_key(person_id) if private else None,
                member=self.person_key(person_id),  # its creator is its first member (§63)
            )
        except Conflict:
            raise ServiceError("conflict", f"{n} already exists") from None
        self.store.add_event("room_create", room_id=room.id)
        self._post(
            room,
            sender_name="switchboard",
            sender_kind="system",
            via="system",
            kind="notice",
            text=f"{n} created by {creator or self.cfg.human_name}",
        )
        self.rooms_changed()
        return room

    def rename_room(self, room: Room, name: str, actor: str) -> Room:
        """Rename an open room, keeping its id, members, history, settings and review board."""
        try:
            new_name = normalize_room(name)
        except InvalidName as e:
            raise ServiceError("bad_request", str(e)) from None
        if new_name == room.name:
            raise ServiceError("conflict", f"{new_name} already exists")
        with self.store.tx():
            try:
                renamed = self.store.rename_open_room(room.id, new_name, expect=room.name)
            except Conflict:
                raise ServiceError("conflict", f"{new_name} already exists") from None
            msg = self.store.insert_message(
                room.id,
                sender_name="switchboard",
                sender_kind="system",
                via="system",
                kind="notice",
                text=f"{actor} renamed {room.name} to {new_name}",
                deliver_notice=True,
            )
            self.store.add_event(
                "room_rename",
                room_id=room.id,
                data={"from": room.name, "to": new_name, "by": actor},
            )
        # Subscribers follow the old name until the rooms frame tells pages to subscribe again.
        self.hub.message(room.name, message_dict(msg))
        self.hub.drop_room(room.name)
        self.rooms_changed()
        if self.delivery is not None:
            self.delivery.on_command(renamed, "rename", None)
        return renamed

    def set_room_rules(self, room_name: str, text: str, actor: str) -> Room:
        if not isinstance(text, str) or len(text) > 2000:
            raise ServiceError("bad_request", "room rules must be at most 2000 characters")
        room = self.room(room_name)
        room = self.store.set_room_rules(room.id, text)
        self.store.add_event("room_rules", room_id=room.id, data={"by": actor})
        self._post(
            room,
            sender_name="switchboard",
            sender_kind="system",
            via="system",
            kind="notice",
            text=f"{actor} updated the room rules",
        )
        self.rooms_changed()
        return room

    def set_room_wake(self, room_name: str, *, budget_per_hour: int, hop_limit: int, actor: str) -> Room:
        """Budget per hour and hop limit from the room's own settings dialog (#131), live and
        without a restart: the rate (``/budget <n>`` sets it too, #965) and the hop limit
        (``/hops <n>``), saved together in one dialog. Bounds
        and unknown fields are checked by the caller (the web route). Only a signed-in web
        session reaches this route, the same role ``/budget`` and ``/hops`` need to raise
        activity (``commands.required_role``), so no further role check runs here; lowering
        needs nothing more there either."""
        room = self.room(room_name)
        room = self.store.refill_budget(room.id)  # judge "was" against what's really left now
        old_rate, old_hops = room.budget_per_hour, room.hop_limit
        changed = False
        if budget_per_hour != old_rate:
            room = self.store.set_budget_rate(room.id, budget_per_hour)
            self.store.add_event(
                "budget_set",
                room_id=room.id,
                data={"old": old_rate, "new": budget_per_hour, "per_hour": True},
            )
            self.post_notice(
                room,
                f"{actor} set the wake budget to {cmds.budget_phrase(budget_per_hour)}"
                f" (was {cmds.budget_phrase(old_rate)})",
            )
            changed = True
        if hop_limit != old_hops:
            room = self.store.set_hop_limit(room.id, hop_limit)
            self.store.add_event("hop_limit_set", room_id=room.id, data={"old": old_hops, "new": hop_limit})
            self.post_notice(room, f"{actor} {cmds.hop_limit_notice(old_hops, hop_limit)}")
            changed = True
        if changed:
            self.hub.room_settings(room.name, self.settings(room))
            self.hub.members_changed(room.name)
            if self.delivery is not None:
                # "budget" re-evaluates at once (more may now be deliverable); a hop limit
                # change never un-pauses on its own (cmds._hops_set), so "hops" only needs the
                # snapshot ``on_command``'s default branch already gives it.
                if budget_per_hour != old_rate:
                    self.delivery.on_command(room, "budget", None)
                if hop_limit != old_hops:
                    self.delivery.on_command(room, "hops", None)
        return room

    def notice_everywhere(self, text: str) -> None:
        """A stored notice in every open room (a person renamed, #114): history keeps it, and
        anyone reading a room later sees why the names change."""
        for room in self.store.list_rooms():
            self._post(
                room, sender_name="switchboard", sender_kind="system", via="system", kind="notice", text=text
            )

    def members_changed_everywhere(self) -> None:
        """Publish every open room's members again (a person renamed, #496): their name is the owner
        shown on each of their agents' rows, which nothing else would refresh on an open page."""
        for room in self.store.list_rooms():
            self.hub.members_changed(room.name)

    def rooms_changed(self) -> None:
        """Tell web clients the open rooms changed (create, close, reopen, delete). A private
        room's name isn't in the frame, which goes to every page (§44): each page reads its own
        list back from GET /api/rooms."""
        self.hub.rooms_changed([r.name for r in self.store.list_rooms() if not r.private])

    def close_room(self, room: Room, actor: Actor) -> str:
        """``/close`` (DESIGN.md §28.3): every member leaves (reason ``closed``, the
        credential kept only to name the room in its error), the leave lines and a notice are
        stored, and the room is renamed ``#name~closed-<id>``, all in one transaction. The
        lines are published after COMMIT under the old name, which subscribers follow;
        then nobody follows it any more. Synchronous: nothing else runs in between."""
        if room.closed:  # defensive: room() never returns a closed room
            raise ServiceError("conflict", f"{room.display_name} is already closed")
        members = self.store.members(room.id)
        new = closed_room_name(room.name, room.id)
        human = self.cfg.human_name
        audit = self._audit_suffix(actor)
        posted: list[Message] = []
        with self.store.tx():
            for m in members:
                self.store.end_membership(m.membership_id, "closed")
                posted.append(
                    self.store.insert_message(
                        room.id,
                        sender_name=m.name,
                        sender_kind="agent",
                        sender_harness=m.harness,
                        sender_membership_id=m.membership_id,
                        via="system",
                        kind="leave",
                        text=f"left ({room.name} closed)",
                        sender_host=m.host or None,
                    )
                )
            posted.append(
                self.store.insert_message(
                    room.id,
                    sender_name="switchboard",
                    sender_kind="system",
                    via="system",
                    kind="notice",
                    text=f"{room.name} closed by {human}{audit}: {len(members)} agent(s) removed;"
                    " the history is kept",
                )
            )
            self.store.add_event(
                "room_close",
                room_id=room.id,
                data={
                    "name": room.name,
                    "closed_name": new,
                    "by": human,
                    "via": actor.via,
                    "chain": actor.chain,
                    "members": [m.membership_id for m in members],
                },
            )
            self.store.rename_room(room.id, new, expect=room.name)
        # a call hosted on a person's machine is ended here (its key refused from then on, and the room told);
        # when there is none, the broker's own bot is asked, as before
        ended_hosted = self.hosted_calls is not None and self.hosted_calls.stop(room.id, "the room closed")
        if not ended_hosted and self.meetings is not None:
            self.meetings.stop(room.id, "the room closed")
        for msg in posted:
            self.hub.message(room.name, message_dict(msg))
        self.hub.drop_room(room.name)
        if self.delivery is not None:
            self.delivery.on_memberships_ended([m.membership_id for m in members], "closed")
        self.rooms_changed()
        hosts: dict[str, int] = {}
        for m in members:
            if m.host:
                hosts[m.host] = hosts.get(m.host, 0) + 1
        extra = " (" + ", ".join(f"{n} on {h}" for h, n in sorted(hosts.items())) + ")" if hosts else ""
        log.info("%s closed via %s: %d member(s) ended", room.name, actor.via, len(members))
        return (
            f"closed {room.name}: {len(members)} agent(s) removed{extra}; history kept."
            " The name is free again; reopen this room from Closed rooms in the web UI"
        )

    def reopen_room(self, room_id: int, via: str = "web") -> Room:
        """A closed room gets its name back (DESIGN.md §28.4). Nobody is re-added: former
        members join() again."""
        human = self.cfg.human_name
        with self.store.tx():
            before = self.store.room_by_id(room_id)
            try:
                room = self.store.reopen_room(room_id)
            except NotFound:
                raise ServiceError("not_found", f"no closed room with id {room_id}") from None
            except Conflict:
                assert before is not None  # reopen_room raised NotFound for a missing room
                raise ServiceError(
                    "conflict",
                    f"{before.display_name} is taken by an open room: close or delete that room first,"
                    " then reopen this one",
                ) from None
            msg = self.store.insert_message(
                room.id,
                sender_name="switchboard",
                sender_kind="system",
                via="system",
                kind="notice",
                text=f"{room.name} reopened by {human} (via {via}); agents join() it again",
            )
            assert before is not None
            self.store.add_event(
                "room_reopen",
                room_id=room.id,
                data={
                    "name": room.name,
                    "from": before.name,
                    "by": human,
                    "via": via,
                },
            )
        self.hub.message(room.name, message_dict(msg))
        self.rooms_changed()
        return room

    def delete_room(
        self,
        ref: str,
        *,
        dry_run: bool,
        room_id: int | None,
        db_path: Any,
        chain: str | None,
        name: str | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        """``switchboard rooms delete`` (DESIGN.md §28.6): the plan (``dry_run``), or, pinned by
        the plan's ``room_id``, ``name`` and ``created_at``, a checked backup of the whole
        database and then the delete in one transaction. The id alone is not enough: a
        reopen keeps it (only the name changes), and a room re-created after a delete can
        reuse it (only ``created_at`` differs). Refused while the room has members.
        Synchronous: nothing runs between the backup and the delete. Refused on a Postgres store, which
        switchboard can't back up yet (§4.4, #1030), before anything is read or written."""
        if self.store.backend != store_engine.SQLITE:
            raise ServiceError("conflict", NO_ROOM_DELETE_ON_POSTGRES)
        try:
            room = self.store.resolve_room(ref)
        except InvalidName as e:
            raise ServiceError(
                "bad_request", f"{e} (or a closed room's full name, e.g. #build~closed-7)"
            ) from None
        except Ambiguous as e:
            n = display_room(e.names[0])
            raise ServiceError(
                "bad_request",
                f"{n} names {len(e.names)} closed rooms: {', '.join(e.names)};"
                " give the full name of the one to delete",
            ) from None
        except NotFound as e:
            raise ServiceError("not_found", str(e)) from None
        if room_id is not None and (
            room.id != room_id
            or (name is not None and room.name != name)
            or (created_at is not None and room.created_at != created_at)
        ):
            raise ServiceError(
                "conflict",
                f"{name or room.name} changed since the plan (reopened, deleted or re-created);"
                " run the command again",
            )
        members = self.store.members(room.id)
        if members:
            labels = ", ".join(member_label(m) for m in members)
            raise ServiceError(
                "conflict",
                f"{room.display_name} has {len(members)} agent(s) ({labels}): close it first"
                f" (/close in the web UI, or switchboard cmd '{room.display_name}' /close)",
            )
        ev = self.store.latest_close_event(room.id) if room.closed else None
        backup = db.delete_backup_path(db_path, room)
        plan = {
            "room_id": room.id,
            "name": room.name,
            "display": room.display_name,
            "state": "closed" if room.closed else "open",
            "created_at": room.created_at,
            "closed_at": ev.ts if ev is not None else None,
            "closed_by": ev.data.get("by") if ev is not None else None,
            "counts": self.store.room_delete_counts(room.id),
            "backup": str(backup),
        }
        if dry_run:
            return plan
        try:
            dest, counts = db.backup_verified(
                self.store.con, backup, tables=db.HEAD_TABLES, what="pre-delete backup"
            )
        except (db.SchemaError, OSError, sqlite3.Error) as e:
            raise ServiceError("internal", f"the backup failed ({e}); nothing was deleted") from None
        file_ids = self.store.file_ids_of_room(room.id)
        try:
            removed = self.store.delete_room(
                room.id,
                name=room.name,
                created_at=room.created_at,
                expect_counts=counts,
                event={
                    "room_id": room.id,
                    "name": room.name,
                    "display": room.display_name,
                    "backup": dest.name,
                    "chain": chain,
                },
            )
        except Conflict as e:
            raise ServiceError("conflict", f"{e}; nothing was deleted (backup: {dest.name})") from None
        except StoreError as e:
            raise ServiceError("internal", f"{e}; nothing was deleted (backup: {dest.name})") from None
        except store_engine.DB_ERRORS as e:
            raise ServiceError("internal", f"{e}; nothing was deleted (backup: {dest.name})") from None
        if self.attachments is not None:
            self.attachments.delete_bytes(file_ids)
        if not room.closed:
            self.hub.drop_room(room.name)
        self.rooms_changed()
        self.hub.notice(None, "warn", f"{room.name} deleted via cli ({chain}); backup {dest.name}")
        log.warning(
            "%s (room %d) deleted via cli (%s): %s; backup %s", room.name, room.id, chain, removed, dest
        )
        return {
            "room_id": room.id,
            "name": room.name,
            "display": room.display_name,
            "removed": removed,
            "backup": str(dest),
        }

    def _post(
        self,
        room: Room,
        *,
        level: str | None = None,
        file_ids: tuple[str, ...] | list[str] = (),
        quiet_member: int | None = None,
        **kw: Any,
    ) -> Message:
        """Persist, then publish. Every broker-side message goes through here.

        ``level`` (a notice's 'info'/'warn') rides on the published frame only; it
        isn't stored (history re-derives 'warn' for the engine's fixed-phrase warnings,
        ``WARN_NOTICE_PREFIXES``). ``file_ids`` are pending uploads this text named; a
        ``switchboard:file/<id>`` in the text is bound the same way (§53). ``quiet_member``: the
        broker's one person posted, and the room is recorded as theirs (``Store.room_person_used``,
        §63). What is stored is one transaction, and the frame goes out after it commits."""
        with self.store.tx():
            msg = self.store.insert_message(room.id, **kw)
            if file_ids:
                self.store.bind_files(room.id, msg.id, file_ids)
            else:
                self.store.bind_file_refs(room.id, msg.id, msg.text)
            if msg.kind == "chat":
                self.store.add_event("msg", room_id=room.id, data={"id": msg.id, "via": msg.via})
            if quiet_member is not None:
                self.store.room_person_used(room.id, quiet_member)
        frame = self.message_frame(msg)
        if level is not None and msg.kind == "notice":
            frame["level"] = level
        self.hub.message(room.name, frame)
        if msg.kind == "chat" and self.delivery is not None:
            self.delivery.on_message(msg)
        if msg.kind == "chat" and self.talker is not None:
            self.talker.on_message(room, msg)  # a call's talker hears the room (§52.11)
        return msg

    def _uploads(self, room: Room, ids: Any, who: str) -> list[StoredFile]:
        """The uploads a message from ``who`` is to carry: each their own, stored in this room and in no
        message yet. One answer for every file that isn't, so an id says nothing about somebody else's. A
        file of their own that was sent is named with its message: that send's reply may have been lost."""
        if ids is None:
            return []
        if not isinstance(ids, list) or len(ids) > MESSAGE_FILES_MAX or len(set(map(str, ids))) != len(ids):
            raise ServiceError("bad_request", f"files must be a list of at most {MESSAGE_FILES_MAX} uploads")
        out = []
        for file_id in ids:
            known = isinstance(file_id, str) and FILE_ID_RE.fullmatch(file_id)
            row = self.store.file_get(file_id) if known else None
            if (
                row is None
                or row.room_id != room.id
                or row.uploader_kind != "human"
                or row.uploader_name != who[:100]
                or row.state != "stored"
            ):
                raise ServiceError("conflict", "a file is not on this switchboard any more: send it again")
            if row.message_id is not None:
                sent = f"already sent, as message #{row.message_id}"
                raise ServiceError("conflict", f"{sent}: Send again only to post it twice")
            out.append(row)
        return out

    def reply_target(self, room: Room, reply_to: Any) -> Message | None:
        """Validate a reply id for both human and agent says before querying SQLite."""
        if reply_to is None:
            return None
        if type(reply_to) is not int or not 0 < reply_to <= MAX_MESSAGE_ID:
            raise ServiceError("bad_request", "reply_to must be a message id")
        target = self.store.get_message(reply_to)
        if target is None or target.room_id != room.id or target.kind != "chat":
            raise ServiceError("bad_request", f"reply_to {reply_to} is not a message in {room.name}")
        return target

    def human_say(
        self,
        name: str,
        text: str,
        via: str,
        *,
        skip: tuple[int, ...] = (),
        person: tuple[str, int | None] | None = None,
        reply_to: int | None = None,
        redacted: list[str] | None = None,
        files: Any = None,
    ) -> Message:
        """A message from a human. Posted literally, never parsed as a command. Obvious secrets in it are cut
        out first (``redact``, #819); ``redacted``, when given, is filled with the kinds removed so the caller
        can tell the sender. ``files``: the ids of the uploads that go with it, whose cards are written under
        the words (§53, #1266); with one, there may be no words.
        ``skip``: memberships that get no delivery of it (only ``/catchup`` passes any: its
        subjects, §26). ``person``: who, on a hosted broker with people (§32): their name
        and id (None: the owner); by default the owner, ``human_name``. An ``@here``/
        ``@everyone`` broadcast (issue #111) is expanded here, since every caller is a
        person's message (a /catchup post, a review board handoff, or the web/CLI say).
        ``@humans`` (issue #138) is expanded here too, though it works the same from an
        agent's own ``say()`` (``broker/agents.py``), which expands it independently."""
        room = self.room(name)
        if not isinstance(text, str):
            raise ServiceError("bad_request", "text must be a string")
        text = text.rstrip()
        uploads = self._uploads(room, files, person[0] if person is not None else self.cfg.human_name)
        if not clean(text).strip():
            # e.g. only control or zero-width characters: it would show as an empty line
            if not uploads:
                raise ServiceError("bad_request", "empty message")
            text = ""
        if len(text) > self.cfg.delivery.max_msg_chars:
            raise ServiceError(
                "bad_request",
                f"message too long ({len(text)} > {self.cfg.delivery.max_msg_chars} characters)",
            )
        # after the length check, so no text over the limit is searched; a marker can make the text a little
        # longer than what it replaced, and that is not a reason to refuse it (#819)
        text, kinds = redact(text)
        words = text  # what may address someone: a file called @claude-1.png wakes nobody
        for row in uploads:
            name, more = redact(row.name)
            kinds += [k for k in more if k not in kinds]
            if more:  # the row too: its name goes out with the message, and names the download
                row = dataclasses.replace(row, name=clean_name(name))
                self.store.file_rename(row.id, row.name)
            text = with_card(text, row)
        if kinds:
            log.info("redacted %s from a message in %s", ", ".join(kinds), room.name)
            if redacted is not None:
                redacted.extend(kinds)
        self.reply_target(room, reply_to)
        mentions = parse_mentions(words, self.mention_names(room))
        broadcast = parse_broadcast(words)
        if broadcast:
            # A safe start (issue #111): only a person's @here/@everyone reaches every agent;
            # from an agent it's plain text (human_say is never called for an agent's say()).
            # Expanding mentions with the targets' own names is the whole mechanism -- see
            # rules.broadcast_targets for why no other delivery rule needs to change.
            members = [(m.name, m.status) for m in self.store.members(room.id)]
            gone = self.not_connected_members(room)
            mentions = sorted(set(mentions) | set(broadcast_targets(broadcast, members, gone)) | {broadcast})
        if mentions_humans(words):
            # Addresses every person in the room, never an agent (issue #138): the literal
            # word is the whole mechanism -- it can never match a real agent's screen name
            # ("humans" is reserved), so it changes no delivery. app.js's addressesHumans is
            # the only thing that reads it back off the message's own mentions.
            mentions = sorted(set(mentions) | {HUMANS_MENTION})
        msg = self._post(
            room,
            sender_name=person[0] if person is not None else self.cfg.human_name,
            sender_kind="human",
            via=via,
            text=text,
            reply_to=reply_to,
            mentions=mentions,
            skip_memberships=skip,
            sender_person_id=person[1] if person is not None else None,
            # the broker's one person posted here: a room they used, in the message's transaction (§63)
            quiet_member=self.person_key(person[1] if person is not None else None)
            if self.solo_room(room)
            else None,
        )
        for note in self.not_connected_notes(room, mentions):
            self.post_notice(room, note, level="warn")
        before = room.hop_count
        if before:
            self.hub.room_settings(room.name, self.settings(room))
        self.hub.members_changed(room.name)
        for calls in (self.meetings, self.hosted_calls):
            if calls is not None:
                calls.person_posted(room.id)  # a person wrote: the run of agent lines on a call ends (§52.2)
        return msg

    def not_connected_members(self, room: Room) -> dict[str, float]:
        """Lower-cased screen name -> when it was last heard from, for the room's members that are not
        connected now (#814, §49.14). Empty before the engine exists."""
        return {
            m.name.lower(): m.not_connected_since for m in self.member_rows(room.id) if m.not_connected_since
        }

    def not_connected_notes(self, room: Room, mentions: Iterable[str]) -> list[str]:
        """One sentence for each @mentioned member that is not connected: the message is kept and reaches it
        if it comes back, but nobody should wait on it silently (#814). For the sender, a person or agent."""
        gone = self.not_connected_members(room)
        notes: list[str] = []
        for name in dict.fromkeys(n.lower() for n in mentions):
            since = gone.get(name)
            if since is not None:
                shown = next((m.name for m in self.store.members(room.id) if m.name.lower() == name), name)
                notes.append(
                    f"{shown} hasn't been connected since {when_text(since)}. Your message is kept, and it"
                    " gets it if it comes back; don't wait on it."
                )
        return notes

    def mention_names(self, room: Room) -> list[str]:
        """Names an @mention can address: active members, plus the human (for UI highlighting;
        the human has no delivery rows)."""
        return self.store.active_names(room.id) + self.room_humans(room)

    def people_names(self) -> list[str]:
        """The humans (§32): the owner, then everyone the owner added on a hosted broker."""
        return [self.cfg.human_name] + [p.name for p in self.store.people()]

    def open_call(self, room: Room) -> Meeting | None:
        """The room's call as the page may show it: joining or live, on a platform its source can be on, and
        for a hosted call one that says whose machine it is and has a key. Anything else is None."""
        row = self.store.open_meeting(room.id)
        if row is None or row.state not in ("joining", "live"):
            return None
        if row.hosted:
            if row.platform not in PLATFORMS or not row.host or not row.key_hash:
                return None  # a hosted call that does not say whose it is has nothing to show
        elif row.platform not in ("zoom", "meet", "teams"):
            return None  # the broker's own bot never joins an unknown platform
        return row

    def meeting_state(self, room: Room) -> dict[str, str | bool] | None:
        """What the page shows while a call is open: ``joining`` or ``live``, the platform, and
        whether agents' ``@call`` lines are spoken, whether a picture is shared, and which agent's line is
        being spoken now (§52, §52.13). None when no call. Never a link.
        A call hosted on a person's machine (§54) also says so, whose machine it is on and the
        short fingerprint of its key, never the key or its hash. This goes to everyone in the room
        (the settings frame), so nothing in it depends on who is looking: that is ``call_detail``."""
        row = self.open_call(room)
        if row is None:
            return None
        if row.hosted:
            assert row.host is not None and row.key_hash is not None  # open_call checked
            voice = self.hosted_calls is not None and self.hosted_calls.voice(room.id)
            return {
                "state": row.state,
                "platform": row.platform,
                "voice": voice,
                "source": "hosted",
                "host": row.host,
                "fingerprint": fingerprint(row.key_hash),
            }
        voice = self.meetings is not None and self.meetings.voice(room.id)
        state: dict[str, str | bool] = {"state": row.state, "platform": row.platform, "voice": voice}
        if self.meetings is not None and self.meetings.sharing(room.id):
            state["sharing"] = True  # only while a picture is shared: a frame without it says no
        speaking = self.meetings.speaking(room.id) if self.meetings is not None else None
        if speaking:
            state["speaking"] = speaking  # only while a line is said (§52.13): a frame without it says no one
        return state

    # ------------------------------------------------------ hands-free calls (§52.3)
    HANDS_FREE_VOICE_NOTE = "Voice is on: this room's setting."
    HANDS_FREE_LISTEN_NOTE = "Agents listen: this room's setting."

    def hands_free_note(self, room: Room) -> str:
        """The sentence a call's first notice adds when this room's settings start it hands-free."""
        parts = []
        if room.call_voice:
            parts.append(self.HANDS_FREE_VOICE_NOTE)
        if room.call_listen:
            parts.append(self.HANDS_FREE_LISTEN_NOTE)
        return " ".join(parts)

    def start_hands_free(self, room_id: int, call_id: int, voices: Any) -> None:
        """A call has just started in this room: carry out its settings. ``voices`` is whoever holds the
        call's voice (the bridge, or the hosted calls). Only the settings a person made turn anything on;
        an agent's text never reaches here (§52.3)."""
        room = self.store.room_by_id(room_id)
        if room is None:
            return
        if room.call_voice and voices is not None:
            voices.set_voice(room.id, True)
        if room.call_listen:
            self.listen_everyone(room.id, call_id)

    def listen_everyone(self, room_id: int, call_id: int) -> None:
        """Every agent in the room listens to this call, up to the per-call cap (§52.1). One that a
        person turned off keeps that until the setting is turned on again."""
        cap = self.cfg.delivery.listen_max_wakes
        for m in self.store.room_memberships(room_id):
            if not m.listen:
                self.store.set_listen(m.id, True, call_id, cap)

    def join_hands_free(self, room: Room, membership_id: int) -> None:
        """An agent has joined: when the room's setting is on and a call is open, it listens too."""
        if not room.call_listen:
            return
        row = self.store.open_meeting(room.id)
        if row is not None:
            self.store.set_listen(membership_id, True, row.id, self.cfg.delivery.listen_max_wakes)

    def call_detail(self, room: Room, person_id: int | None, admin: bool) -> dict[str, Any] | None:
        """The room's open call, for the one person looking (§54, the call's details in the page): what
        ``meeting_state`` says to everyone, plus who started it, since when, the model, the lines it has
        sent and ``can_end``, whether *this* viewer may end it. That last is why this is a GET and not a
        frame: the settings frame goes to everyone in the room, and a per-viewer answer can't ride in it.
        ``can_end`` is the rule ``/meeting leave`` holds, so the page only hides what would be refused: for a
        hosted call the person whose it is or an admin (``HostedCalls.may_end``), for the broker's own bot
        whoever may use Leave call, which is anyone who can run a command in the room. ``person_id`` is
        the viewer's, and nothing of it, or of the call owner's id, is in the answer. The owner's name is
        (it is in the room's own notice, "alice is hosting a Zoom call"), but in a private room only if
        they are one of the room's people, so no name is carried into a room it is not in (as §29.10 does
        for an agent's owner). Never a meeting link, a key or its hash: only the key's fingerprint."""
        row = self.open_call(room)
        state = self.meeting_state(room)
        if row is None or state is None:
            return None
        started_by: str | None = row.started_by
        if room.private and row.started_by not in self.room_people_names(room):
            started_by = None
        out: dict[str, Any] = dict(state)
        out["source"] = "hosted" if row.hosted else "server"
        out["started_by"] = started_by
        out["started_at"] = row.started_at
        out["live_at"] = row.live_at if row.state == "live" else None
        if row.hosted:
            out["model"] = row.model or None
            out["lines"] = row.lines_pushed
            out["can_end"] = self.hosted_calls is not None and self.hosted_calls.may_end(
                row, person_id, admin
            )
        else:
            out["can_end"] = True  # /meeting leave has no owner check for the broker's own bot (§52)
        return out

    def publish_settings(self, room_id: int) -> None:
        room = self.store.room_by_id(room_id)
        if room is not None:
            self.hub.room_settings(room.name, self.settings(room))

    def notice_in(self, room_id: int, text: str) -> None:
        room = self.store.room_by_id(room_id)
        if room is not None:
            self.post_notice(room, text)

    def call_voice_notice(self, room_id: int, text: str, membership_id: int | None = None) -> None:
        """A fixed speech refusal/expiry, also queued for the member who tried to speak (§52.2).

        Only server-owned sentences enter here, never the line that was refused. A notice is
        not a person's message, does not move the quiet clock, and is ordinary priority 0.
        """
        room = self.store.room_by_id(room_id)
        if room is None:
            return
        member = self.store.get_membership(membership_id) if membership_id is not None else None
        if member is None or member.room_id != room_id:
            self.post_notice(room, text)
            return
        self._post(
            room,
            sender_name="switchboard",
            sender_kind="system",
            via="system",
            kind="notice",
            text=f"{member.screen_name}: {text}",
            deliver_notice=True,
            skip_memberships=[m.id for m in self.store.room_memberships(room_id) if m.id != member.id],
        )

    def post_meeting_line(
        self,
        room_id: int,
        *,
        sender_name: str,
        text: str,
        mentions: list[str],
        meeting_id: int | None = None,
        sender_host: str | None = None,
    ) -> Message | None:
        """One finished transcript line. Cleaned and cut like any text from outside.
        ``mentions`` is the one member the line addressed, or none. A line a hosted call pushed
        (§54) is stored with that call and the host that heard it."""
        room = self.store.room_by_id(room_id)
        if room is None:
            return None
        body = clean(text).strip()[:1000]
        if not body:
            return None
        who = clean(sender_name).strip()[:40] or "call"
        return self._post(
            room,
            sender_name=who,
            sender_kind="meeting",
            via="meeting",
            text=body,
            mentions=mentions,
            meeting_id=meeting_id,
            sender_host=sender_host,
        )

    def post_notice(self, room: Room, text: str, level: str | None = None) -> Message:
        return self._post(
            room,
            sender_name="switchboard",
            sender_kind="system",
            via="system",
            kind="notice",
            text=text,
            level=level,
        )

    def remove(self, room: Room, member: Member, by: str) -> None:
        """Remove a connected member from this room (``/remove``, DESIGN.md §28, §49.14): it leaves with
        reason ``removed``, its deliveries are revoked, its open wait ends and its claims go, and a line
        says who did it. Nothing bars it: the same session may join again."""
        self.store.end_membership(member.membership_id, "removed")
        if self.delivery is not None:
            self.delivery.on_membership_ended(member.membership_id, "removed")
        self._post(
            room,
            sender_name=member.name,
            sender_kind="agent",
            sender_harness=member.harness,
            sender_membership_id=member.membership_id,
            via="system",
            kind="leave",
            text=f"was removed by {by}",
            sender_host=member.host or None,
        )

    def end_cloud(self, room_id: int | None, reason: str) -> int:
        """End the cloud agents' memberships (§49.16) of one room, or of every room for None: a switch said
        no. Each leaves with a line in its room, as a removal does, and may join again once both are on.
        How many ended."""
        rooms = [r for r in self.store.list_rooms() if room_id is None or r.id == room_id]
        n = 0
        for room in rooms:
            for member in self.store.members(room.id):
                if member.harness != "cloud":
                    continue
                self.store.end_membership(member.membership_id, reason)
                if self.delivery is not None:
                    self.delivery.on_membership_ended(member.membership_id, reason)
                self._post(
                    room,
                    sender_name=member.name,
                    sender_kind="agent",
                    sender_harness=member.harness,
                    sender_membership_id=member.membership_id,
                    via="system",
                    kind="leave",
                    text="left (cloud agents were turned off)",
                    sender_host=member.host or None,
                )
                self.hub.members_changed(room.name)
                n += 1
        return n

    def remove_not_connected(
        self, room: Room, name: str, person_id: int | None, is_admin: bool, by: str
    ) -> str:
        """Remove a member that is not connected (#814, §49.14): its session leaves every room it is in and
        its claims are released, as a removal does. A person may on their own agents, an admin on anyone's;
        a member that is connected is refused (use /remove, which takes it out of this room only). Returns
        its screen name."""
        n = name.strip().lower().lstrip("@")
        m = self.member_row(room.id, n)
        if m is None:
            raise ServiceError("not_found", f"{n} is not in {room.name}")
        if m.not_connected_since is None:
            raise ServiceError("conflict", f"{m.name} is connected: use /remove")
        if not is_admin and self.host_person(m.host) != self.person_key(person_id):
            raise ServiceError(
                "forbidden", f"{m.name} is not your agent: only its person or an admin removes it"
            )
        ended = self.store.end_participant(m.participant_id, "removed_not_connected")
        for em in ended:
            if self.delivery is not None:
                self.delivery.on_membership_ended(em.id, "removed_not_connected")
            er = self.store.room_by_id(em.room_id)
            if er is not None:
                self.post_notice(
                    er,
                    f"{em.screen_name} was removed by {by}:"
                    f" not connected since {when_text(m.not_connected_since)}.",
                )
                self.hub.members_changed(er.name)
        return m.name

    # ------------------------------------------------------------ the coordinator (§50.2, #976)
    def coordinator_for_boards(self, room: Room, name: str) -> Coordinator | None:
        """The room's coordinator when it is ``name`` and a person ticked ``boards`` for it, else None."""
        co = self.store.coordinator(room.id)
        if co is not None and co.name == name and "boards" in co.actions:
            return co
        return None

    def coordinator_take(self, co: Coordinator, what: str) -> float | None:
        """Count one use of the coordinator's role against its hourly limit (``cmds.COORDINATOR_LIMIT``): None
        and an event written when it may go ahead, else the seconds until it may try again, with nothing
        written. The event holds the kind of action only: never a command's text, which may carry a link."""
        now = self.clock.now()
        uses = self.store.coordinator_uses(co.membership_id, now - cmds.COORDINATOR_WINDOW_S)
        if len(uses) >= cmds.COORDINATOR_LIMIT:
            return max(1.0, uses[len(uses) - cmds.COORDINATOR_LIMIT] + cmds.COORDINATOR_WINDOW_S - now)
        self.store.add_event(
            "coordinator_command",
            room_id=co.room_id,
            membership_id=co.membership_id,
            data={"what": what, "for": co.named_by},
        )
        return None

    @staticmethod
    def coordinator_limit_text(wait: float) -> str:
        return (
            f"a coordinator may run {cmds.COORDINATOR_LIMIT} commands an hour, and that many have run:"
            f" try again in about {max(1, round(wait / 60))} min, or ask your person"
        )

    def coordinator_command(self, room_name: str, membership_id: int, text: str) -> dict[str, Any]:
        """``command(room, text)`` from an agent (§50.2): runs one room command for the person who named the
        room's coordinator, if this member is that coordinator and a ticked action allows it, through
        ``command`` as an actor that is that person (never an admin) with the coordinator's name beside it.
        Refused, saying what is allowed and never repeating the text: not the coordinator (of this room), an
        action not ticked, any command outside the table, a ``/coordinator``, or past the hourly limit."""
        room = self.room(room_name)
        co = self.store.coordinator(room.id)
        if co is None or co.membership_id != membership_id:
            raise ServiceError(
                "forbidden",
                f"you are not the coordinator of {room.name}: only the agent a person named in this room"
                " may use command",
            )
        try:
            cmd = cmds.parse_command(text if isinstance(text, str) else "")
        except CommandError as e:
            raise ServiceError(e.code, e.message) from None
        actor = Actor(
            role="human",
            via="coordinator",
            name=co.named_by,
            person_id=co.named_by_person,
            coordinator=co.name,
            allowed=co.actions,
        )
        why = cmds.coordinator_refusal(cmd, actor)
        if why is not None:
            raise ServiceError("forbidden", why)
        if cmd.name == "remove":  # before the count: a refused removal is not a use (#1192)
            why = cmds.coordinator_remove_refusal(cmd, room, actor, self)
            if why is not None:
                raise ServiceError("forbidden", why)
        wait = self.coordinator_take(co, cmd.name)
        if wait is not None:
            raise ServiceError("rate_limited", self.coordinator_limit_text(wait))
        return self.command(room.name, text, actor)

    def command(self, name: str, text: str, actor: Actor) -> dict[str, Any]:
        room = self.room(name)
        try:
            cmd = cmds.parse_command(text)
            result = cmds.apply(cmd, room, actor, self)
        except CommandError as e:
            raise ServiceError(e.code, e.message) from None
        if result.done:
            # /close published everything itself; the steps below would publish under the
            # room's new name (§28.3)
            return {"ok": result.ok, "text": result.text}
        posted: Message | None = None
        if result.post is not None:
            # /catchup: one ordinary human chat message (every delivery rule applies); a refusal
            # here (too long, empty) leaves nothing posted or recorded
            posted = self.human_say(
                room.name,
                result.post,
                via=actor.via,
                skip=result.post_skip,
                person=(actor.who(self.cfg.human_name), actor.person_id),
            )
        room = self.store.room_by_id(room.id) or room
        audit = self._audit_suffix(actor)
        if result.event:
            data = {"via": actor.via, **result.event_data}
            if posted is not None:
                data["message_id"] = posted.id
            self.store.add_event(result.event, room_id=room.id, data=data)
        if result.notice:
            self.post_notice(room, f"{self._acting(actor)} {result.notice}{audit}")
        elif actor.via == "cli":
            # Every command issued over the CLI leaves an audit line (§10).
            self.post_notice(room, f"/{cmd.name} by {self.cfg.human_name}{audit}")
        for w in result.warnings:
            self.post_notice(room, w, level="warn")
        if result.room_changed:
            self.hub.room_settings(room.name, self.settings(room))
        if result.pins_changed:
            self.hub.pins(room.name, self.pins_payload(room))
        if result.members_changed or result.room_changed:
            self.hub.members_changed(room.name)
        if self.delivery is not None and result.event:
            self.delivery.on_command(room, cmd.name, result.event_data.get("membership_id"))
        for fn in self.on_room_changed:
            fn(room, cmd.name)
        return {"ok": result.ok, "text": result.text}

    def _acting(self, actor: Actor) -> str:
        """Who a notice names: the person, or "<coordinator> for <person>" (§50.2)."""
        who = actor.who(self.cfg.human_name)
        return f"{actor.coordinator} for {who}" if actor.coordinator else who

    @staticmethod
    def _audit_suffix(actor: Actor) -> str:
        if actor.via == "cli":
            return f" (via cli: {actor.chain or 'unknown'})"
        if actor.coordinator:  # the notice already says who ran it
            return ""
        return f" (via {actor.via})"

    # ------------------------------------------------------------- reporting
    def session_handles(self, room: Room) -> dict[str, str]:
        """Member name -> ``<session id> @ <host>`` (``<id> @ this machine``), for members
        whose session id /catchup would pass on (§26). Shown to the human only (/who,
        `switchboard who`)."""
        out = {}
        for m in self.store.members(room.id):
            sid, _why = catchup.session_id(self.store.get_participant(m.participant_id), self.cfg)
            if sid:
                out[m.name] = f"{sid} @ {m.host or catchup.THIS_MACHINE}"
        return out

    def who_text(self, room: Room) -> str:
        members = self.member_rows(room.id)
        sessions = self.session_handles(room)
        lines = [f"{room.name}: {self.cfg.human_name} (you, human) + {len(members)} agent(s)"]
        if not members:
            lines.append("  no agents have joined yet")
        for m in members:
            flags = []
            if m.approval_mode == "bypass":
                flags.append("⚠ approvals off")
            elif m.approval_mode == "unknown":
                flags.append("? approval mode unknown (treat like ⚠)")
            if m.held:
                flags.append("⏸ held")
            if m.quiet:
                flags.append("quiet")
            if m.coordinator is not None:
                flags.append(f"coordinator: {', '.join(m.coordinator) or 'no actions'}")
            if m.queued and not m.unread_note:
                flags.append(f"{m.queued} queued")
            if m.inflight:
                flags.append(f"{m.inflight} in flight")
            if m.parked:
                flags.append(f"parked — needs a poke ({m.parked_reason or 'no wake path'})")
            if m.unread_note:
                flags.append(m.unread_note)
            if m.plugin_note:
                flags.append(f"⚠ {m.plugin_note}")
            if m.name in sessions:
                flags.append(f"session: {sessions[m.name]}")
            tier = tier_label(m.tier, m.tier_note)
            away = f' away: "{clean(m.away)}"' if m.away else ""
            lines.append(
                f"  {member_label(m)}  {m.harness}  {m.status}  {tier}"
                + (f"  [{', '.join(flags)}]" if flags else "")
                + away
            )
        return "\n".join(lines)

    def status_text(self, room: Room) -> str:
        room = self.store.refill_budget(room.id)
        state = f"paused ({room.paused_reason})" if room.paused else "active"
        lines = [
            f"{room.name}: {state}",
            f"  {cmds.budget_state(room)}"
            + (f" (refills {_hhmmss(room.budget_reset_at)})" if room.budget_on else "")
            + f"; {cmds.hops_state(room)}",
        ]
        members = self.member_rows(room.id)
        if not members:
            lines.append("  agents: none")
        for m in members:
            counts = self.store.membership_delivery_counts(m.membership_id)
            exp = self.store.batch_expiry_counts(m.membership_id)
            exp_s = ", ".join(f"{k} {v}" for k, v in sorted(exp.items())) or "none"
            tier = tier_label(m.tier, m.tier_note)
            lines.append(
                f"  {member_label(m)}: {m.status}, tier {tier}, queued {counts.get('pending', 0)},"
                f" in flight {counts.get('offered', 0)}, expired: {exp_s}"
            )
        rule_kinds = (
            "pause",
            "resume",
            "budget_set",
            "budget_exhausted",
            "loop_guard",
            "hop_limit_set",
            "rate_limited",
            "reply_taken",
            "pass_refused",
            "hold",
            "release",
            "kick",
            "remove",
            "watchdog_remind",
            "watchdog_escalate",
            "expire",
            "requeue",
        )
        evs = self.store.recent_events(room_id=room.id, kinds=rule_kinds, limit=10)
        if evs:
            lines.append("  recent rule events:")
            for e in evs:
                lines.append(f"    [{_hhmmss(e.ts)}] {e.kind}")
        else:
            lines.append("  recent rule events: none")
        if self.info.test_mode:
            lines.append("  TEST MODE")
        return "\n".join(lines)

    def status(self) -> dict[str, Any]:
        now = self.clock.now()
        rooms = []
        for r in self.store.list_rooms():
            r = self.store.refill_budget(r.id)
            rooms.append(
                {
                    "name": r.name,
                    "paused": r.paused,
                    "paused_reason": r.paused_reason,
                    "members": len(self.store.active_names(r.id)),
                    "budget_remaining": r.budget_remaining,
                    "budget_per_hour": r.budget_per_hour,
                    "hop_count": r.hop_count,
                    "hop_limit": r.hop_limit,
                }
            )
        return {
            "version": __version__,
            "commit": build_info.commit(),
            "pid": self.info.pid,
            "port": self.info.port,
            "url": self.info.url or f"http://switchboard.localhost:{self.info.port}/",
            "uptime_s": round(now - self.info.started_at, 1),
            "home": self.info.home,
            "rooms": rooms,
            "closed_rooms": self.store.count_closed_rooms(),
            "members": self.store.count_active_members(),
            "web_clients": self.hub.ws_count(),
            "test_mode": self.info.test_mode,
        }
