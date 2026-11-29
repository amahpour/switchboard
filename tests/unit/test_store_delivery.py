"""store: the delivery engine's rows on both engines (DESIGN.md §8, §4.1, #1027): a batch made, offered,
confirmed and expired, the cursor it moves, handled and in-context items, requeues, the watchdog's reads
and writes, and what a batch says about a question or a call. Every test is marked ``postgres``: it runs
on SQLite always and on Postgres with ``SWITCHBOARD_TEST_POSTGRES_URL`` set (the ``store_on`` fixture).

The participants and memberships these need are written with ``Store.sql`` here, so the tests stand on
the delivery engine's own methods and nothing else."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import FakeClock
from sqlalchemy import text

from switchboard.models import WATCHDOG_DONE
from switchboard.store import NotFound, Store, StoreError

pytestmark = pytest.mark.postgres


def member(store: Store, room_id: int, name: str, *, listen_call: int | None = None) -> int:
    """A participant and its active membership, on either engine; ``listen_call``: listening to that call."""
    with store.sql.tx():
        pid = store.sql.all(
            text(
                "INSERT INTO participants(harness, session_key, status, created_at)"
                " VALUES('test', :key, 'busy', 0) RETURNING id"
            ),
            {"key": f"test:{name}"},
        )[0][0]
        return int(
            store.sql.all(
                text(
                    "INSERT INTO memberships(room_id, participant_id, screen_name, joined_at, join_msg_id,"
                    " listen, listen_call_id) VALUES(:room, :pid, :name, 0, :last, :listen, :call)"
                    " RETURNING id"
                ),
                {
                    "room": room_id,
                    "pid": pid,
                    "name": name,
                    "last": store.last_message_id(room_id),
                    "listen": int(listen_call is not None),
                    "call": listen_call,
                },
            )[0][0]
        )


def membership(store: Store, mid: int) -> Any:
    return store.sql.one(text("SELECT * FROM memberships WHERE id=:id"), {"id": mid})


def human(store: Store, room_id: int, words: str, **kw: Any) -> int:
    msg = store.insert_message(room_id, sender_name="alice", sender_kind="human", via="web", text=words, **kw)
    return msg.id


def agent(store: Store, room_id: int, mid: int, name: str, words: str, **kw: Any) -> int:
    return store.insert_message(
        room_id, sender_name=name, sender_kind="agent", via="mcp", text=words, sender_membership_id=mid, **kw
    ).id


def offer(store: Store, mid: int, *ids: int, inline: int = 1, **kw: Any) -> int:
    kw.setdefault("path", "wait")
    kw.setdefault("kind", "wake")
    return store.create_batch(mid, items=[(i, inline) for i in ids], **kw).id


def delivered(store: Store, mid: int, *ids: int) -> int:
    """Offer ``ids`` to ``mid`` in one batch and confirm it, as a delivered wake does."""
    b = offer(store, mid, *ids)
    store.confirm_batch(b, "test")
    return b


def test_batch_confirm_and_cursor(store_on: Store) -> None:
    """A batch offers only pending deliveries, and confirming it moves the cursor past every delivery that
    is no longer open, never past an open one. Fails if the cursor's CASE (SQLite's two-argument MAX) or
    the first-open read is wrong on an engine."""
    room = store_on.create_room("#build", "alice", 60, 6)
    m = member(store_on, room.id, "alpha")
    ids = [human(store_on, room.id, f"t{i}") for i in range(3)]
    b = offer(store_on, m, ids[1], ids[2], path="read", kind="pull")
    assert store_on.inflight_offer(m)
    with pytest.raises(StoreError):
        offer(store_on, m, ids[1], path="read", kind="pull")  # not pending
    store_on.confirm_batch(b, "test")
    assert not store_on.inflight_offer(m)
    assert membership(store_on, m)["cursor_id"] == 0  # message 0 is still pending
    b0 = offer(store_on, m, ids[0], path="read", kind="pull")
    store_on.confirm_batch(b0, "test")
    assert membership(store_on, m)["cursor_id"] == ids[2]
    assert store_on.confirm_batch(b0, "again") is None  # only offered batches confirm
    assert [i.message_id for i in store_on.batch_items(b)] == ids[1:]


def test_confirm_chatter_is_handled_and_stubs_are_notified(store_on: Store) -> None:
    """Confirming sorts a batch's deliveries by how they were offered: inline chatter handled, an inline
    priority item in context, a text cut to fit pending but in context and notified, a stub pending and
    notified. Fails if one of the four updates touched the wrong rows."""
    room = store_on.create_room("#build", "alice", 60, 6)
    m = member(store_on, room.id, "alpha")
    q = member(store_on, room.id, "beta")
    chat = agent(store_on, room.id, q, "beta", "c")
    ment = agent(store_on, room.id, q, "beta", "@alpha", mentions=["alpha"])
    asked = human(store_on, room.id, "@alpha one", mentions=["alpha"])
    cut = human(store_on, room.id, "@alpha two", mentions=["alpha"])
    b = store_on.create_batch(
        m, path="hook_ctx", kind="priority", items=[(chat, 1), (ment, 0), (asked, 1), (cut, 2)]
    ).id
    store_on.confirm_batch(b, "ack")
    ds = {d["message_id"]: d for d in store_on.deliveries(m)}
    assert ds[chat]["state"] == "handled" and ds[chat]["handled_at"] is not None
    assert ds[ment]["state"] == "pending" and ds[ment]["notified_at"] is not None
    assert ds[ment]["in_context_at"] is None and ds[ment]["batch_id"] is None
    assert ds[asked]["state"] == "in_context" and ds[asked]["in_context_at"] is not None
    assert ds[cut]["state"] == "pending" and ds[cut]["in_context_at"] is not None
    assert ds[cut]["notified_at"] is not None
    assert store_on.delivery_state(m, asked) == "in_context"
    assert store_on.delivery_state(m, 999999) is None
    assert [i.message_id for i in store_on.in_context_items(m)] == [asked]
    assert [i.message_id for i in store_on.reached_items(m)] == [ment, asked, cut]
    assert store_on.get_batch(b).state == "confirmed" and store_on.get_batch(b).evidence == "ack"


def test_an_expired_offer_goes_back_to_pending_and_counts_as_an_attempt(store_on: Store) -> None:
    """A counted wake spends one of the room's budget (ROOM_SPEND_BUDGET) and keeps it spent when the
    offer expires; the deliveries go back to pending with an attempt counted."""
    room = store_on.create_room("#build", "alice", 60, 6)
    m = member(store_on, room.id, "alpha")
    mid = human(store_on, room.id, "x")
    b = offer(store_on, m, mid, counted=True, wake_kind="idle", wake_reason="human")
    assert store_on.get_batch(b).budget_counted is True
    assert store_on.room_by_id(room.id).budget_remaining == 59
    assert store_on.expire_batch(b, "no_ack").state == "expired"
    d = store_on.deliveries(m)[0]
    assert d["state"] == "pending" and d["attempts"] == 1 and d["batch_id"] is None
    assert store_on.room_by_id(room.id).budget_remaining == 59  # a failed wake still used its turn
    assert store_on.expire_batch(b, "again") is None


def test_a_batch_for_a_member_that_left_is_refused(store_on: Store) -> None:
    room = store_on.create_room("#build", "alice", 60, 6)
    m = member(store_on, room.id, "alpha")
    mid = human(store_on, room.id, "x")
    store_on.sql.run(text("UPDATE memberships SET left_at=1 WHERE id=:id"), {"id": m})
    with pytest.raises(NotFound):
        offer(store_on, m, mid)
    with pytest.raises(NotFound):
        offer(store_on, 999999, mid)
    assert store_on.offered_batches() == []


def test_mark_handled_and_unhandled_priority(store_on: Store) -> None:
    """say/pass handles what is in context, and marks a notified @mention stub done for the watchdog."""
    room = store_on.create_room("#build", "alice", 60, 6)
    m = member(store_on, room.id, "alpha")
    mid = human(store_on, room.id, "x")
    stub = human(store_on, room.id, "@alpha", mentions=["alpha"])
    b = store_on.create_batch(m, path="read", kind="pull", items=[(mid, 1), (stub, 0)]).id
    store_on.confirm_batch(b, "t")
    assert store_on.unhandled_priority(m) == 1
    assert store_on.mark_handled(m) == 1
    assert store_on.unhandled_priority(m) == 0
    ds = {d["message_id"]: d for d in store_on.deliveries(m)}
    assert ds[stub]["state"] == "pending" and ds[stub]["reminders"] == WATCHDOG_DONE
    assert [i.message_id for i in store_on.pending_items(m)] == [stub]


def test_handle_items_handles_only_the_named_in_context_ones(store_on: Store) -> None:
    room = store_on.create_room("#build", "alice", 60, 6)
    m = member(store_on, room.id, "alpha")
    a, b = human(store_on, room.id, "a"), human(store_on, room.id, "b")
    delivered(store_on, m, a, b)
    assert store_on.handle_items(m, [b, b, 999999]) == 1
    assert store_on.delivery_state(m, a) == "in_context"
    assert store_on.delivery_state(m, b) == "handled"


def test_requeue_puts_in_context_items_back_and_marks_them_redelivered(store_on: Store) -> None:
    """``redeliver`` sets the once-only re-delivery flag (a bind compared as ``:redeliver=1``, which
    both engines type), and a plain requeue leaves it."""
    room = store_on.create_room("#build", "alice", 60, 6)
    m = member(store_on, room.id, "alpha")
    a, b = human(store_on, room.id, "a"), human(store_on, room.id, "b")
    delivered(store_on, m, a, b)
    assert store_on.requeue(m, []) == 0
    assert store_on.requeue(m, [a]) == 1
    assert store_on.requeue(m, [b], redeliver=True) == 1
    ds = {d["message_id"]: d for d in store_on.deliveries(m)}
    assert ds[a]["state"] == "pending" and ds[a]["redelivered"] == 0 and ds[a]["batch_id"] is None
    assert ds[b]["state"] == "pending" and ds[b]["redelivered"] == 1
    assert store_on.memberships_with_pending() == [m]
    assert {i.redelivered for i in store_on.pending_items(m)} == {False, True}


def test_the_watchdog_finds_requeues_and_finishes_unanswered_mentions(
    store_on: Store, clock: FakeClock
) -> None:
    """watch_items reads an active member's @mentions in context or notified at or before a time (SQLite's
    CROSS JOIN ... INDEXED BY, a plain JOIN on Postgres); watchdog_requeue brings one back with a reminder
    counted; watchdog_done with ``keep_count`` adds WATCHDOG_DONE and marks it redelivered, without it sets
    WATCHDOG_DONE, and either way the watchdog no longer sees it."""
    room = store_on.create_room("#build", "alice", 60, 6)
    m = member(store_on, room.id, "alpha")
    gone = member(store_on, room.id, "beta")
    q1 = human(store_on, room.id, "@alpha @beta one", mentions=["alpha", "beta"])
    q2 = human(store_on, room.id, "@alpha two", mentions=["alpha"])
    human(store_on, room.id, "not a mention")
    delivered(store_on, m, q1, q2, q1 + 2)
    delivered(store_on, gone, q1)
    store_on.sql.run(text("UPDATE memberships SET left_at=1 WHERE id=:id"), {"id": gone})
    at = clock.now()
    assert store_on.watch_items(at - 1) == []
    assert [(i.membership_id, i.message_id) for i in store_on.watch_items(at)] == [(m, q1), (m, q2)]
    assert store_on.watchdog_requeue(m, [q1]) == 1
    item = store_on.pending_items(m)[0]
    assert (item.message_id, item.reminders, item.notified_at) == (q1, 1, None)
    assert [i.message_id for i in store_on.watch_items(at)] == [q2]
    clock.advance(5)
    assert store_on.watchdog_done(m, [q2], keep_count=True) == 1
    assert store_on.watchdog_done(m, [q2], keep_count=False) == 0  # done already
    ds = {d["message_id"]: d for d in store_on.deliveries(m)}
    assert ds[q2]["reminders"] == WATCHDOG_DONE and ds[q2]["redelivered"] == 1
    assert ds[q2]["state"] == "pending" and ds[q2]["notified_at"] == clock.now()
    delivered(store_on, m, q1)
    assert store_on.watchdog_done(m, [q1], keep_count=False) == 1
    ds = {d["message_id"]: d for d in store_on.deliveries(m)}
    assert ds[q1]["reminders"] == WATCHDOG_DONE and ds[q1]["redelivered"] == 0
    assert store_on.watch_items(clock.now() + 1000) == []


def test_last_answer_at_is_the_later_of_a_say_and_a_pass(store_on: Store, clock: FakeClock) -> None:
    room = store_on.create_room("#build", "alice", 60, 6)
    m = member(store_on, room.id, "alpha")
    assert store_on.last_answer_at(m) is None
    agent(store_on, room.id, m, "alpha", "said")
    said = clock.now()
    assert store_on.last_answer_at(m) == said
    clock.advance(10)
    store_on.add_event("pass", room_id=room.id, membership_id=m)
    assert store_on.last_answer_at(m) == clock.now()


def test_question_batch_reads_a_mention_or_a_reply_in_the_last_batch(store_on: Store) -> None:
    """The last batch is a question when it holds an @mention of the member or a reply to the member's own
    message (SQLite's COALESCE of a comparison, now the comparison: false on NULL on both engines)."""
    room = store_on.create_room("#build", "alice", 60, 6)
    m = member(store_on, room.id, "alpha")
    other = member(store_on, room.id, "beta")
    assert store_on.question_batch(m) is None
    delivered(store_on, m, human(store_on, room.id, "chatter"))
    assert store_on.question_batch(m) is None
    b = delivered(store_on, m, human(store_on, room.id, "@alpha?", mentions=["alpha"]))
    assert store_on.question_batch(m) == b
    mine = agent(store_on, room.id, m, "alpha", "my point")
    reply = agent(store_on, room.id, other, "beta", "and?", reply_to=mine)
    b2 = delivered(store_on, m, reply)
    assert store_on.question_batch(m) == b2
    assert store_on.batch_has_message(b2, reply) and not store_on.batch_has_message(b2, mine)
    item = store_on.batch_items(b2)[0]
    assert item.reply_to_me is True
    assert [x.reply_to_me for x in store_on.visible_items_since(m, 0)] == [False, False, True]


def test_listened_call_lines_are_the_last_batchs_lines_of_that_call(
    store_on: Store, clock: FakeClock
) -> None:
    room = store_on.create_room("#build", "alice", 60, 6)
    call = store_on.sql.all(
        text(
            "INSERT INTO meetings(room_id, state, started_at, started_by, platform)"
            " VALUES(:room, 'live', :now, 'alice', 'zoom') RETURNING id"
        ),
        {"room": room.id, "now": clock.now()},
    )[0][0]
    m = member(store_on, room.id, "alpha", listen_call=call)
    deaf = member(store_on, room.id, "beta")
    assert store_on.listened_call_lines(m) is None
    line = store_on.insert_message(
        room.id, sender_name="bob", sender_kind="meeting", via="meeting", text="what now?", meeting_id=call
    ).id
    chat = human(store_on, room.id, "typed")
    b = delivered(store_on, m, line, chat)
    assert store_on.listened_call_lines(m) == (b, ["what now?"])
    delivered(store_on, deaf, line)
    assert store_on.listened_call_lines(deaf) is None


def test_answers_to_and_reached_by_others(store_on: Store) -> None:
    """answers_to reads agent chat after a question from authors it was delivered to; reached_by_others
    reads this member's chat that another current member has in context, with that member's name."""
    room = store_on.create_room("#build", "alice", 60, 6)
    a = member(store_on, room.id, "alpha")
    b = member(store_on, room.id, "beta")
    q = human(store_on, room.id, "@alpha @beta who?", mentions=["alpha", "beta"])
    said = agent(store_on, room.id, a, "alpha", "me", mentions=["beta"])
    answers = store_on.answers_to(room.id, q, b)
    assert [(x.message_id, x.sender, x.mentions) for x in answers] == [(said, "alpha", ("beta",))]
    assert answers[0].seen_at is None
    assert store_on.answers_to(room.id, q, a) == []
    assert store_on.reached_by_others(room.id, a) == []
    delivered(store_on, b, q, said)
    got = store_on.reached_by_others(room.id, a)
    assert [(i.message_id, name) for i, name in got] == [(said, "beta")]


def test_offered_batches_by_member_and_path(store_on: Store, clock: FakeClock) -> None:
    """An IN list of paths is numbered binds, one statement a count; an empty list finds none, as SQLite's
    ``IN ()`` did. Batch times are set once each."""
    room = store_on.create_room("#build", "alice", 60, 6)
    a = member(store_on, room.id, "alpha")
    b = member(store_on, room.id, "beta")
    msg = human(store_on, room.id, "x")
    ba = offer(store_on, a, msg, path="wait")
    bb = offer(store_on, b, msg, path="hook_ctx", kind="priority", peer_boundary=4)
    assert membership(store_on, b)["peer_batch_boundary"] == 4
    assert [x.id for x in store_on.offered_batches()] == [ba, bb]
    assert [x.id for x in store_on.offered_batches(a)] == [ba]
    assert [x.id for x in store_on.offered_batches(paths=["hook_ctx", "read"])] == [bb]
    assert [x.id for x in store_on.offered_batches(b, paths=["wait"])] == []
    assert store_on.offered_batches(paths=[]) == []
    store_on.mark_peer_batch(b, 2)  # never backwards
    assert membership(store_on, b)["peer_batch_boundary"] == 4
    store_on.mark_peer_batch(b, 7)
    assert membership(store_on, b)["peer_batch_boundary"] == 7
    store_on.mark_posted(ba)
    store_on.mark_posted(ba, clock.now() + 50)  # once
    store_on.set_batch_times(ba, turn_start_at=1.5, first_action_at=2.5)
    store_on.set_batch_times(ba, turn_start_at=9.0)
    got = store_on.get_batch(ba)
    assert (got.posted_at, got.turn_start_at, got.first_action_at) == (clock.now(), 1.5, 2.5)
    with pytest.raises(ValueError):
        store_on.set_batch_times(ba, bogus=1.0)
    assert store_on.get_batch(999999) is None
