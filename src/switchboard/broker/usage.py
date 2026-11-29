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

import os
from collections.abc import Sequence
from typing import Any

from switchboard import db, review_stats
from switchboard.clock import Clock
from switchboard.models import Room
from switchboard.store import Store
from switchboard.usage import daily, earlier, parse_offset, shape, window_starts


def counts(
    db_path: str | os.PathLike[str],
    clock: Clock,
    rooms: Sequence[Room],
    offset_raw: str | None,
) -> dict[str, Any]:
    """The page for ``rooms`` (already the ones the viewer can see). ``offset_raw`` is the
    browser's minutes east of UTC; a value this release does not know is UTC.

    Opens a read-only connection and closes it. Safe to call off the event loop: it does not
    touch the broker's own connection.
    """
    con = db.connect(db_path, readonly=True)
    try:
        return counts_on(Store(con, clock), rooms, offset_raw)
    finally:
        con.close()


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
    page["reviews"] = review_stats.shape(
        rooms,
        boards,
        [item for _, item in items],
        {item.id: board for board, item in items},
        events,
        store.usage_agents(ids),
        now=now,
        today_start=today,
        week_start=week,
    )
    return page
