"""store: rooms, messages + classification, membership reads, events, web sessions, restart recovery.
Every test runs on both engines (marked ``postgres``: #1026, #1027)."""

from __future__ import annotations

import hashlib
import json

import pytest
from conftest import FakeClock
from sqlalchemy import text

from switchboard.store import SAY_KEY_TTL_S, Conflict, Store


def add_agent(store: Store, room_id: int, name: str, *, harness: str = "test") -> tuple[int, int]:
    """Insert a participant + active membership directly (M2 owns the real join path), on either engine."""
    with store.sql.tx():
        pid_row = store.sql.all(
            text(
                "INSERT INTO participants(harness, session_key, status, created_at)"
                " VALUES(:harness, :key, 'idle', 0) RETURNING id"
            ),
            {"harness": harness, "key": f"{harness}:{name}"},
        )[0][0]
        last = store.last_message_id(room_id)
        mid = store.sql.all(
            text(
                "INSERT INTO memberships(room_id, participant_id, screen_name, joined_at, join_msg_id)"
                " VALUES(:room, :participant, :name, 0, :last) RETURNING id"
            ),
            {"room": room_id, "participant": pid_row, "name": name, "last": last},
        )[0][0]
        return pid_row, mid


def delivery_rows(store: Store) -> dict[tuple[int, int], tuple[int, int, str]]:
    """Every delivery row, ``(membership, message)`` to its ``(prio, mentioned, state)``, on either engine."""
    return {
        (x["membership_id"], x["message_id"]): (x["prio"], x["mentioned"], x["state"])
        for x in store.sql.all(text("SELECT * FROM deliveries"))
    }


@pytest.mark.postgres
def test_rooms(store_on: Store, clock: FakeClock) -> None:
    r = store_on.create_room("#build", "alice", 60, 6)
    assert r.name == "#build" and r.slug == "build"
    assert r.budget_remaining == 60 and r.budget_per_hour == 60 and r.hop_limit == 6
    assert r.budget_window_start == clock.now() and not r.paused
    with pytest.raises(Conflict):
        store_on.create_room("#build", "alice", 60, 6)
    store_on.create_room("#alpha", "alice", 60, 6)
    assert [x.name for x in store_on.list_rooms()] == ["#alpha", "#build"]
    assert store_on.get_room("#nope") is None
    r = store_on.set_paused(r.id, True, "paused by alice")
    assert r.paused and r.paused_reason == "paused by alice"
    r = store_on.set_budget(r.id, 3)
    assert r.budget_remaining == 3
    with pytest.raises(ValueError):
        store_on.set_budget(r.id, -1)


@pytest.mark.postgres
def test_budget_refill_fixed_hourly_window(store_on: Store, clock: FakeClock) -> None:
    r = store_on.create_room("#b", "alice", 60, 6)
    store_on.set_budget(r.id, 5)
    clock.advance(3599)
    assert store_on.refill_budget(r.id).budget_remaining == 5
    clock.advance(2)
    r2 = store_on.refill_budget(r.id)
    assert r2.budget_remaining == 60
    assert r2.budget_window_start == r.budget_window_start + 3600
    clock.advance(3 * 3600)
    r3 = store_on.refill_budget(r.id)
    assert r3.budget_window_start == r.budget_window_start + 4 * 3600


@pytest.mark.postgres
def test_messages_history_and_hops(store_on: Store, clock: FakeClock) -> None:
    r = store_on.create_room("#b", "alice", 60, 6)
    ids = []
    for i in range(5):
        clock.advance(1)
        m = store_on.insert_message(r.id, sender_name="alice", sender_kind="human", via="web", text=f"m{i}")
        ids.append(m.id)
    assert ids == sorted(ids)
    assert [m.text for m in store_on.history(r.id)] == [f"m{i}" for i in range(5)]
    assert [m.text for m in store_on.history(r.id, limit=2)] == ["m3", "m4"]
    assert [m.text for m in store_on.history(r.id, after=ids[1])] == ["m2", "m3", "m4"]
    assert [m.text for m in store_on.history(r.id, after=ids[1], limit=1)] == ["m2"]
    assert store_on.last_message_id(r.id) == ids[-1]
    assert store_on.room_by_id(r.id).last_msg_at == clock.now()
    # hop counter: agent chat +1, human chat resets, notices don't count
    store_on.insert_message(r.id, sender_name="a", sender_kind="agent", via="mcp", text="x")
    store_on.insert_message(r.id, sender_name="a", sender_kind="agent", via="mcp", text="y")
    store_on.insert_message(
        r.id, sender_name="switchboard", sender_kind="system", via="system", kind="notice", text="n"
    )
    assert store_on.room_by_id(r.id).hop_count == 2
    store_on.insert_message(r.id, sender_name="alice", sender_kind="human", via="cli", text="reset")
    assert store_on.room_by_id(r.id).hop_count == 0
    m = store_on.get_message(ids[0])
    assert m is not None and m.sender_kind == "human" and m.via == "web" and m.mentions == []


