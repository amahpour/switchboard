"""A pinned voice is stored with the member and its shape is checked (DESIGN.md §52.6, #713), on both
engines (#1027)."""

from __future__ import annotations

import pytest

from switchboard.store import Store


@pytest.mark.postgres
def test_set_call_voice_keeps_a_good_name_and_refuses_a_bad_one(store_on: Store) -> None:
    """The store is the second door after the command's parser. Fails if a bad name is stored."""
    room = store_on.create_room("#build", "alice", 60, 6)
    p = store_on.upsert_participant("test", "test:alpha", status="idle")
    m = store_on.create_membership(room.id, p.id, "alpha")
    assert store_on.find_member(room.id, "alpha").call_voice is None
    store_on.set_call_voice(m.id, "bf_emma")
    assert store_on.find_member(room.id, "alpha").call_voice == "bf_emma"
    for bad in ("", "../x", "Bad", "x" * 33, "a b"):
        with pytest.raises(ValueError):
            store_on.set_call_voice(m.id, bad)
    assert store_on.find_member(room.id, "alpha").call_voice == "bf_emma"  # nothing changed
    store_on.set_call_voice(m.id, None)
    assert store_on.find_member(room.id, "alpha").call_voice is None
