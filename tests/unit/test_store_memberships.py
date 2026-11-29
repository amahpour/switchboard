"""The store's agents on both engines (#1027, DESIGN.md §4.1): participants and memberships, claims, the
room's coordinator, listening to a call, a member's detail (the Inspector, §29), pins (§48), the home
page's reads (§55). Each test is marked ``postgres``, so it runs on SQLite
and, with ``SWITCHBOARD_TEST_POSTGRES_URL`` set, on Postgres, where an unported statement fails by name."""

from __future__ import annotations

import pytest
from conftest import FakeClock
from sqlalchemy import text

from switchboard.store import Conflict, Store, StoreError

pytestmark = pytest.mark.postgres


def agent(store: Store, room_id: int, name: str, *, status: str = "idle", host: str = ""):
    """A session in a room, through the store's own join path."""
    key = f"test@{host}:{name}" if host else f"test:{name}"
    p = store.upsert_participant("test", key, status=status, host=host)
    return p, store.create_membership(room_id, p.id, name)


def say(store: Store, room_id: int, who: str, words: str, **kw):
    kind = kw.pop("sender_kind", "human")
    return store.insert_message(room_id, sender_name=who, sender_kind=kind, via="web", text=words, **kw)


def test_a_participant_is_made_found_updated_and_ended(store_on: Store, clock: FakeClock) -> None:
    """``upsert_participant`` makes a row with only the fields given (a flag stored as its 0 or 1), finds
    it again by its key, refreshes it and brings an ended one back; ``set_status`` moves the boundary only
    when asked. Fails if the dynamic insert or update binds a field wrongly, a flag can't be stored on
    Postgres, or ending a session leaves a membership."""
    room = store_on.create_room("#b", "alice", 60, 6)
    p = store_on.upsert_participant("test", "test:a", status="busy", gen_tainted=True, tier="t1")
    assert (p.status, p.tier, p.created_at, p.last_seen) == ("busy", "t1", clock.now(), clock.now())
    assert store_on.find_participant("test", "test:a").id == p.id
    assert store_on.find_participant("test", "test:zz") is None
    clock.advance(5)
    q = store_on.update_participant(p.id, status_line="compiling", away=False)
    assert (q.status_line, q.last_seen) == ("compiling", p.last_seen)
    before, after = store_on.set_status(p.id, "idle", "hook", bump_boundary=True)
    assert (before.status, after.status, after.boundary_seq - before.boundary_seq) == ("busy", "idle", 1)
    store_on.bump_boundary(p.id)
    assert store_on.get_participant(p.id).boundary_seq == after.boundary_seq + 1
    m = store_on.create_membership(room.id, p.id, "alpha")
    assert [x.id for x in store_on.joined_participants()] == [p.id]
    assert [x.id for x in store_on.end_participant(p.id)] == [m.id]
    gone = store_on.get_participant(p.id)
    assert (gone.status, gone.status_src, gone.ended_at) == ("offline", "session_end", clock.now())
    assert store_on.active_participants() == [] and store_on.joined_participants() == []
    again = store_on.upsert_participant("test", "test:a", status="busy")
    assert again.id == p.id and again.ended_at is None and again.last_seen == clock.now()
    with pytest.raises(ValueError):
        store_on.upsert_participant("test", "test:b", bogus=1)
    with pytest.raises(ValueError):
        store_on.update_participant(p.id, host="elsewhere")