@pytest.mark.postgres
def test_live_say_receipt_and_message_commit_together(store_on: Store, clock: FakeClock) -> None:
    """A duplicate write rejected at the store_on leaves no message, delivery or extra hop."""
    room = store_on.create_room("#build", "alice", 60, 6)
    _, sender = add_agent(store_on, room.id, "writer")
    _, reader = add_agent(store_on, room.id, "reader")
    key_hash = hashlib.sha256(b"send-1").hexdigest()
    args = dict(
        sender_name="writer",
        sender_kind="agent",
        via="mcp",
        text="hello",
        sender_membership_id=sender,
        say_key_hash=key_hash,
    )
    posted = store_on.insert_message(room.id, **args)
    with pytest.raises(Conflict, match="already has a post"):
        store_on.insert_message(room.id, **args)
    assert store_on.say_key_message(sender, key_hash) == posted.id
    assert [msg.id for msg in store_on.history(room.id)] == [posted.id]
    assert [k[0] for k in delivery_rows(store_on)] == [reader]
    assert store_on.room_by_id(room.id).hop_count == 1
    clock.advance(SAY_KEY_TTL_S)
    store_on.say_key_purge()
    assert store_on.sql.all(text("SELECT COUNT(*) FROM say_keys"))[0][0] == 0
    assert store_on.say_key_message(sender, key_hash) is None


@pytest.mark.postgres
def test_delivery_classification(store_on: Store) -> None:
    """§8.1: human -> prio 2, @mention -> 1, chatter -> 0; sender excluded; notices never delivered."""
    r = store_on.create_room("#b", "alice", 60, 6)
    _, m_a = add_agent(store_on, r.id, "alpha")
    _, m_b = add_agent(store_on, r.id, "beta")
    h = store_on.insert_message(r.id, sender_name="alice", sender_kind="human", via="web", text="hi all")
    a = store_on.insert_message(
        r.id,
        sender_name="alpha",
        sender_kind="agent",
        via="mcp",
        text="@beta look",
        sender_membership_id=m_a,
        mentions=["beta"],
    )
    c = store_on.insert_message(
        r.id, sender_name="beta", sender_kind="agent", via="mcp", text="ok", sender_membership_id=m_b
    )
    store_on.insert_message(
        r.id, sender_name="switchboard", sender_kind="system", via="system", kind="notice", text="n"
    )
    assert delivery_rows(store_on) == {
        (m_a, h.id): (2, 0, "pending"),
        (m_b, h.id): (2, 0, "pending"),
        (m_b, a.id): (1, 1, "pending"),
        (m_a, c.id): (0, 0, "pending"),
    }


@pytest.mark.postgres
def test_members_view_hold_and_end(store_on: Store) -> None:
    r = store_on.create_room("#b", "alice", 60, 6)
    _, mid = add_agent(store_on, r.id, "claude-1", harness="claude")
    store_on.insert_message(r.id, sender_name="alice", sender_kind="human", via="web", text="x")
    [m] = store_on.members(r.id)
    assert (m.name, m.harness, m.status, m.queued, m.inflight, m.held) == (
        "claude-1",
        "claude",
        "idle",
        1,
        0,
        False,
    )
    assert store_on.find_member(r.id, "CLAUDE-1") is not None
    store_on.set_held(mid, True)
    assert store_on.members(r.id)[0].held
    store_on.set_held(mid, False)
    assert not store_on.members(r.id)[0].held
    store_on.end_membership(mid, "removed")
    assert store_on.members(r.id) == []
    row = store_on.sql.one(text("SELECT * FROM memberships WHERE id=:id"), {"id": mid})
    assert row["kicked"] == 0 and row["left_reason"] == "removed"  # nothing bars it (#1181)
    assert {x[0] for x in store_on.sql.all(text("SELECT state FROM deliveries"))} == {"revoked"}
    # the name is free again for a new active membership
    add_agent(store_on, r.id, "claude-1")


