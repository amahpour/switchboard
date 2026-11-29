"""A room's whiteboard in the store (§56), on each engine (DESIGN.md §4.1, #1027): SQLite always, Postgres
when ``SWITCHBOARD_TEST_POSTGRES_URL`` is set. ``test_room_board.py`` has the merge and a room's delete.

What these catch: the board's upsert or its change records written only on one engine, the records not
trimmed to the last ``MAX_CHANGES``, and a row that isn't a list read as a board."""

from __future__ import annotations

import pytest
from conftest import FakeClock
from sqlalchemy import text

from switchboard import board
from switchboard.store import Conflict, Store

pytestmark = pytest.mark.postgres


def test_a_board_is_written_replaced_and_its_changes_kept_to_the_last_ones(
    store_on: Store, clock: FakeClock
) -> None:
    """Nobody has drawn: ``(0, [])``. Each write replaces the one row and adds a record of who, when and
    which ids (at least 1 counted); only the last ``MAX_CHANGES`` records stay. Fails if a second write adds
    a row instead of replacing it, or the records grow without end."""
    room = store_on.create_room("#draw", "alice", 60, 0).id
    assert store_on.board_load(room) == (0, [])
    assert store_on.board_changes(room) == []
    store_on.board_write(room, 1, [{"id": "a", "type": "rectangle"}], "alice", ["a"])
    clock.advance(5)
    store_on.board_write(room, 2, [{"id": "b"}, {"id": "c"}], "claude", [])
    assert store_on.board_load(room) == (2, [{"id": "b"}, {"id": "c"}])
    assert store_on.board_changes(room) == [
        {"seq": 1, "actor": "alice", "at": clock.now() - 5, "ids": ["a"], "n": 1},
        {"seq": 2, "actor": "claude", "at": clock.now(), "ids": [], "n": 1},
    ]
    assert store_on.sql.one(text("SELECT COUNT(*) FROM room_boards"))[0] == 1
    for seq in range(3, board.MAX_CHANGES + 6):
        store_on.board_write(room, seq, [], "alice", ["x"])
    kept = store_on.board_changes(room)
    assert len(kept) == board.MAX_CHANGES and kept[-1]["seq"] == board.MAX_CHANGES + 5
    with pytest.raises(Conflict):
        store_on.board_write(room, 999, [{"t": "x" * board.MAX_BYTES}], "alice", [])
    assert store_on.board_load(room)[0] == board.MAX_CHANGES + 5


def test_a_board_row_that_is_not_a_list_of_objects_reads_empty(store_on: Store) -> None:
    """A row written by something else (not JSON, not a list) is an empty board at its seq, and anything but
    an object in the list is dropped. Fails if a bad row raises or reaches the page."""
    room = store_on.create_room("#bad", "alice", 60, 0).id
    put = text(
        "INSERT INTO room_boards(room_id, seq, elements, updated_at) VALUES(:r, :s, :e, 0)"
        " ON CONFLICT(room_id) DO UPDATE SET seq=excluded.seq, elements=excluded.elements"
    )
    store_on.sql.run(put, {"r": room, "s": 3, "e": "not json"})
    assert store_on.board_load(room) == (3, [])
    store_on.sql.run(put, {"r": room, "s": 4, "e": '{"id": "a"}'})
    assert store_on.board_load(room) == (4, [])
    store_on.sql.run(put, {"r": room, "s": 5, "e": '[{"id": "a"}, 7, "x"]'})
    assert store_on.board_load(room) == (5, [{"id": "a"}])
