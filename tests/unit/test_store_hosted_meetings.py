"""store: calls hosted on a person's machine, and the lines pushed into them (#623, DESIGN.md §54)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeClock
from sqlalchemy import text

from switchboard import db
from switchboard.store import Conflict, Store
from switchboard.store_engine import INTEGRITY_ERRORS

H1, H2 = "ab" * 32, "cd" * 32


@pytest.fixture
def store(tmp_path: Path, clock: FakeClock) -> Store:
    return Store(db.open_db(tmp_path / "m.db"), clock)


def token(store: Store, device: str = "alice-laptop", person: int | None = None) -> int:
    """A live agent token for ``device``: a hosted call names the token that opened it (a foreign key). Its
    row is written here, on either engine, as the token tests' own store calls would."""
    digest = hashlib.sha256(device.encode()).hexdigest()
    row = store.sql.one(text("SELECT id FROM agent_tokens WHERE token_hash=:h"), {"h": digest})
    if row is None:
        with store.sql.tx():
            row = store.sql.one(
                text(
                    "INSERT INTO agent_tokens(person_id, device, token_hash, created_at)"
                    " VALUES(:person, :device, :h, 0) RETURNING id"
                ),
                {"person": person, "device": device, "h": digest},
            )
    assert row is not None
    return int(row[0])


def host(
    store: Store, room_id: int, key: str = H1, *, person: int | None = None, token_id: int | None = None
) -> Any:
    return store.insert_hosted_meeting(
        room_id,
        started_by="alice",
        platform="unknown",
        key_hash=key,
        token_id=token_id or token(store),
        owner_person_id=person,
        host="alice-laptop",
        model="large-v3-turbo",
    )


@pytest.mark.postgres
def test_a_hosted_call_keeps_its_machine_owner_key_and_model_and_counts_with_the_others(
    store_on: Store,
) -> None:
    """The row says whose machine it is, which key (its hash only) and what model the host claimed, starts
    ``joining`` and counts toward ``max_calls`` with the broker's own bot's calls. Fails if a field is lost, a
    hosted call is not counted, or it reads as a server call."""
    room = store_on.create_room("#build", "alice", 60, 30)
    tok = token(store_on)
    row = host(store_on, room.id, token_id=tok)
    assert (row.source, row.state, row.platform, row.host, row.model) == (
        "hosted",
        "joining",
        "unknown",
        "alice-laptop",
        "large-v3-turbo",
    )
    assert (row.token_id, row.owner_person_id, row.key_hash, row.lines_pushed) == (tok, None, H1, 0)
    assert row.hosted is True and store_on.count_open_meetings() == 1
    other = store_on.create_room("#uploads", "alice", 60, 30)
    own = store_on.insert_meeting(other.id, started_by="alice", platform="zoom")
    assert (own.source, own.hosted, own.key_hash, own.host, own.token_id) == (
        "server",
        False,
        None,
        None,
        None,
    )
    assert store_on.count_open_meetings() == 2


@pytest.mark.postgres
def test_a_room_has_one_call_whatever_its_source_and_a_key_names_one_call_for_ever(store_on: Store) -> None:
    """The unique index on a room's open call holds across sources, and the one on the key holds across every
    call ever made: an ended call's key can't be given to another. Fails if either is missing."""
    a = store_on.create_room("#a", "alice", 60, 30)
    b = store_on.create_room("#b", "alice", 60, 30)
    first = host(store_on, a.id, H1)
    with pytest.raises(Conflict):
        host(store_on, a.id, H2)  # the room has a call
    with pytest.raises(Conflict):
        store_on.insert_meeting(
            a.id, started_by="alice", platform="zoom"
        )  # nor may the bot start one beside it
    with pytest.raises(Conflict):
        host(store_on, b.id, H1)  # the key is taken
    store_on.end_meeting(first.id, None)
    with pytest.raises(Conflict):
        host(store_on, b.id, H1)  # still taken after the call ended
    assert store_on.meeting_by_key(H1).id == first.id
    assert store_on.meeting_by_key(H2) is None
    host(store_on, a.id, H2)  # the room is free again, with a new key


@pytest.mark.postgres
def test_a_persons_open_hosted_call_is_found_by_owner_and_the_owner_is_no_one_elses(store_on: Store) -> None:
    """``owner_person_id`` None is the broker's owner: asking for a person's call never finds the owner's, and
    the owner's is found with None. Fails if NULL is compared with ``=`` (which matches nothing) or the owner
    is mistaken for a person."""
    bob = store_on.person_add("bob", b"b" * 16, "x" * 64, 3600.0).id
    a = store_on.create_room("#a", "alice", 60, 30)
    b = store_on.create_room("#b", "alice", 60, 30)
    mine = host(store_on, a.id, H1, person=None, token_id=token(store_on))
    his = host(store_on, b.id, H2, person=bob, token_id=token(store_on, "bobs-laptop", bob))
    assert store_on.open_hosted_meeting_of(None).id == mine.id
    assert store_on.open_hosted_meeting_of(bob).id == his.id
    assert store_on.open_hosted_meeting_of(bob + 1) is None
    store_on.end_meeting(mine.id, None)
    assert store_on.open_hosted_meeting_of(None) is None
    assert [m.id for m in store_on.open_hosted_meetings()] == [his.id]
    own = store_on.insert_meeting(a.id, started_by="alice", platform="zoom")
    assert store_on.open_hosted_meeting_of(None) is None  # the broker's own call is nobody's hosted call
    assert own.id not in [m.id for m in store_on.open_hosted_meetings()]


@pytest.mark.postgres
def test_a_line_stored_with_a_call_is_counted_by_that_call_and_no_other_is(store_on: Store) -> None:
    """``lines_pushed`` goes up in the same transaction as the line that names the call, and only then:
    chat, notices and a bot's own lines leave it alone. Fails if the count is kept elsewhere, drifts, or a
    line is stored without its call."""
    a = store_on.create_room("#a", "alice", 60, 30)
    call = host(store_on, a.id)
    kw = {"sender_name": "bob", "sender_kind": "meeting", "via": "meeting"}
    one = store_on.insert_message(a.id, text="one", meeting_id=call.id, sender_host="alice-laptop", **kw)
    store_on.insert_message(a.id, text="two", meeting_id=call.id, sender_host="alice-laptop", **kw)
    store_on.insert_message(a.id, text="from the bot", **kw)
    store_on.insert_message(a.id, text="chat", sender_name="alice", sender_kind="human", via="web")
    assert store_on.meeting_by_id(call.id).lines_pushed == 2
    row = store_on.sql.one(text("SELECT meeting_id, sender_host FROM messages WHERE id=:id"), {"id": one.id})
    assert tuple(row) == (call.id, "alice-laptop")
    with pytest.raises(INTEGRITY_ERRORS, match="(?i)foreign key"):  # SQLite's message, or Postgres's
        store_on.insert_message(a.id, text="x", meeting_id=999, **kw)


def test_a_token_is_found_by_id_whether_or_not_it_was_revoked(store: Store) -> None:
    """A call names the token that opened it; the row is read after the token is revoked, to tell that it was.
    Fails if a revoked token cannot be read."""
    tid = token(store)
    assert store.agent_token_by_id(tid).revoked_at is None
    store.agent_token_revoke(tid, None)
    assert store.agent_token_by_id(tid).revoked_at is not None
    assert store.agent_token_by_id(tid + 99) is None
