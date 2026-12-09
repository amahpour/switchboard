"""A room's files and their grants in the store (§53), on each engine (DESIGN.md §4.1, #1027): SQLite
always, Postgres when ``SWITCHBOARD_TEST_POSTGRES_URL`` is set (CI's postgres-suite job).

What these catch: a statement ported to one engine's SQL only, a sum that comes back as Postgres's
NUMERIC, an ``IN`` list longer than one statement's binds, and a stored file's order that differs by
engine."""

from __future__ import annotations

import pytest
from conftest import FakeClock

from switchboard.store import Store

pytestmark = pytest.mark.postgres


def fid(n: int) -> str:
    return f"{n:032x}"


def add(store: Store, room: int, n: int, *, name: str = "a.txt", size: int | None = 10, **kw: object) -> None:
    stored = kw.pop("state", "stored") == "stored"
    store.file_insert(
        file_id=fid(n),
        room_id=room,
        name=name,
        size=size if stored else None,
        sha256=("ab" * 32) if stored else None,
        content_type="text/plain",
        uploader_name="alice",
        uploader_kind="human",
        state="stored" if stored else "pending",
        created_at=float(n),
        stored_at=float(n) if stored else None,
        **kw,  # type: ignore[arg-type]
    )


def test_a_file_is_stored_found_by_name_counted_and_listed_for_a_backup(store_on: Store) -> None:
    """A stored file reads back whole; the newest stored one of a name is the one ``/meeting share`` takes;
    a room's stored bytes are a whole number; a backup lists stored files only, by id, to its limit. Fails if
    Postgres's SUM comes back a Decimal the caller can't add, a pending file counts, or the newest isn't
    first."""
    room = store_on.create_room("#files", "alice", 60, 0).id
    other = store_on.create_room("#other", "alice", 60, 0).id
    add(store_on, room, 1, name="notes.md", size=100)
    add(store_on, room, 2, name="notes.md", size=50)
    add(store_on, room, 3, state="pending")
    add(store_on, other, 4, size=7)
    got = store_on.file_get(fid(1))
    assert got is not None and (got.name, got.size, got.state, got.room_id) == (
        "notes.md",
        100,
        "stored",
        room,
    )
    assert store_on.file_get(fid(9)) is None
    newest = store_on.stored_file_named(room, "notes.md")
    assert newest is not None and newest.id == fid(2)
    assert store_on.stored_file_named(room, "NOTES.md") is None  # exactly this name
    total = store_on.room_stored_bytes(room)
    assert total == 150 and type(total) is int
    assert store_on.room_stored_bytes(store_on.create_room("#empty", "alice", 60, 0).id) == 0
    assert sorted(store_on.file_ids_of_room(room)) == [fid(1), fid(2), fid(3)]
    assert store_on.backup_files() == [
        (fid(1), 100, "ab" * 32),
        (fid(2), 50, "ab" * 32),
        (fid(4), 7, "ab" * 32),
    ]
    assert [f[0] for f in store_on.backup_files(limit=2)] == [fid(1), fid(2)]


def test_a_pending_file_is_stored_once_and_swept_with_its_upload_grant(store_on: Store) -> None:
    """An upload's grant works once; marking the file stored moves only a pending one; the sweep sees a
    pending file with its upload's expiry; deleting a file takes its grants; expired downloads go and an
    upload's grant stays. Fails if a grant can be used twice or a stored file is stored again."""
    room = store_on.create_room("#up", "alice", 60, 0).id
    add(store_on, room, 1, state="pending")
    store_on.grant_insert(
        token_hash="u" * 64, file_id=fid(1), kind="upload", expires_at=500.0, membership_id=3
    )
    store_on.grant_insert(token_hash="d" * 64, file_id=fid(1), kind="download", expires_at=100.0)
    grant = store_on.grant_get("u" * 64)
    assert grant is not None and (grant.kind, grant.membership_id, grant.used_at) == ("upload", 3, None)
    assert store_on.grant_use("u" * 64, 10.0) is True
    assert store_on.grant_use("u" * 64, 11.0) is False
    assert store_on.grant_use("x" * 64, 11.0) is False
    sweep = {f.id: f for f in store_on.files_for_sweep()}
    assert sweep[fid(1)].upload_expires_at == 500.0
    done = store_on.file_mark_stored(
        fid(1), size=5, sha256="cd" * 32, content_type="text/csv", stored_at=20.0
    )
    assert done is not None and (done.state, done.size, done.content_type) == ("stored", 5, "text/csv")
    again = store_on.file_mark_stored(fid(1), size=9, sha256="ef" * 32, content_type="x/y", stored_at=30.0)
    assert again is not None and again.size == 5  # stored once
    store_on.delete_expired_grants(200.0)
    assert store_on.grant_get("d" * 64) is None and store_on.grant_get("u" * 64) is not None
    store_on.delete_file(fid(1))
    assert store_on.file_get(fid(1)) is None and store_on.grant_get("u" * 64) is None


def test_files_are_bound_to_the_message_that_names_them_and_read_by_message(
    store_on: Store, clock: FakeClock
) -> None:
    """A file in the room is pointed at the message that names it, once (a file of another room, or one
    bound already, isn't moved); a page's files come back by message, more than one statement's ``IN`` list
    at a time. Fails if the binds of a long list overflow, or a file is moved to a second message."""
    room = store_on.create_room("#bind", "alice", 60, 0).id
    other = store_on.create_room("#elsewhere", "alice", 60, 0).id
    msgs = [
        store_on.insert_message(room, sender_name="alice", sender_kind="human", via="web", text=f"m{i}").id
        for i in range(250)
    ]
    add(store_on, room, 1)
    add(store_on, room, 2)
    add(store_on, other, 3)
    store_on.bind_files(room, msgs[0], [fid(1), fid(3)])
    store_on.bind_files(room, msgs[1], [fid(1)])  # bound already
    store_on.bind_file_refs(room, msgs[249], f"artifact: b.txt | switchboard:file/{fid(2)}")
    store_on.bind_files(room, msgs[2], [])
    by = store_on.files_by_message(msgs)
    assert {m: [f.id for f in fs] for m, fs in by.items()} == {msgs[0]: [fid(1)], msgs[249]: [fid(2)]}
    elsewhere = store_on.file_get(fid(3))
    assert elsewhere is not None and elsewhere.message_id is None
    assert [f.id for f in store_on.files_for_message(msgs[0])] == [fid(1)]
    assert store_on.files_by_message([]) == {}