def test_memberships_are_read_by_room_name_and_participant(store_on: Store, clock: FakeClock) -> None:
    """Every read of a membership, active or ended, and the name rules a join code leans on (#304): a name
    held since a moment, its last holder, and a kick that is remembered. Fails if a read loses a row, a name
    compares with case on Postgres, or ``kicked`` can go back down."""
    room = store_on.create_room("#b", "alice", 60, 6)
    say(store_on, room.id, "alice", "before")
    p, m = agent(store_on, room.id, "alpha")
    q, n = agent(store_on, room.id, "beta")
    assert m.join_msg_id == store_on.last_message_id(room.id) and n.quiet is False
    assert store_on.get_membership(m.id).screen_name == "alpha"
    assert store_on.active_membership(room.id, p.id).id == m.id
    assert store_on.active_membership_by_name(room.id, "ALPHA").id == m.id
    assert [x.id for x in store_on.participant_memberships(p.id)] == [m.id]
    assert [x.id for x in store_on.room_memberships(room.id)] == [m.id, n.id]
    assert [x.id for x in store_on.all_active_memberships()] == [m.id, n.id]
    assert store_on.active_names(room.id) == ["alpha", "beta"] and store_on.count_active_members() == 2
    store_on.set_join_code(m.id, "c" * 64)
    assert store_on.get_membership(m.id).join_code_hash == "c" * 64
    store_on.mark_rules_seen(m.id, 3)
    store_on.mark_rules_seen(m.id, 2)  # never back
    assert store_on.get_membership(m.id).rules_seen == 3
    since = clock.now() - 60
    assert store_on.name_used_by_other(room.id, "Alpha", q.id, since)
    assert store_on.last_holder_of(room.id, "alpha", q.id, since).id == m.id
    clock.advance(10)
    store_on.end_membership(m.id, "kick", kicked=True)
    store_on.end_membership(m.id, "leave")  # ended already: the kick stays
    ended = store_on.get_membership(m.id)
    assert (ended.left_at, ended.left_reason, ended.kicked) == (clock.now(), "kick", True)
    assert store_on.was_kicked(room.id, p.id) and not store_on.was_kicked(room.id, q.id)
    assert store_on.last_ended_membership(p.id).id == m.id and store_on.last_ended_membership(q.id) is None
    assert store_on.active_membership(room.id, p.id) is None
    assert store_on.room_agent_names_ever(room.id) == {"alpha", "beta"}
    assert not store_on.name_used_by_other(room.id, "alpha", q.id, clock.now() + 1)
    assert store_on.last_holder_of(room.id, "alpha", q.id, clock.now() + 1) is None


def test_members_queue_hold_quiet_and_end(store_on: Store, clock: FakeClock) -> None:
    """The Members pane's row: queued and in-flight counts, held, quiet, the later of two signs of life,
    and ending a membership revokes what was queued for it. Fails if a flag reads wrongly on Postgres or the
    two-argument MAX of heard_at was lost in its CASE."""
    room = store_on.create_room("#b", "alice", 60, 6)
    p, m = agent(store_on, room.id, "alpha")
    store_on.update_participant(p.id, last_seen=100.0, last_say_at=250.0)
    say(store_on, room.id, "alice", "x")
    [row] = store_on.members(room.id)
    assert (row.queued, row.inflight, row.held, row.quiet, row.heard_at) == (1, 0, False, False, 250.0)
    store_on.update_participant(p.id, last_seen=300.0)
    store_on.set_held(m.id, True)
    store_on.set_quiet(m.id, True)
    [row] = store_on.members(room.id)
    assert (row.held, row.quiet, row.heard_at) == (True, True, 300.0)
    assert store_on.get_membership(m.id).held_at == clock.now()
    store_on.set_held(m.id, False)
    assert store_on.get_membership(m.id).held_at is None
    assert store_on.find_member(room.id, "ALPHA").membership_id == m.id
    assert store_on.membership_delivery_counts(m.id) == {"pending": 1}
    store_on.end_membership(m.id, "leave")
    assert store_on.members(room.id) == [] and store_on.membership_delivery_counts(m.id) == {"revoked": 1}


def test_a_claim_is_acquired_renewed_refused_elsewhere_and_released(
    store_on: Store, clock: FakeClock
) -> None:
    """``move_claim`` in one transaction: acquired, renewed with its note kept, refused to another session in
    another room (#817), released, and an ended member's claim never blocks. Fails if a statement of the
    decision's three writes or the cleanup is lost on either engine."""
    a = store_on.create_room("#a", "alice", 60, 6)
    b = store_on.create_room("#b", "alice", 60, 6)
    _, m = agent(store_on, a.id, "alpha", host="lab-pi")
    q, n = agent(store_on, b.id, "beta")
    got = store_on.move_claim(a.id, m.id, "Build", 60, "first")
    assert (got.action, got.expires_at) == ("acquired", clock.now() + 60)
    clock.advance(10)
    assert store_on.move_claim(a.id, m.id, "build", 60).action == "renewed"
    [c] = store_on.claims_for_room(a.id)
    assert (c.key, c.note, c.expires_at) == ("Build", "first", clock.now() + 60)
    [far] = store_on.claims_elsewhere(b.id, q.id, "build", clock.now())
    assert (far.room_id, far.host, far.holder) == (a.id, "lab-pi", "alpha")
    refused = store_on.move_claim(b.id, n.id, "BUILD", 60)
    assert (refused.action, refused.room_id) == ("held", a.id)
    assert store_on.move_claim(a.id, m.id, "build", 0).action == "released"
    assert store_on.claims_for_room(a.id) == []
    store_on.move_claim(a.id, m.id, "build", 60)
    store_on.end_membership(m.id, "leave")
    assert store_on.move_claim(b.id, n.id, "build", 60).action == "acquired"


