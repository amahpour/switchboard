"""The usage page's data (DESIGN.md §61, #818).

A read of stored rows for the one person asking: the open rooms they can see (§44), the
wake batches and agent messages in those rooms, how often each room's budget ran out, and the
review boards that moved in the window (§61.5).
It writes nothing. The windows and the ranking are pure (:mod:`switchboard.usage`).

The room list is taken on the broker's event loop, where the one visibility rule already
runs. The counts run on a connection of their own, so the caller can put them on a
worker thread and leave the broker's connection to the loop. A long history then does not
stall every other request.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from switchboard import review_stats, store_open
from switchboard.broker import cloud_agents
from switchboard.models import Room, look_field
from switchboard.store import Store
from switchboard.usage import daily, earlier, parse_offset, shape, window_starts


def counts(opened: store_open.Opened, rooms: Sequence[Room], offset_raw: str | None) -> dict[str, Any]:
    """The page for ``rooms`` (already the ones the viewer can see). ``offset_raw`` is the
    browser's minutes east of UTC; a value this release does not know is UTC.

    Reads on a connection of its own (``Opened.reader``: SQLite's file read-only, or a second Postgres
    connection) and closes it. Safe to call off the event loop: it does not touch the broker's own connection.
    """
    with opened.reader() as store:
        return counts_on(store, rooms, offset_raw)


def counts_on(store: Store, rooms: Sequence[Room], offset_raw: str | None) -> dict[str, Any]:
    """``counts`` on a store already open, on either engine (§4.1): the reads themselves."""
    offset = parse_offset(offset_raw)
    now = float(store.clock.now())
    today, week = window_starts(now, offset)
    ids = [r.id for r in rooms]
    page = shape(
        rooms,
        store.usage_wakes(ids, since=week, today=today, until=now),
        store.usage_posts(ids, since=week, today=today, until=now),
        store.usage_exhausted(ids, since=week, until=now),
        now=now,
        offset_min=offset,
        today_start=today,
        week_start=week,
    )
    # the chart's seven days, and the two periods before, for the tiles' change (§61.6)
    page["days"] = daily(store.usage_wake_times(ids, since=week, until=now), week)
    (y0, y1), (w0, w1) = earlier(today, week)
    page["before"] = {
        "today": store.usage_span(ids, since=y0, until=y1),
        "week": store.usage_span(ids, since=w0, until=w1),
    }
    boards, items, events = store.usage_reviews(ids, since=week, until=now)
    agents = store.usage_agents(ids)
    page["reviews"] = review_stats.shape(
        rooms,
        boards,
        [item for _, item in items],
        {item.id: board for board, item in items},
        events,
        {key: (harness, host) for key, (harness, host, _) in agents.items()},
        now=now,
        today_start=today,
        week_start=week,
    )
    _avatars(store, rooms, page)
    _looks(rooms, page, agents)
    return page


def _looks(
    rooms: Sequence[Room], page: dict[str, Any], agents: dict[tuple[int, str], tuple[str, str, str | None]]
) -> None:
    """An agent's look on its rows, the agents' and the reviewers' (#1281, §29.12): its newest membership's
    in that room, on a row of the same harness (and device, where the row says one)."""
    by_name = {r.name: r.id for r in rooms if isinstance(r, Room)}
    for row in [*page["agents"], *page["reviews"]["agents"]]:
        got = agents.get((by_name.get(row["room"], -1), str(row["name"]).casefold()))
        if got and row["harness"] == got[0] and row.get("host", got[1]) == got[1]:
            row.update(look_field(got[2]))


def _avatars(store: Store, rooms: Sequence[Room], page: dict[str, Any]) -> None:
    """A cloud agent's avatar on its rows, the agents' and the reviewers' (#1072, §29.11): present only when
    has one, from the token's connector sign-in and nothing the agent sent."""
    cloud = [r.id for r in rooms if isinstance(r, Room)]
    by_name = {r.name: r.id for r in rooms if isinstance(r, Room)}
    avatars = cloud_agents.avatars_by_name(store, cloud) if cloud else {}
    if not avatars:
        return
    for row in [*page["agents"], *page["reviews"]["agents"]]:
        got = avatars.get((by_name.get(row["room"], -1), str(row["name"]).casefold()))
        if got and row["harness"] == cloud_agents.HARNESS:
            row["avatar"] = got
