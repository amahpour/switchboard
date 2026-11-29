"""The reads behind ``switchboard report`` (DESIGN.md §12.5, §12.6), on both engines (#1027): each returns
the rows of the room and window asked about, by name and by position, and never a message's text.
``test_report.py`` checks the report built from them on SQLite, a schema v1 database included."""

from __future__ import annotations

import json

import pytest
import store_rows
from conftest import FakeClock
from sqlalchemy import text

from switchboard.store import Store

pytestmark = pytest.mark.postgres

DELIVERY = text(
    "UPDATE deliveries SET state=:state, batch_id=:batch, notified_at=:at"
    " WHERE membership_id=:membership AND message_id=:message"
)


def test_the_reports_reads_are_the_rooms_rows_in_its_window(store_on: Store, clock: FakeClock) -> None:
    """One room, two agents (one left before the window, one remote), messages either side of the
    window's start, a batch, an offer, deliveries in every state, and events in and out of the room.
    Fails if another room's row, a row before ``since``, a member who left before it, or a closed
    delivery comes back, if a message's text is read, or if the host column is missed on either
    engine."""
    store = store_on
    clock.advance(1000)
    room = store.create_room("#build", "alice", 60, 0)
    other = store.create_room("#other", "alice", 60, 0)
    gone = store_rows.member(store, room.id, "gone-1")
    clock.advance(10)
    store_rows.leave(store, gone)
    clock.advance(10)
    since = clock.now()
    early = store.insert_message(room.id, sender_name="alice", sender_kind="human", via="web", text="early")
    cx = store_rows.member(store, room.id, "cx-pi", "codex", host="fpga-pi")
    store_rows.member(store, other.id, "elsewhere")
    pid = int(store.sql.one(text("SELECT participant_id FROM memberships WHERE id=:id"), {"id": cx})[0])
    clock.advance(1)
    asked = store.insert_message(
        room.id, sender_name="alice", sender_kind="human", via="web", text="héllo @cx-pi"
    )
    said = store.insert_message(room.id, sender_name="alice", sender_kind="human", via="web", text="ok")
    store.insert_message(other.id, sender_name="alice", sender_kind="human", via="web", text="not this room")
    b = store_rows.batch(store, cx)
    with store.sql.tx():
        store.sql.run(
            DELIVERY,
            {"state": "offered", "batch": b, "at": clock.now(), "membership": cx, "message": asked.id},
        )
        store.sql.run(
            DELIVERY, {"state": "handled", "batch": None, "at": None, "membership": cx, "message": said.id}
        )
    store.add_event("offer", room_id=room.id, membership_id=cx, data={"batch": b, "ids": [asked.id]})
    store.add_event("join", room_id=room.id, membership_id=cx, participant_id=pid, data={"tier": "B"})
    store.add_event("tier", participant_id=pid, data={"tier": "A"})
    store.add_event("turn_start", participant_id=pid, data={})
    store.add_event("turn_start", room_id=other.id, participant_id=pid, data={})

    members = store.report_members(room.id, since)
    assert [(r["mid"], r["screen_name"], r["harness"], r["host"]) for r in members] == [
        (cx, "cx-pi", "codex", "fpga-pi")
    ]
    assert members[0]["pid"] == pid and members[0]["left_at"] is None
    assert [r["mid"] for r in store.report_members(room.id, 0.0)] == [gone, cx]

    msgs = {r["id"]: r for r in store.report_messages(room.id, since)}
    assert sorted(msgs) == [early.id, asked.id, said.id]
    assert msgs[asked.id]["chars"] == len("héllo @cx-pi")  # characters, never the text itself
    assert "text" not in msgs[asked.id].keys()
    assert store.report_messages(room.id, clock.now() + 1) == []

    prio = {(r["membership_id"], r["message_id"]) for r in store.report_delivery_priorities(room.id)}
    assert {(cx, asked.id), (cx, said.id)} <= prio
    assert [tuple(r) for r in store.report_delivery_batches(room.id)] == [(b, asked.id)]
    assert [(r["membership_id"], r["state"]) for r in store.report_open_deliveries(room.id)] == [
        (cx, "offered")
    ]
    assert [r["id"] for r in store.report_batches(room.id, since)] == [b]
    assert store.report_batches(room.id, clock.now() + 1) == []
    assert [json.loads(r["data"])["ids"] for r in store.report_offer_events(room.id, since)] == [[asked.id]]

    assert [r["data"] for r in store.report_tier_events([pid])] == ['{"tier": "B"}', '{"tier": "A"}']
    assert [r["kind"] for r in store.report_participant_events([pid, pid + 99])] == ["tier", "turn_start"]
    assert store.report_tier_events([]) == [] and store.report_participant_events([]) == []
    kinds = [r["kind"] for r in store.report_room_events(room.id)]
    assert "offer" in kinds and "join" in kinds and "turn_start" not in kinds