def test_the_coordinator_is_named_moved_and_goes_with_its_membership(
    store_on: Store, clock: FakeClock
) -> None:
    """One coordinator a room (§50.2): naming another replaces the first, a resumed join's new membership
    takes the role, an ending a resume can take back keeps it, any other ending removes it. Fails if the role
    outlives its member or a resumed join loses it."""
    room = store_on.create_room("#b", "alice", 60, 6)
    p, m = agent(store_on, room.id, "alpha")
    _, n = agent(store_on, room.id, "beta")
    with pytest.raises(StoreError):
        store_on.set_coordinator(room.id, 999, ["pause"], "alice", None)
    store_on.set_coordinator(room.id, m.id, ["pause", "kick"], "alice", None)
    got = store_on.coordinator(room.id)
    assert (got.name, got.actions, got.named_at, got.named_by_person) == (
        "alpha",
        ("pause", "kick"),
        clock.now(),
        None,
    )
    assert store_on.members(room.id)[0].coordinator == ("pause", "kick")
    assert store_on.coordinator_of(m.id).membership_id == m.id and store_on.coordinator_of(n.id) is None
    store_on.end_membership(m.id, "resumed")  # kept for the join that resumes it
    assert store_on.coordinator(room.id) is None
    again = store_on.create_membership(room.id, p.id, "alpha", takes_role_of=m.id)
    assert store_on.coordinator(room.id).membership_id == again.id
    store_on.set_coordinator(room.id, n.id, ["pause"], "alice", 0)
    assert store_on.coordinator(room.id).name == "beta" and store_on.coordinator_of(again.id) is None
    store_on.add_event("coordinator_command", room_id=room.id, membership_id=n.id, data={})
    assert store_on.coordinator_uses(n.id, clock.now() - 1) == [clock.now()]
    assert store_on.clear_coordinator(room.id) and not store_on.clear_coordinator(room.id)
    store_on.set_coordinator(room.id, n.id, ["pause"], "alice", None)
    store_on.end_membership(n.id, "kick", kicked=True)
    assert store_on.coordinator(room.id) is None


def test_listening_to_a_call_keeps_its_cap_across_rejoins(store_on: Store) -> None:
    """``set_listen`` starts a new membership from what an earlier one of the same name spent on the call,
    refuses a call that ended or one whose cap is spent, and ``count_listen_wake`` stops listening at the
    cap; ending the call turns listening off (§52.1, §52.3). Fails if ``IS`` on the call (NULL before the
    first) lost its meaning on Postgres, which spells it ``IS NOT DISTINCT FROM``."""
    room = store_on.create_room("#b", "alice", 60, 6)
    p, m = agent(store_on, room.id, "alpha")
    call = store_on.insert_meeting(room.id, started_by="alice", platform="zoom")
    assert store_on.set_listen(m.id, True, call.id, limit=3)
    assert not store_on.count_listen_wake(m.id, 3)
    assert not store_on.count_listen_wake(m.id, 3)
    store_on.end_membership(m.id, "leave")
    m2 = store_on.create_membership(room.id, p.id, "alpha")
    assert store_on.set_listen(m2.id, True, call.id, limit=3)
    assert store_on.get_membership(m2.id).listen_wakes == 2  # carried over, not reset
    assert store_on.count_listen_wake(m2.id, 3)  # the third reaches the cap
    assert not store_on.get_membership(m2.id).listen
    assert not store_on.set_listen(m2.id, True, call.id, limit=3)  # spent
    assert store_on.set_listen(m2.id, False, call.id, limit=3)  # off is always allowed
    store_on.end_meeting(call.id, "left https://example.com/j/1?pwd=secret")
    ended = store_on.meeting_by_id(call.id)
    assert ended.state == "ended" and "example.com" not in (ended.error or "") and "secret" not in ended.error
    assert not store_on.set_listen(m2.id, True, call.id)