@pytest.mark.postgres
def test_events(store_on: Store, clock: FakeClock) -> None:
    r = store_on.create_room("#b", "alice", 60, 6)
    store_on.add_event("pause", room_id=r.id, data={"via": "web"})
    clock.advance(1)
    store_on.add_event("login", data={"what": "session"})
    evs = store_on.recent_events(limit=10)
    assert [e.kind for e in evs] == ["login", "pause"]
    assert [e.kind for e in store_on.recent_events(room_id=r.id)] == ["pause"]
    assert store_on.recent_events(kinds=["pause"])[0].data == {"via": "web"}


@pytest.mark.postgres
def test_web_sessions_slide_and_expire(store_on: Store, clock: FakeClock) -> None:
    store_on.web_session_create("h1", 100)
    assert store_on.web_session_valid("h1")
    clock.advance(90)
    assert store_on.web_session_touch("h1", 100)  # slides to now+100
    clock.advance(90)
    assert store_on.web_session_touch("h1", 100)
    clock.advance(101)
    assert not store_on.web_session_valid("h1")
    assert not store_on.web_session_touch("h1", 100)
    assert store_on.web_session_count() == 0  # expired session deleted on touch
    store_on.web_session_create("a", 100)
    store_on.web_session_create("b", 100)
    assert store_on.web_session_delete("a") == 1
    assert store_on.web_session_delete_all() == 1
    store_on.web_session_create("c", 10)
    clock.advance(11)
    assert store_on.web_session_purge() == 1


@pytest.mark.postgres
def test_recover_on_start(store_on: Store, clock: FakeClock) -> None:
    """§4 restart semantics: offered batches expire and revert; everyone offline, nobody ended: a session
    over HTTPS is tied to no process the broker could probe, so each comes back with its next call.
    Only the former idle session keeps the status source that lets a listener repark."""
    store = store_on
    r = store.create_room("#b", "alice", 60, 6)
    first_part, first_m = add_agent(store, r.id, "first")
    second_part, second_m = add_agent(store, r.id, "second")
    store.set_status(second_part, "waiting-approval", "hook:approval")
    msg = store.insert_message(r.id, sender_name="alice", sender_kind="human", via="web", text="x")
    msg2 = store.insert_message(r.id, sender_name="alice", sender_kind="human", via="web", text="y")
    with store.sql.tx():
        bid = store.sql.all(
            text(
                "INSERT INTO batches(membership_id, path, kind, created_at) VALUES(:m, 'wait', 'wake', 0)"
                " RETURNING id"
            ),
            {"m": first_m},
        )[0][0]
        store.sql.run(
            text(
                "UPDATE deliveries SET state='offered', batch_id=:b"
                " WHERE membership_id=:m AND message_id=:msg"
            ),
            {"b": bid, "m": first_m, "msg": msg.id},
        )
    res = store.recover_on_start()
    assert res == {"batches_expired": 1, "deliveries_reverted": 1, "participants_offline": 2}
    b = store.sql.one(text("SELECT * FROM batches WHERE id=:id"), {"id": bid})
    assert b["state"] == "expired" and b["expire_reason"] == "restart"
    delivery = text("SELECT * FROM deliveries WHERE membership_id=:m AND message_id=:msg")
    d = store.sql.one(delivery, {"m": first_m, "msg": msg.id})
    assert d["state"] == "pending" and d["attempts"] == 1
    d2 = store.sql.one(delivery, {"m": first_m, "msg": msg2.id})
    assert d2["state"] == "pending" and d2["attempts"] == 0
    rows = {
        x["id"]: (x["status"], x["status_src"]) for x in store.sql.all(text("SELECT * FROM participants"))
    }
    assert rows == {first_part: ("offline", "restart:idle"), second_part: ("offline", "restart")}
    # nobody left a room: both memberships are still active, and the room says nothing
    assert sorted(m.name for m in store.members(r.id)) == ["first", "second"]
    assert [m.kind for m in store.history(r.id)] == ["chat", "chat"]
    assert second_m
    # a second recovery has nothing left to expire, and takes the (offline) sessions offline again
    assert store.recover_on_start() == {
        "batches_expired": 0,
        "deliveries_reverted": 0,
        "participants_offline": 2,
    }


@pytest.mark.postgres
def test_mentions_are_stored_lowercase_json(store_on: Store) -> None:
    r = store_on.create_room("#b", "alice", 60, 6)
    m = store_on.insert_message(
        r.id,
        sender_name="alice",
        sender_kind="human",
        via="web",
        text="x",
        mentions=["Beta", "alpha", "beta"],
    )
    row = store_on.sql.one(text("SELECT mentions FROM messages WHERE id=:id"), {"id": m.id})
    assert json.loads(row[0]) == ["alpha", "beta"]
