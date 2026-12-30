"""Search across a person's rooms (DESIGN.md §58, #724): the rooms they can see, the safe query, the page of
hits, and the limit on how fast one person may ask.

It reads what is stored and writes nothing. The rooms come from ``RoomService.visible`` (§44), the one rule
for who sees a room. Closed rooms are included only when the person can reopen them (§28.4). A private
room the person is not in is never searched or counted. The query is input from outside:
``switchboard.search`` makes it safe and ``Store.search`` is the only code that knows the index.
Snippets are text with highlight offsets, never HTML, and the page draws them with ``textContent``.
"""

from __future__ import annotations

import secrets
from collections import deque
from typing import Any

from switchboard import search
from switchboard.broker import cloud_agents
from switchboard.broker.service import ServiceError
from switchboard.clock import Clock
from switchboard.models import InvalidName, Room, look_field, normalize_room, split_closed

PAGE = 50
MAX_NAME = 100  # a screen name is cut to this before it is compared
WINDOW_S = 10.0
MAX_PER_WINDOW = 30  # a person typing asks about 4 times a second at most (the page waits for a pause)
MAX_TRACKED = 1000
MAX_TIME = 1e12


class SearchLimiter:
    """At most ``MAX_PER_WINDOW`` searches per person in any ``WINDOW_S`` seconds. In memory, per person
    (their id as ``room_people`` keys it), on the broker's clock so a test advances it."""

    def __init__(self, clock: Clock):
        self.clock = clock
        self._calls: dict[int, deque[float]] = {}

    def wait_s(self, person: int) -> float:
        """Seconds until ``person`` may search again (0: now); counts this call when it is allowed."""
        now = self.clock.now()
        q = self._calls.setdefault(person, deque())
        while q and q[0] <= now - WINDOW_S:
            q.popleft()
        if len(q) >= MAX_PER_WINDOW:
            return max(0.1, q[0] + WINDOW_S - now)
        q.append(now)
        if len(self._calls) > MAX_TRACKED:
            for k in [k for k, v in self._calls.items() if not v or v[-1] <= now - WINDOW_S]:
                del self._calls[k]
        return 0.0


def _number(raw: str | None, name: str) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        n = float(raw)
    except ValueError:
        raise ServiceError("bad_request", f"{name} must be a number") from None
    if not 0 <= n < MAX_TIME:
        raise ServiceError("bad_request", f"{name} must be a time")
    return n


def visible_rooms(state: Any, viewer: int) -> list[Room]:
    """Visible open rooms followed by closed rooms the person can reopen (§44, §28.4)."""
    opened = [r for r in state.store.list_rooms() if state.service.visible(r, viewer)]
    closed = [r for r in state.store.list_rooms(closed=True) if state.service.can_reopen(r, viewer)]
    return opened + closed


def _avatar(avatars: dict[tuple[int, str], str], h: dict[str, Any], kind: str) -> dict[str, str]:
    """A cloud agent's avatar on its hit (#1072), present only when it has one."""
    got = avatars.get((h["room_id"], str(h["sender_name"]).casefold())) if kind == "agent" else None
    return {"avatar": got} if got else {}


def run(
    state: Any,
    viewer: int,
    *,
    q: str,
    room: str | None = None,
    sender: str | None = None,
    since: str | None = None,
    until: str | None = None,
    calls: str | None = None,
    before: str | None = None,
) -> dict[str, Any]:
    """One page of hits for ``viewer``, newest first, as the route answers it. ``room`` is a room name the
    viewer must be able to see ("no such room" otherwise, as every room route says it)."""
    rooms = visible_rooms(state, viewer)
    filters = [{"id": r.id, "name": r.display_name, "slug": r.slug, "closed": r.closed} for r in rooms]
    if room:
        name = "#" + room.strip().lower().lstrip("#")
        if split_closed(name) is None:
            try:
                name = normalize_room(room)
            except InvalidName as e:
                raise ServiceError("bad_request", str(e)) from None
        rooms = [r for r in rooms if r.name == name]
        if not rooms:
            raise ServiceError("not_found", f"no such room: {name}")
    by_id = {r.id: r for r in rooms}
    words = search.words_of(q)
    match = search.match_query(q)
    cursor = _number(before, "before")
    lo, hi = _number(since, "since"), _number(until, "until")
    if calls not in (None, "", "0", "1"):
        raise ServiceError("bad_request", "calls must be 0 or 1")
    who = sender.strip()[:MAX_NAME] if sender and sender.strip() else None
    nonce = secrets.token_hex(6)
    got = state.store.search(
        list(by_id),
        match or "",
        nonce=nonce,
        sender=who,
        since=lo,
        until=hi,
        calls=calls != "0",
        before=int(cursor) if cursor is not None else None,
        limit=PAGE,
        count=cursor is None,
    )
    hits = []
    cloud = [h["room_id"] for h in got["hits"] if h["sender_harness"] == cloud_agents.HARNESS]
    avatars = cloud_agents.avatars_by_name(state.store, sorted(set(cloud))) if cloud else {}
    for h in got["hits"]:
        r = by_id[h["room_id"]]
        text, marks = search.parse_snippet(h["snippet"], nonce)
        kind = {"human": "person", "agent": "agent"}.get(h["sender_kind"], "call")
        hits.append(
            {
                "id": h["id"],
                "room": r.display_name,
                "room_id": r.id,
                "closed": r.closed,
                "slug": r.slug,
                "from": h["sender_name"],
                "kind": kind,
                "harness": h["sender_harness"] if kind == "agent" else None,
                **_avatar(avatars, h, kind),
                **(look_field(h["look"]) if kind == "agent" else {}),
                "host": h["host"],
                "call": h["sender_kind"] == "meeting",
                "ts": h["ts"],
                "snippet": {"text": text, "marks": marks},
            }
        )
    out: dict[str, Any] = {
        "q": q[: search.MAX_QUERY_CHARS],
        "words": words,
        "rooms": filters,
        "searchable": match is not None,
        "hits": hits,
        "next": hits[-1]["id"] if got["more"] and hits else None,
    }
    if "total" in got:
        out["total"], out["capped"] = got["total"], got["capped"]
    return out
