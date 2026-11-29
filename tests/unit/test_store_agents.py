"""store: participants, memberships, and ending one cancels its offers (DESIGN.md §4, §8.7). Batches, their
confirmation and the cursor are test_store_delivery.py's, on both engines."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakeClock

from switchboard import db
from switchboard.store import Store


@pytest.fixture
def store(tmp_path: Path, clock: FakeClock) -> Store:
    return Store(db.open_db(tmp_path / "y.db"), clock)


def setup(store: Store):
    room = store.create_room("#build", "alice", 60, 6)
    p = store.upsert_participant("test", "test:a", status="busy")
    m = store.create_membership(room.id, p.id, "alpha")
    return room, p, m


@pytest.mark.postgres
def test_participant_upsert_and_reactivate(store_on: Store) -> None:
    room, p, m = setup(store_on)
    assert store_on.find_participant("test", "test:a").id == p.id
    ended = store_on.end_participant(p.id)
    assert [x.id for x in ended] == [m.id]
    assert store_on.get_participant(p.id).ended_at is not None
    assert store_on.participant_memberships(p.id) == []
    p2 = store_on.upsert_participant("test", "test:a", status="busy")
    assert p2.id == p.id and p2.active
    with pytest.raises(ValueError):
        store_on.upsert_participant("test", "test:b", bogus=1)


@pytest.mark.postgres
def test_name_reuse_and_kick_memory(store_on: Store, clock: FakeClock) -> None:
    room, p, m = setup(store_on)
    q = store_on.upsert_participant("test", "test:b", status="busy")
    assert store_on.name_used_by_other(room.id, "ALPHA", q.id, clock.now() - 86400)
    store_on.end_membership(m.id, "kick", kicked=True)
    assert store_on.was_kicked(room.id, p.id)
    clock.advance(86401)
    assert not store_on.name_used_by_other(room.id, "alpha", q.id, clock.now() - 86400)


@pytest.mark.postgres
def test_end_membership_cancels_open_offers(store_on: Store) -> None:
    room, p, m = setup(store_on)
    mid = store_on.insert_message(room.id, sender_name="alice", sender_kind="human", via="web", text="x").id
    b = store_on.create_batch(m.id, path="read", kind="pull", items=[(mid, True)])
    store_on.end_membership(m.id, "leave")
    assert store_on.get_batch(b.id).state == "cancelled"
    assert store_on.deliveries(m.id)[0]["state"] == "revoked"


@pytest.mark.postgres
def test_budget_notice_once_per_window(store_on: Store) -> None:
    room, _p, _m = setup(store_on)
    assert store_on.mark_budget_notice(room.id, room.budget_window_start)
    assert not store_on.mark_budget_notice(room.id, room.budget_window_start)
    assert store_on.mark_budget_notice(room.id, room.budget_window_start + 3600)
