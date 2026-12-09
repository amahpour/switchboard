"""Fan-out to WebSocket clients and UDS tail subscribers (DESIGN.md §5.5).

Publishing is synchronous (``put_nowait`` into per-subscriber queues), so a
message committed to SQLite and published in the same event-loop step can't
race a subscriber that is registering and reading its backlog.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger("switchboard.hub")

QUEUE_MAX = 2000
WS_QUEUE_MAX = 40000
MEMBERS_DEBOUNCE_S = 0.2


class Subscriber:
    """Base class. ``rooms`` is the set of room names this subscriber follows."""

    kinds: frozenset[str] = frozenset({"msg", "members", "room", "notice", "rooms"})

    def __init__(self) -> None:
        self.rooms: set[str] = set()
        self.q: asyncio.Queue[Any] = asyncio.Queue(maxsize=QUEUE_MAX)
        self.closed = False
        self.sid_hash: str | None = None
        self.close_code = 1008  # what a WebSocket is closed with: a shutdown says 1012 (lifecycle.py)

    def wants(self, kind: str, room: str | None) -> bool:
        if self.closed or kind not in self.kinds:
            return False
        return room is None or room in self.rooms

    def format(self, kind: str, room: str | None, data: dict[str, Any]) -> Any:
        raise NotImplementedError

    def offer(self, item: Any) -> bool:
        if self.closed:
            return False
        try:
            self.q.put_nowait(item)
            return True
        except asyncio.QueueFull:
            log.warning("subscriber queue full; dropping subscriber")
            self.close()
            return False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                self.q.put_nowait(None)
            except asyncio.QueueFull:
                # make room for the sentinel
                try:
                    self.q.get_nowait()
                    self.q.put_nowait(None)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass


class WsSubscriber(Subscriber):
    """A browser WebSocket. Frames are the §5.5 server->client shapes, plus ``people``: everyone
    on a hosted broker and who has a page open (§44.8), ``pins``: a room's pinned decisions
    (§48), ``icons``: an agent's avatar was set or reset (§29.11; the page fetches its stylesheet),
    ``board``: a room's whiteboard changed (§56), and ``asks``: a room's agents' asks for their person
    (§65). ``review`` is the pull-request board, a different thing."""

    kinds: frozenset[str] = Subscriber.kinds | {"review", "people", "pins", "icons", "file", "board", "asks"}

    def __init__(self) -> None:
        super().__init__()
        # a hello may replay up to 500 lines for each of 64 rooms
        self.q = asyncio.Queue(maxsize=WS_QUEUE_MAX)
        self.person: int | None = None  # whose page (0: the owner), for private rooms (§44)

    def format(self, kind: str, room: str | None, data: dict[str, Any]) -> Any:
        if kind in ("rooms", "people", "icons"):
            return {"t": kind, **data}
        return {"t": kind, "room": room, **data}

    async def run_sender(self, send_text: Callable[[str], Any], close: Callable[[int], Any]) -> None:
        try:
            while True:
                item = await self.q.get()
                if item is None:
                    await close(self.close_code)
                    return
                await send_text(json.dumps(item, ensure_ascii=False))
        except asyncio.CancelledError:
            raise
        except Exception:  # client went away
            self.closed = True


class Hub:
    def __init__(self) -> None:
        self.subs: set[Subscriber] = set()
        self._members_pending: dict[str, asyncio.TimerHandle] = {}
        self._members_fn: Callable[[str], list[dict[str, Any]] | None] | None = None
        self._settings_pending: dict[str, asyncio.TimerHandle] = {}
        self._settings_fn: Callable[[str], dict[str, Any] | None] | None = None
        # a room's review board follows who is in the room (DESIGN.md §37.12): see _flush_members
        self._board_fn: Callable[[str], list[dict[str, Any]] | None] | None = None
        self._member_names: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {}

    # registration ----------------------------------------------------------
    def add(self, sub: Subscriber) -> None:
        self.subs.add(sub)

    def remove(self, sub: Subscriber) -> None:
        self.subs.discard(sub)
        sub.close()

    def ws_count(self) -> int:
        return sum(1 for s in self.subs if isinstance(s, WsSubscriber) and not s.closed)

    def online_persons(self) -> set[int]:
        """Whose pages are open now (0: the owner), for the People list (§44.8)."""
        return {
            s.person
            for s in self.subs
            if isinstance(s, WsSubscriber) and not s.closed and s.person is not None
        }

    # publishing ------------------------------------------------------------
    def publish(self, kind: str, room: str | None, data: dict[str, Any]) -> int:
        n = 0
        for sub in list(self.subs):
            if sub.closed:
                self.subs.discard(sub)
                continue
            if sub.wants(kind, room) and sub.offer(sub.format(kind, room, data)):
                n += 1
        return n

    def message(self, room: str, msg: dict[str, Any]) -> int:
        return self.publish("msg", room, {"msg": msg})

    def notice(self, room: str | None, level: str, text: str) -> int:
        return self.publish("notice", room, {"level": level, "text": text})

    def room_settings(self, room: str, settings: dict[str, Any]) -> int:
        return self.publish("room", room, {"settings": settings})

    def review(self, room: str, boards: list[dict[str, Any]]) -> int:
        """A room's open review boards after a move, none once the last is closed (§37.5, §37.14);
        the web UI subscribes to it."""
        return self.publish("review", room, {"boards": boards})

    def room_board(self, room: str, data: dict[str, Any]) -> int:
        """Elements just accepted on the room's whiteboard (§56). Pages that follow the room get them."""
        return self.publish("board", room, data)

    def file_stored(self, room: str, data: dict[str, Any]) -> int:
        """A pending upload finished: the page turns that message's card into a download (§53)."""
        return self.publish("file", room, data)

    def asks(self, room: str, asks: list[dict[str, Any]]) -> int:
        """A room's asks after one is made, answered or closed (§65): every open one, and those answered
        whose agent hasn't spoken since. The web UI's Needs view and chat subscribe to it."""
        return self.publish("asks", room, {"asks": asks})

    def pins(self, room: str, pins: list[dict[str, Any]]) -> int:
        """A room's pinned messages after a pin or an unpin (§48); the web UI subscribes to it."""
        return self.publish("pins", room, {"pins": pins})

    def unsubscribe_person(self, room: str, person: int) -> None:
        """A person left a private room (§44): their pages stop getting its frames at once."""
        for sub in self.subs:
            if isinstance(sub, WsSubscriber) and sub.person == person:
                sub.rooms.discard(room)

    def rooms_changed(self, names: list[str]) -> int:
        return self.publish("rooms", None, {"rooms": names})

    def set_members_source(self, fn: Callable[[str], list[dict[str, Any]] | None]) -> None:
        self._members_fn = fn

    def set_board_source(self, fn: Callable[[str], list[dict[str, Any]] | None]) -> None:
        self._board_fn = fn

    def members_changed(self, room: str) -> None:
        """Debounced (200 ms) full buddy-list snapshot for ``room``."""
        if room in self._members_pending:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no loop (unit tests): publish right away
            self._flush_members(room)
            return
        self._members_pending[room] = loop.call_later(MEMBERS_DEBOUNCE_S, self._flush_members, room)

    def board_read(self, room: str) -> None:
        """A page read ``room``'s boards over HTTP (§37.14). What it read is as of that moment, and
        ``_board_follows_members`` compares only with the last flush, so a read between a change and its flush
        can hold a state the flush then calls unchanged (offline and back within the debounce, #1107). Forget
        the last flush: the next one sends the boards again, whatever they hold."""
        self._member_names.pop(room, None)

    def _flush_members(self, room: str) -> None:
        self._members_pending.pop(room, None)
        if self._members_fn is None:
            return
        members = self._members_fn(room)
        if members is not None:
            self.publish("members", room, {"members": members})
            self._board_follows_members(room, members)

    def _board_follows_members(self, room: str, members: list[dict[str, Any]]) -> None:
        """When who is in ``room``, or who is offline in it, changed, publish its review board again.
        Whether an option is "recommended" is every agent in the room agreeing (§37.12), and a
        contested finding is a person's once its raiser has left or gone offline (§37.13), so a join,
        a leave or a drop to offline changes what the board says without any move, and so does naming or
        removing the room's coordinator (the ready line is its alone, §37.21). Any other status
        change (busy, idle) doesn't: the same agents are there, as reachable as before."""
        names = tuple(sorted(str(m.get("name")) for m in members))
        gone = tuple(sorted(str(m.get("name")) for m in members if m.get("status") == "offline"))
        # who the coordinator is: a board's ready line exists only with one (#985, §37.21)
        lead = tuple(sorted(str(m.get("name")) for m in members if m.get("coordinator") is not None))
        if self._member_names.get(room) == (names, gone, lead):
            return
        self._member_names[room] = (names, gone, lead)
        boards = self._board_fn(room) if self._board_fn is not None else None
        if boards:
            self.publish("review", room, {"boards": boards})

    def set_settings_source(self, fn: Callable[[str], dict[str, Any] | None]) -> None:
        self._settings_fn = fn

    def settings_changed(self, room: str) -> None:
        """Debounced (200 ms) room settings frame (paused, budget, hops) for ``room``."""
        if room in self._settings_pending:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._flush_settings(room)
            return
        self._settings_pending[room] = loop.call_later(MEMBERS_DEBOUNCE_S, self._flush_settings, room)

    def _flush_settings(self, room: str) -> None:
        self._settings_pending.pop(room, None)
        if self._settings_fn is None:
            return
        settings = self._settings_fn(room)
        if settings is not None:
            self.room_settings(room, settings)

    def drop_room(self, room: str) -> None:
        """``room`` was closed or deleted (DESIGN.md §28): nobody follows that name any more,
        and its debounced members/settings frames are cancelled. A room created again under
        the name never streams into an old web page or ``tail``: web pages subscribe again
        after the ``rooms`` frame, an old ``tail`` goes quiet after the close notice."""
        for sub in self.subs:
            sub.rooms.discard(room)
        for pending in (self._members_pending, self._settings_pending):
            h = pending.pop(room, None)
            if h is not None:
                h.cancel()
        self._member_names.pop(room, None)

    # sessions --------------------------------------------------------------
    def close_sessions(self, sid_hash: str | None = None) -> int:
        """Close WebSockets of one session (or of all sessions when None)."""
        n = 0
        for sub in list(self.subs):
            if isinstance(sub, WsSubscriber) and (sid_hash is None or sub.sid_hash == sid_hash):
                self.remove(sub)
                n += 1
        return n

    def close_all(self, code: int = 1008) -> None:
        """Close every subscriber; a WebSocket with ``code`` (a shutdown's drain passes 1012)."""
        for h in list(self._members_pending.values()) + list(self._settings_pending.values()):
            h.cancel()
        self._members_pending.clear()
        self._settings_pending.clear()
        for sub in list(self.subs):
            sub.close_code = code
            self.remove(sub)