def test_a_members_detail_reads_its_times_queue_timeline_and_offers(
    store_on: Store, clock: FakeClock
) -> None:
    """The Inspector's reads (§29): the clock facts with the newest pass, the pending queue, the timeline of
    delivery events and its own lines (in time order, ids only), who an offer's messages came from, and the
    expiry reasons. Fails if a UNION's types or an IN list of numbered binds break on either engine."""
    room = store_on.create_room("#b", "alice", 60, 6)
    p, m = agent(store_on, room.id, "alpha")
    one = say(store_on, room.id, "alice", "one")
    clock.advance(1)
    two = say(store_on, room.id, "bob", "two", sender_host="lab-pi")
    assert store_on.pending_deliveries(m.id) == [(one.id, 2), (two.id, 2)]  # a person's line
    assert store_on.pending_deliveries(m.id, limit=1) == [(one.id, 2)]
    assert store_on.offer_senders(m.id, [two.id, one.id, 999]) == [(2, "alice", None), (2, "bob", "lab-pi")]
    assert store_on.offer_senders(m.id, []) == []
    clock.advance(1)
    store_on.add_event("offer", room_id=room.id, membership_id=m.id, data={"batch": 7})
    store_on.add_event("login", room_id=room.id, membership_id=m.id, data={})  # not a timeline kind
    clock.advance(1)
    mine = store_on.insert_message(
        room.id, sender_name="alpha", sender_kind="agent", via="mcp", text="done", sender_membership_id=m.id
    )
    clock.advance(1)
    store_on.add_event("pass", room_id=room.id, membership_id=m.id, data={})
    line = store_on.member_timeline(m.id, 0.0)
    assert [(e["kind"], e["data"], e["id"]) for e in line] == [
        ("offer", {"batch": 7}, None),
        ("said", {}, mine.id),
        ("pass", {}, None),
    ]
    assert [e["kind"] for e in store_on.member_timeline(m.id, 0.0, limit=1)] == ["pass"]
    times = store_on.member_times(m.id)
    assert (times["joined_at"], times["last_pass_at"]) == (m.joined_at, clock.now())
    assert store_on.member_times(999) is None
    with store_on.sql.tx():
        for reason in ("lost", "lost", None):
            store_on.sql.run(
                text(
                    "INSERT INTO batches(membership_id, path, kind, state, created_at, expire_reason)"
                    " VALUES(:m, 'read', 'pull', 'expired', 0, :reason)"
                ),
                {"m": m.id, "reason": reason},
            )
    assert store_on.batch_expiry_counts(m.id) == {"lost": 2, "?": 1}


def test_pins_are_capped_and_kept_in_message_order(store_on: Store) -> None:
    """A room's pins (§48): in the order said, a second pin of one message is no-op, the cap refuses one more,
    and a removal says whether there was one. Fails if the count and the insert drift apart."""
    room = store_on.create_room("#b", "alice", 60, 6)
    a, b, c = (say(store_on, room.id, "alice", w) for w in ("a", "b", "c"))
    assert store_on.pin_add(room.id, b.id, "alice") and store_on.pin_add(room.id, a.id, "bob")
    assert not store_on.pin_add(room.id, a.id, "bob")
    with pytest.raises(Conflict):
        store_on.pin_add(room.id, c.id, "alice", limit=2)
    assert [(p.message.id, p.pinned_by) for p in store_on.pins(room.id)] == [(a.id, "bob"), (b.id, "alice")]
    assert store_on.pin_remove(room.id, a.id) and not store_on.pin_remove(room.id, a.id)


