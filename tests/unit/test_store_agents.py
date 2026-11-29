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


def test_participant_upsert_and_reactivate(store: Store) -> None:
    room, p, m = setup(store)
    assert store.find_participant("test", "test:a").id == p.id
    ended = store.end_participant(p.id)
    assert [x.id for x in ended] == [m.id]
    assert store.get_participant(p.id).ended_at is not None
    assert store.participant_memberships(p.id) == []
    p2 = store.upsert_participant("test", "test:a", status="busy")
    assert p2.id == p.id and p2.active
    with pytest.raises(ValueError):
        store.upsert_participant("test", "test:b", bogus=1)


def test_name_reuse_and_kick_memory(store: Store, clock: FakeClock) -> None:
    room, p, m = setup(store)
    q = store.upsert_participant("test", "test:b", status="busy")
    assert store.name_used_by_other(room.id, "ALPHA", q.id, clock.now() - 86400)
    store.end_membership(m.id, "kick", kicked=True)
    assert store.was_kicked(room.id, p.id)
    clock.advance(86401)
    assert not store.name_used_by_other(room.id, "alpha", q.id, clock.now() - 86400)


def test_end_membership_cancels_open_offers(store: Store) -> None:
    room, p, m = setup(store)
    mid = store.insert_message(room.id, sender_name="alice", sender_kind="human", via="web", text="x").id
    b = store.create_batch(m.id, path="read", kind="pull", items=[(mid, True)])
    store.end_membership(m.id, "leave")
    assert store.get_batch(b.id).state == "cancelled"
    assert store.deliveries(m.id)[0]["state"] == "revoked"


def test_budget_notice_once_per_window(store: Store) -> None:
    room, _p, _m = setup(store)
    assert store.mark_budget_notice(room.id, room.budget_window_start)
    assert not store.mark_budget_notice(room.id, room.budget_window_start)
    assert store.mark_budget_notice(room.id, room.budget_window_start + 3600)
