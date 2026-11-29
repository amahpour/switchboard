"""store: how many calls are open (DESIGN.md §52, ``[meeting] max_calls``, #607)."""

from __future__ import annotations

import pytest
from conftest import FakeClock

from switchboard.store import Store


@pytest.mark.postgres
def test_count_open_meetings_counts_joining_and_live_calls_in_every_room(store_on: Store) -> None:
    """The limit is the bot's memory, so it counts across rooms and counts a call from the moment it
    is joining; a call that ended, with or without an error, no longer counts. Fails if the count
    is per room (two rooms would each get a call under a limit of one), if joining calls are
    left out, or if ended ones stay in."""
    assert store_on.count_open_meetings() == 0
    a = store_on.create_room("a", "alice", 60, 6)
    b = store_on.create_room("b", "alice", 60, 6)
    c = store_on.create_room("c", "alice", 60, 6)
    first = store_on.insert_meeting(a.id, started_by="alice", platform="zoom")
    assert store_on.count_open_meetings() == 1  # joining
    store_on.set_meeting_live(first.id)
    second = store_on.insert_meeting(b.id, started_by="alice", platform="meet")
    assert store_on.count_open_meetings() == 2  # one live, one joining, two rooms
    store_on.end_meeting(second.id, "could not join")
    assert store_on.count_open_meetings() == 1
    store_on.end_meeting(first.id, None)
    assert store_on.count_open_meetings() == 0
    store_on.insert_meeting(c.id, started_by="alice", platform="teams")  # a room may start another one later
    store_on.insert_meeting(a.id, started_by="alice", platform="zoom")  # and so may the first
    assert store_on.count_open_meetings() == 2


@pytest.mark.postgres
def test_a_call_records_when_it_went_live_once(store_on: Store, clock: FakeClock) -> None:
    """The call's details say "Live since" (§54), so the time it went live is kept: nothing while it is
    joining, the broker's clock when it goes live, and never moved by a later call to set it live (a second
    push, a retry) or after it ended. Fails if ``live_at`` is the time it started, is overwritten, or is
    set on a call that is not joining."""
    room = store_on.create_room("a", "alice", 60, 6)
    row = store_on.insert_meeting(room.id, started_by="alice", platform="zoom")
    assert row.state == "joining" and row.live_at is None
    clock.advance(42)
    store_on.set_meeting_live(row.id)
    live = store_on.meeting_by_id(row.id)
    assert live is not None and live.state == "live" and live.live_at == clock.now() != row.started_at
    clock.advance(10)
    store_on.set_meeting_live(row.id)  # already live: left as it is
    again = store_on.meeting_by_id(row.id)
    assert again is not None and again.live_at == live.live_at
    store_on.end_meeting(row.id, None)
    store_on.set_meeting_live(row.id)  # ended: not brought back
    ended = store_on.meeting_by_id(row.id)
    assert ended is not None and ended.state == "ended" and ended.live_at == live.live_at
