"""An agent's own picture in the store and the stylesheet (#1281, DESIGN.md §29.12): one row per id and
scheme, the id on every membership of one agent (name, harness, device) and copied by its next join, a file
nobody refers to deleted, and a sheet made of fixed words and checked hex alone. The store tests run on each
engine."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeClock

from switchboard import db
from switchboard.broker import agent_icons
from switchboard.models import AgentIcon, look_field, one_look, parse_picture, session_key
from switchboard.store import Store

ONE, TWO = "1" * 32, "2" * 32


@pytest.fixture
def store(store_on: Store) -> Store:
    """The store on each engine (``store_on``, DESIGN.md §4.1)."""
    return store_on


def put(store: Store, picture: str, scheme: str, data: bytes) -> None:
    store.agent_picture_set(picture, scheme, "image/png", data, 64, 48, hashlib.sha256(data).hexdigest())


def joined(
    store: Store, sid: str, name: str, room_id: int, harness: str = "codex", host: str = "laptop"
) -> Any:
    p = store.upsert_participant(harness, session_key(harness, host, sid), session_id=sid, host=host)
    return store.create_membership(room_id, p.id, name)


@pytest.mark.postgres
def test_a_picture_is_stored_replaced_counted_and_read_back(store: Store) -> None:
    """The bytes come back as they went in, a second file of one scheme replaces the first, the list carries
    no bytes, and the count is of agents, not files. Fails if a replacement adds a row or the cap counts
    files."""
    put(store, ONE, "light", b"first")
    put(store, ONE, "dark", b"night")
    put(store, ONE, "light", b"second, longer")
    put(store, TWO, "dark", b"other")
    got = store.agent_picture(ONE, "light")
    assert got is not None and got[1] == b"second, longer" and got[0].harness == ONE
    assert [(i.harness, i.scheme, i.size) for i in store.agent_pictures()] == [
        (ONE, "light", 14),
        (ONE, "dark", 5),
        (TWO, "dark", 5),
    ]
    assert [i.scheme for i in store.agent_pictures(ONE)] == ["light", "dark"]
    assert store.agent_picture_count() == 2
    assert store.agent_picture(TWO, "light") is None
    for bad in ("", "x" * 32, ONE.upper() + "A"):
        with pytest.raises(ValueError):
            put(store, bad, "light", b"no")


@pytest.mark.postgres
def test_the_id_is_one_agents_on_every_membership_and_copied_by_its_join(store: Store) -> None:
    """Set for one name, harness and device: every membership of those has it, current or ended, and a later
    join of any session of them is born with it, from the newest membership; another device, harness or name
    has none, and after a clear no old row brings it back. Fails if the join or the set goes by less than all
    three."""
    build = store.create_room("#build", "alice", 0, 20)
    docs = store.create_room("#docs", "alice", 0, 20)
    ops = store.create_room("#ops", "alice", 0, 20)
    first = joined(store, "one", "planner", build.id)
    assert first.picture is None
    old = joined(store, "one", "planner", docs.id)
    store.end_membership(old.id, "left")
    store.set_picture("PLANNER", "codex", "laptop", ONE)
    assert {store.get_membership(m.id).picture for m in (first, old)} == {ONE}  # type: ignore[union-attr]
    assert joined(store, "two", "planner", ops.id).picture == ONE
    assert joined(store, "three", "planner", docs.id, host="desktop").picture is None
    assert joined(store, "four", "scribe", docs.id).picture is None
    assert store.picture_rooms(ONE) == sorted([build.id, docs.id, ops.id])
    store.set_picture("planner", "codex", "laptop", None)
    store.end_membership(first.id, "left")
    assert joined(store, "five", "planner", build.id).picture is None


@pytest.mark.postgres
def test_a_file_is_dropped_only_when_no_membership_refers_to_it(store: Store) -> None:
    """Fails if a referred-to file goes, or an unreferred one stays."""
    build = store.create_room("#build", "alice", 0, 20)
    joined(store, "one", "planner", build.id)
    store.set_picture("planner", "codex", "laptop", ONE)
    put(store, ONE, "light", b"a")
    put(store, ONE, "dark", b"b")
    assert store.agent_picture_drop(ONE) == 0
    store.set_picture("planner", "codex", "laptop", None)
    assert store.agent_picture_drop(ONE) == 2 and store.agent_pictures() == []


def test_deleting_a_room_deletes_the_pictures_nobody_else_has(tmp_path: Path, clock: FakeClock) -> None:
    """planner is only in #build, scribe in #build and #docs: deleting #build takes planner's files and keeps
    scribe's; deleting #docs then takes those. The counts the delete reports are as before. Fails if a file
    outlives every membership that had it, or one still referred to is deleted. SQLite: Postgres refuses a
    room delete."""
    store = Store(db.open_db(tmp_path / "y.db"), clock)
    build = store.create_room("#build", "alice", 0, 20)
    docs = store.create_room("#docs", "alice", 0, 20)
    members = [joined(store, "one", "planner", build.id), joined(store, "two", "scribe", build.id)]
    members.append(joined(store, "two", "scribe", docs.id))
    for name, picture in (("planner", ONE), ("scribe", TWO)):
        store.set_picture(name, "codex", "laptop", picture)
        put(store, picture, "light", name.encode())
    for m in members:
        store.end_membership(m.id, "left")

    def delete(room: Any) -> None:
        counts = store.room_delete_counts(room.id)
        removed = store.delete_room(
            room.id,
            name=room.name,
            created_at=room.created_at,
            expect_counts=db.row_counts(store.con, db.HEAD_TABLES),
            event={"by": "alice"},
        )
        assert removed == counts

    delete(build)
    assert [i.harness for i in store.agent_pictures()] == [TWO]
    delete(docs)
    assert store.agent_pictures() == []


def test_what_the_page_is_sent_for_a_stored_value() -> None:
    """A picture's id becomes ``look: {picture}``; anything else that isn't a look becomes nothing; a Home row
    folding two names shows the one they give and neither of two. Fails if a stray value reaches a class."""
    assert look_field(ONE) == {"look": {"picture": ONE}}
    for bad in ("1" * 31, "1" * 33, "G" * 32, "x');}" + "1" * 28, None, 5):
        assert parse_picture(bad) is None and look_field(bad) == {}
    assert one_look([ONE, None]) == ONE and one_look([ONE, TWO]) is None
    assert one_look([ONE, "teal:QZ"]) is None


def test_the_sheet_takes_only_checked_values() -> None:
    """Rows whose id, scheme or version is not the shape the broker makes get no rule at all, and every
    ``url()`` in the sheet is a fixed path with checked hex. Fails if a stored or a forged value can write
    CSS."""

    def row(picture: str, scheme: str = "light", sha: str = "a" * 64) -> AgentIcon:
        return AgentIcon(picture, scheme, "image/png", 1, 1, 1, sha, 0.0)

    hostile = [
        row("x'); } body { display: none"),
        row("3" * 31),
        row("4" * 32, scheme="light') }"),
        row("5" * 32, sha="'); }" + "a" * 60),
        row("6" * 32 + "\n"),
    ]
    sheet = agent_icons.stylesheet([], [row(ONE), row(ONE, "dark", "b" * 64), row(TWO, "dark"), *hostile])
    for bad in ("body", "333", "444", "555", "666"):
        assert bad not in sheet, bad
    urls = re.findall(r"url\(([^)]*)\)", sheet)
    shape = re.compile(r"'/api/agent-pictures/[0-9a-f]{32}/(light|dark)\?v=[0-9a-f]{12}'")
    assert urls and all(shape.fullmatch(u) for u in urls)
    assert f".avatar.p-{ONE} {{" in sheet and f".avatar.p-{TWO} {{" in sheet
    dark = f':root[data-theme="dark"] .avatar.p-{ONE} {{ background-image: '
    assert dark + f"url('/api/agent-pictures/{ONE}/dark" in sheet
    # with one stored, it serves both
    assert f"/api/agent-pictures/{TWO}/dark?v=" in sheet and f"/api/agent-pictures/{TWO}/light" not in sheet
    assert agent_icons.stylesheet([]) == agent_icons.stylesheet([], [])
