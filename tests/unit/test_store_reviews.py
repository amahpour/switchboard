"""A room's review boards in the store (DESIGN.md §37, §4.1), on both engines (#1027): the board's
events found by the board their JSON names, a closed board opened again, held fix lines, picks and
abstentions, a card's text edited, and a board's lines still open. Every test runs on SQLite and on
Postgres (``store_on``), so a statement that reads JSON, or builds its columns from a call, fails on the
engine it is wrong for."""

from __future__ import annotations

import pytest
import store_rows
from conftest import FakeClock
from sqlalchemy import text

from switchboard.store import Store

pytestmark = pytest.mark.postgres

PR = "https://github.com/example/shop/pull/7"
RAW_EVENT = text("INSERT INTO events(ts, room_id, kind, data) VALUES(:ts, :room, :kind, :data)")


def raw_event(store: Store, room_id: int, kind: str, data: str) -> None:
    """An event whose ``data`` is whatever text it is given: an old or a damaged row is not JSON."""
    with store.sql.tx():
        store.sql.run(RAW_EVENT, {"ts": store.clock.now(), "room": room_id, "kind": kind, "data": data})


def test_a_boards_events_are_the_ones_naming_it_and_a_row_that_is_not_json_is_skipped(
    store_on: Store, clock: FakeClock
) -> None:
    """``review_events`` reads ``data.board`` from each row's JSON. Fails if another board's or another
    room's event is read as this board's, if an event older than ``since`` is, or if a row that is not
    JSON (or names its board as text) makes Postgres's cast raise instead of being passed over."""
    store = store_on
    room = store.create_room("#build", "alice", 60, 0)
    other = store.create_room("#other", "alice", 60, 0)
    board = store.open_review(room.id, PR, "", "codex-1")["id"]
    elsewhere = store.open_review(other.id, PR, "", "codex-1")["id"]
    store.add_event("review", room_id=room.id, data={"board": board, "item": "F1", "to": "raised"})
    clock.advance(10)
    since = clock.now()
    raw_event(store, room.id, "review", "not json")
    raw_event(store, room.id, "review", '{"board": "%d"}' % board)  # a board as text names no board
    raw_event(store, room.id, "review", "[1, 2]")
    mine = store.add_event("review", room_id=room.id, data={"board": board, "item": "F2", "to": "raised"})
    store.add_event("review", room_id=room.id, data={"board": board + 1000, "item": "F3"})
    store.add_event("review", room_id=other.id, data={"board": elsewhere, "item": "F1"})
    store.add_event("review_line", room_id=room.id, data={"board": board, "msg": 1, "items": []})
    assert [e.id for e in store.review_events(room.id, board, since)] == [mine]
    assert [e.data["item"] for e in store.review_events(room.id, board, 0.0)] == ["F1", "F2"]


def test_a_closed_board_opens_again_with_who_opened_it(store_on: Store, clock: FakeClock) -> None:
    """``reopen_review`` forgets who closed it and records who opened it again; ``set_review`` takes only
    the board's own columns. Fails if a closed board stays closed, or an unknown field is written."""
    store = store_on
    room = store.create_room("#build", "alice", 60, 0)
    board = store.open_review(room.id, PR, "aaa1111", "codex-1")
    assert board["opened_by"] == "codex-1" and board["head"] == "aaa1111" and board["closed_at"] is None
    store.set_review(board["id"], closed_at=5.0, closed_by="claude-1", pr_state="merged")
    assert store.open_reviews(room.id) == []
    clock.advance(30)
    store.reopen_review(board["id"], "grok-1")
    got = store.review_for_url(room.id, PR)
    assert got is not None
    assert (got["closed_at"], got["closed_by"], got["reopened_by"]) == (None, "", "grok-1")
    assert got["reopened_at"] == clock.now() and got["pr_state"] == "merged"
    with pytest.raises(ValueError, match="unknown review fields"):
        store.set_review(board["id"], room_id=2)
    with pytest.raises(ValueError, match="unknown review fields"):
        store.set_review(board["id"])