def test_the_home_page_reads_questions_done_lines_and_who_is_live(store_on: Store, clock: FakeClock) -> None:
    """``home_lines`` finds what names a person after their own last line, and each agent's latest line that
    doesn't; ``live_agents`` and ``agent_sessions`` read every room at once; seen marks and snoozes are
    kept by person (§55). Fails if the strpos spelling, the to_me flag in the UNION or a read breaks on
    Postgres."""
    room = store_on.create_room("#b", "alice", 60, 6)
    p, m = agent(store_on, room.id, "alpha", status="busy")
    _, n = agent(store_on, room.id, "beta")
    say(store_on, room.id, "alice", "start")
    ask = say(store_on, room.id, "alpha", "@alice ok?", sender_kind="agent", mentions=["alice"])
    reply = say(store_on, room.id, "beta", "re", sender_kind="agent", reply_to=ask.id - 1)
    done = say(store_on, room.id, "beta", "finished", sender_kind="agent")
    say(store_on, room.id, "beta", "BOARD: line", sender_kind="agent")
    questions, finished = store_on.home_lines(room.id, "Alice", 0.0, 0.0, 50, "BOARD:")
    assert [(q.id, to_me) for q, to_me in questions] == [(ask.id, False), (reply.id, True)]
    assert {d.id for d in finished} == {done.id}
    assert store_on.home_lines(room.id, "alice", 0.0, 0.0, 50, "BOARD:", seen_id=reply.id)[0] == []
    store_on.move_claim(room.id, n.id, "deploy", 60)
    members, claim_rows, counts = store_on.live_agents(clock.now())
    assert [r["screen_name"] for r in members] == ["alpha", "beta"] and counts == {room.id: 2}
    assert [(r["key"], r["membership_id"]) for r in claim_rows] == [("deploy", n.id)]
    assert [r["screen_name"] for r in store_on.agent_sessions()] == ["alpha", "beta"]
    assert store_on.home_seen_marks(7) == {}
    store_on.home_mark_seen(7, room.id, ask.id)
    assert store_on.home_seen_marks(7) == {room.id: ask.id}
    store_on.home_snooze(7, room.id, 3, 10.0)
    store_on.home_snooze(7, room.id, 3, 20.0)  # pressed again: moved forward
    assert store_on.home_snoozes(7) == {(room.id, 3): 20.0} and store_on.home_snoozes(8) == {}
    assert store_on.recent_chat_senders(room.id, 2) == ["agent", "agent"]


def test_calls_open_end_and_count_their_lines(store_on: Store, clock: FakeClock) -> None:
    """A room's calls (§52): one open at a time (the second refused by its unique index, on either engine's
    error), the open ones found, the ended ones since a moment, and who a call's lines woke. Fails if the
    unique violation isn't one ``Conflict`` catches on Postgres."""
    room = store_on.create_room("#b", "alice", 60, 6)
    call = store_on.insert_meeting(room.id, started_by="  ", platform="zoom")
    assert call.started_by == "someone"
    with pytest.raises(Conflict):
        store_on.insert_meeting(room.id, started_by="bob", platform="zoom")
    assert store_on.open_meeting(room.id).id == call.id and [x.id for x in store_on.open_meetings()] == [
        call.id
    ]
    kw = {"sender_name": "bob", "sender_kind": "meeting", "via": "meeting", "meeting_id": call.id}
    store_on.insert_message(room.id, text="@alpha hi", mentions=["alpha"], **kw)
    store_on.insert_message(room.id, text="@alpha @beta", mentions=["alpha", "beta"], **kw)
    assert store_on.meeting_lines(call.id) == (2, ["alpha", "beta"])
    clock.advance(5)
    store_on.end_meeting(call.id, None)
    store_on.end_meeting(call.id, "again")  # a second end is a no-op
    assert store_on.meeting_by_id(call.id).error is None and store_on.open_meeting(room.id) is None
    assert [x.id for x in store_on.meetings_ended_since(clock.now())] == [call.id]
    assert store_on.meetings_ended_since(clock.now() + 1) == []
    assert store_on.meeting_by_id(999) is None


def test_a_mentions_text_is_read_as_json(store_on: Store) -> None:
    """``meeting_lines`` reads the mentions column as JSON text written by ``insert_message``; one that isn't
    JSON wakes nobody. Fails if the column came back as anything but text."""
    room = store_on.create_room("#b", "alice", 60, 6)
    call = store_on.insert_meeting(room.id, started_by="bob", platform="zoom")
    line = store_on.insert_message(
        room.id, sender_name="bob", sender_kind="meeting", via="meeting", text="x", meeting_id=call.id
    )
    with store_on.sql.tx():
        store_on.sql.run(
            text("UPDATE messages SET mentions=:m WHERE id=:id"), {"m": "not json", "id": line.id}
        )
    assert store_on.meeting_lines(call.id) == (1, [])
