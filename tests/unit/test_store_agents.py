"""store: participants, memberships, batches, two-phase confirmation, cursor_id (DESIGN.md §4, §8.7)."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakeClock

from switchboard import db
from switchboard.store import Store, StoreError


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


def test_batch_confirm_and_cursor(store: Store) -> None:
    room, p, m = setup(store)
    ids = [
        store.insert_message(room.id, sender_name="alice", sender_kind="human", via="web", text=f"t{i}").id
        for i in range(3)
    ]
    b = store.create_batch(m.id, path="read", kind="pull", items=[(ids[1], True), (ids[2], True)])
    assert store.inflight_offer(m.id)
    with pytest.raises(StoreError):
        store.create_batch(m.id, path="read", kind="pull", items=[(ids[1], True)])  # not pending
    store.confirm_batch(b.id, "test")
    # message 0 is still pending, so the cursor can't pass it
    assert store.get_membership(m.id).cursor_id == 0
    b0 = store.create_batch(m.id, path="read", kind="pull", items=[(ids[0], True)])
    store.confirm_batch(b0.id, "test")
    assert store.get_membership(m.id).cursor_id == ids[2]
    assert store.confirm_batch(b0.id, "again") is None  # only offered batches confirm


def test_confirm_chatter_is_handled_and_stubs_are_notified(store: Store) -> None:
    room, p, m = setup(store)
    q = store.upsert_participant("test", "test:b", status="busy")
    mq = store.create_membership(room.id, q.id, "beta")
    chat = store.insert_message(
        room.id, sender_name="beta", sender_kind="agent", via="mcp", text="c", sender_membership_id=mq.id
    )
    ment = store.insert_message(
        room.id,
        sender_name="beta",
        sender_kind="agent",
        via="mcp",
        text="@alpha",
        sender_membership_id=mq.id,
        mentions=["alpha"],
    )
    b = store.create_batch(m.id, path="hook_ctx", kind="priority", items=[(chat.id, True), (ment.id, False)])
    store.confirm_batch(b.id, "ack")
    ds = {d["message_id"]: d for d in store.deliveries(m.id)}
    assert ds[chat.id]["state"] == "handled"
    assert ds[ment.id]["state"] == "pending" and ds[ment.id]["notified_at"] is not None


def test_an_expired_offer_goes_back_to_pending_and_counts_as_an_attempt(store: Store) -> None:
    room, p, m = setup(store)
    mid = store.insert_message(room.id, sender_name="alice", sender_kind="human", via="web", text="x").id
    b = store.create_batch(m.id, path="wait", kind="wake", items=[(mid, True)], counted=True)
    assert store.room_by_id(room.id).budget_remaining == 59
    store.expire_batch(b.id, "no_ack")
    d = store.deliveries(m.id)[0]
    assert d["state"] == "pending" and d["attempts"] == 1 and d["batch_id"] is None
    assert store.room_by_id(room.id).budget_remaining == 59  # a failed wake still used its turn


def test_end_membership_cancels_open_offers(store: Store) -> None:
    room, p, m = setup(store)
    mid = store.insert_message(room.id, sender_name="alice", sender_kind="human", via="web", text="x").id
    b = store.create_batch(m.id, path="read", kind="pull", items=[(mid, True)])
    store.end_membership(m.id, "leave")
    assert store.get_batch(b.id).state == "cancelled"
    assert store.deliveries(m.id)[0]["state"] == "revoked"


def test_mark_handled_and_unhandled_priority(store: Store) -> None:
    room, p, m = setup(store)
    mid = store.insert_message(room.id, sender_name="alice", sender_kind="human", via="web", text="x").id
    b = store.create_batch(m.id, path="read", kind="pull", items=[(mid, True)])
    store.confirm_batch(b.id, "t")
    assert store.unhandled_priority(m.id) == 1
    assert store.mark_handled(m.id) == 1
    assert store.unhandled_priority(m.id) == 0


@pytest.mark.postgres
def test_budget_notice_once_per_window(store_on: Store) -> None:
    room, _p, _m = setup(store_on)
    assert store_on.mark_budget_notice(room.id, room.budget_window_start)
    assert not store_on.mark_budget_notice(room.id, room.budget_window_start)
    assert store_on.mark_budget_notice(room.id, room.budget_window_start + 3600)