def test_held_fix_lines_are_found_on_any_board_that_holds_them(store_on: Store) -> None:
    """A board's held fix lines (#984) are text on its row, and the tick reads every board holding some.
    Fails if a board with none is listed, or clearing them leaves it listed."""
    store = store_on
    room = store.create_room("#build", "alice", 60, 0)
    a = store.open_review(room.id, PR, "", "codex-1")["id"]
    b = store.open_review(room.id, PR.replace("/7", "/8"), "", "codex-1")["id"]
    assert store.held_fixes(a) == "" and store.held_fixes(9999) == ""
    store.set_held_fixes(b, '[{"item": "F1"}]')
    store.set_held_fixes(a, '[{"item": "F2"}]')
    assert [r["id"] for r in store.reviews_holding()] == [a, b]
    assert store.held_fixes(b) == '[{"item": "F1"}]'
    store.set_held_fixes(a, "")
    assert [r["id"] for r in store.reviews_holding()] == [b]


def test_picks_and_abstentions_are_each_agents_latest_option_move(store_on: Store, clock: FakeClock) -> None:
    """A pick is a row and an abstention an event (#785); an agent's later move wins. Fails if a cleared
    pick stays, a later concur doesn't drop an abstention, or another board's event counts."""
    store = store_on
    room = store.create_room("#build", "alice", 60, 0)
    board = store.open_review(room.id, PR, "", "codex-1")["id"]
    other = store.open_review(room.id, PR.replace("/7", "/8"), "", "codex-1")["id"]
    q = store.add_review_item(
        board, "question", "open", title="tax", raised_by="codex-1", options=("before", "after"), recommend=0
    )
    assert q.label == "Q1" and q.options == ("before", "after") and q.recommend == 0
    store.set_review_pick(q.id, "claude-1", 1)
    clock.advance(1)
    store.set_review_pick(q.id, "grok-1", 0)
    clock.advance(1)
    store.set_review_pick(q.id, "claude-1", 0)  # a second pick replaces the first
    got = store.review_item(board, "question", 1)
    assert got is not None and got.picks == (("grok-1", 0), ("claude-1", 0))
    store.clear_review_pick(q.id, "grok-1")
    store.add_event(
        "review", room_id=room.id, data={"board": board, "item": "Q1", "to": "abstained", "by": "grok-1"}
    )
    store.add_event(
        "review", room_id=room.id, data={"board": board, "item": "Q1", "to": "abstained", "by": "cx"}
    )
    store.add_event(
        "review", room_id=room.id, data={"board": other, "item": "Q1", "to": "abstained", "by": "dv"}
    )
    store.add_event(
        "review", room_id=room.id, data={"board": board, "item": "Q1", "to": "picked", "by": "cx"}
    )
    got = store.review_item(board, "question", 1)
    assert got is not None and got.picks == (("claude-1", 0),) and got.abstentions == ("grok-1",)
    assert [i.abstentions for i in store.review_items(board)] == [("grok-1",)]


def test_a_cards_text_is_edited_and_moved_through_the_columns_it_names(
    store_on: Store, clock: FakeClock
) -> None:
    """``edit_review_item`` and ``move_review_item`` build their statement from the columns they're given,
    from an allowlist. Fails if an edit moves the card, a move to fixed keeps the outdated head, or an
    unknown column is accepted."""
    store = store_on
    room = store.create_room("#build", "alice", 60, 0)
    board = store.open_review(room.id, PR, "aaa", "codex-1")["id"]
    f = store.add_review_item(
        board, "finding", "raised", title="off by one", file="a.py", raised_by="codex-1"
    )
    g = store.add_review_item(board, "finding", "raised", title="second", raised_by="codex-1")
    assert (f.n, g.n, f.label) == (1, 2, "F1")
    clock.advance(5)
    store.edit_review_item(f.id, title="off by two", lines="3-4")
    got = store.review_item(board, "finding", 1)
    assert got is not None
    assert (got.title, got.lines, got.file, got.state, got.updated_at) == (
        "off by two",
        "3-4",
        "a.py",
        "raised",
        clock.now(),
    )
    store.move_review_head(board, "bbb", [f.id, g.id])
    store.move_review_item(f.id, "conceded", owner="claude-1")
    assert store.review_item(board, "finding", 1).outdated_head == "bbb"  # type: ignore[union-attr]
    store.move_review_item(f.id, "fixed", commit_sha="ccc1234", proof="test_x")
    got = store.review_item(board, "finding", 1)
    assert got is not None and (got.state, got.owner, got.commit, got.outdated_head) == (
        "fixed",
        "claude-1",
        "ccc1234",
        "",
    )
    assert store.review_item(board, "finding", 2).outdated_head == "bbb"  # type: ignore[union-attr]
    for bad in ({"state": "x"}, {}):
        with pytest.raises(ValueError, match="unknown review item fields"):
            store.edit_review_item(f.id, **bad)
    with pytest.raises(ValueError, match="unknown review item fields"):
        store.move_review_item(f.id, "fixed", title="x")
    with pytest.raises(ValueError, match="unknown review item fields"):
        store.add_review_item(board, "finding", "raised", owner="x")


def test_a_boards_open_lines_skip_a_row_that_is_not_json_and_a_member_who_left(store_on: Store) -> None:
    """``review_lines_open`` reads the board's ``review_line`` events by their JSON and the open deliveries
    of the room's current members. Fails if a row that isn't JSON raises on Postgres, another board's
    line is listed, or a member who left still holds a line."""
    store = store_on
    room = store.create_room("#build", "alice", 60, 0)
    m = {n: store_rows.member(store, room.id, n, "test") for n in ("codex-1", "claude-1", "grok-1")}
    board = store.open_review(room.id, PR, "", "codex-1")["id"]
    msg = store.insert_message(
        room.id, sender_name="codex-1", sender_kind="agent", via="mcp", text="F1 raised",
        sender_membership_id=m["codex-1"], mentions=["claude-1", "grok-1"], addressed_only=True,
    )  # fmt: skip
    raw_event(store, room.id, "review_line", "not json")
    store.add_event(
        "review_line",
        room_id=room.id,
        data={"board": board, "msg": msg.id, "items": ["F1"], "states": ["raised"]},
    )
    store.add_event("review_line", room_id=room.id, data={"board": board + 1, "msg": msg.id, "items": ["F9"]})
    assert store.review_lines_open(room.id, board, 0.0) == [
        (msg.id, [("F1", "raised")], [(m["claude-1"], "claude-1"), (m["grok-1"], "grok-1")], None)
    ]
    store_rows.leave(store, m["claude-1"])
    store_rows.leave(store, m["grok-1"])
    assert store.review_lines_open(room.id, board, 0.0) == []


def test_the_usage_reads_of_boards_skip_events_that_name_no_board(store_on: Store, clock: FakeClock) -> None:
    """``usage_reviews`` finds a board by an event naming it in the window, and reads its events by the
    board their JSON names. Fails if a row that isn't JSON, or a board named by a fraction, raises on
    Postgres or is read as a board."""
    store = store_on
    room = store.create_room("#build", "alice", 60, 0)
    old = store.open_review(room.id, PR, "", "codex-1")["id"]
    clock.advance(1000)
    since = clock.now()
    for bad in ("not json", '{"board": %d.5}' % old, '{"board": 1e400}', "[]"):
        raw_event(store, room.id, "review", bad)
    assert store.usage_reviews([room.id], since=since, until=clock.now() + 1) == ([], [], [])
    store.add_event("review", room_id=room.id, data={"board": old, "item": "F1", "to": "raised"})
    boards, items, events = store.usage_reviews([room.id], since=since, until=clock.now() + 1)
    assert [b["id"] for b in boards] == [old] and items == []
    assert [(b, d["item"]) for b, _, d in events] == [(old, "F1")]
    assert store.usage_reviews([], since=since, until=clock.now()) == ([], [], [])
