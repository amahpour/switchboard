"""An agent's own picture in the store and the stylesheet (#1281, DESIGN.md §29.12): one row per id and
scheme, the id on every membership of one agent (name, harness, device) and copied by its next join, a file
nobody refers to deleted, and a sheet made of fixed words and checked hex alone. The store tests run on each
engine."""

from __future__ import annotations

import hashlib
import re
import secrets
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


def token(store: Store, device: str = "laptop", person: int | None = None, **kw: Any) -> int:
    """A live cloud token for ``device``; its id."""
    digest = hashlib.sha256(secrets.token_bytes(16)).hexdigest()
    got = store.agent_token_add(person, device, digest, cloud=True, **kw)
    assert got is not None
    return got.id


def cloud(store: Store, name: str, room_id: int, host: str = "laptop", sid: str = "") -> Any:
    return joined(store, f"{sid}{name}", name, room_id, harness="cloud", host=host)


@pytest.fixture
def room(store: Store) -> int:
    return store.create_room("#build", "alice", 0, 20).id


@pytest.mark.postgres
def test_a_new_cloud_agent_takes_its_connections_picture_and_not_the_look(store: Store, room: int) -> None:
    """A name its device has never had starts with the picture, and no colour or letters. Fails if it starts
    grey, or if the look is inherited too."""
    token(store)
    cloud(store, "chat", room)
    store.set_look("chat", "cloud", "laptop", "teal:CH")
    store.set_picture("chat", "cloud", "laptop", ONE)
    new = cloud(store, "builder", room)
    assert (new.picture, new.look) == (ONE, None)


@pytest.mark.postgres
def test_of_two_pictures_the_newest_memberships_is_taken(store: Store, room: int) -> None:
    """Of the connection's agents' pictures, the one on the newest membership that has one: a newer
    membership with none is passed over. Fails if the oldest is taken, or the newest membership's NULL."""
    token(store)
    for name in ("first", "second", "blank"):
        cloud(store, name, room)
    store.set_picture("first", "cloud", "laptop", TWO)
    store.set_picture("second", "cloud", "laptop", ONE)
    assert cloud(store, "new", room).picture == ONE


@pytest.mark.postgres
def test_another_devices_picture_is_not_taken_even_from_the_same_sign_in(store: Store, room: int) -> None:
    """The device is the connection, not the app it signed in from. Fails if a picture crosses devices."""
    for device in ("laptop", "desktop"):
        token(store, device, via="oauth", signed_in_from="claude.ai")
    cloud(store, "chat", room)
    store.set_picture("chat", "cloud", "laptop", ONE)
    assert cloud(store, "builder", room, host="desktop").picture is None


@pytest.mark.postgres
@pytest.mark.parametrize(("has", "joins"), [("codex", "cloud"), ("cloud", "codex")])
def test_only_cloud_agents_share_a_picture_between_themselves(
    store: Store, room: int, has: str, joins: str
) -> None:
    """A coding agent's picture is not a new cloud agent's, nor a cloud agent's a new coding agent's, on one
    device. Fails if the inheriting looks at one of the two harnesses only."""
    token(store)
    joined(store, "one", "has", room, harness=has)
    store.set_picture("has", has, "laptop", ONE)
    assert joined(store, "two", "new", room, harness=joins).picture is None


@pytest.mark.postgres
@pytest.mark.parametrize("had", ["never", "removed"])
def test_an_agent_seen_before_with_no_picture_gets_none(store: Store, room: int, had: str) -> None:
    """A name that was there before, its picture never set or removed, stays without one on its next join,
    in any case of the name. Fails if the connection's picture comes back to it."""
    token(store)
    cloud(store, "chat", room)
    old = cloud(store, "builder", room)
    store.set_picture("chat", "cloud", "laptop", ONE)
    if had == "removed":
        store.set_picture("builder", "cloud", "laptop", TWO)
        store.set_picture("builder", "cloud", "laptop", None)
    store.end_membership(old.id, "left")
    assert cloud(store, "Builder", room, sid="again-").picture is None


@pytest.mark.postgres
def test_an_agents_own_picture_wins_over_a_newer_one(store: Store, room: int) -> None:
    """A name seen before keeps its own, though another agent's membership is newer. Fails if a rejoin takes
    the connection's newest."""
    token(store)
    old = cloud(store, "builder", room)
    cloud(store, "chat", room)
    store.set_picture("builder", "cloud", "laptop", TWO)
    store.set_picture("chat", "cloud", "laptop", ONE)
    store.end_membership(old.id, "left")
    assert cloud(store, "builder", room, sid="again-").picture == TWO


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("people", "want"), [((3, 3), ONE), ((None, None), ONE), ((3, 4), None), ((None, 4), None)]
)
def test_a_device_two_people_had_a_token_for_passes_no_picture_on(
    store: Store, room: int, people: tuple[int | None, int | None], want: str | None
) -> None:
    """A device name can be freed and taken by somebody else. Every token it had, revoked ones too, must be
    one person's (the owner counts as one). Fails if the next person's agent wears the last one's picture,
    or if one person's new token loses theirs."""
    first = token(store, person=people[0])
    cloud(store, "chat", room)
    store.set_picture("chat", "cloud", "laptop", ONE)
    assert store.agent_token_revoke(first, people[0]) is not None
    token(store, person=people[1])
    assert cloud(store, "builder", room).picture == want


@pytest.mark.postgres
def test_with_no_token_for_the_device_nothing_is_inherited(store: Store, room: int) -> None:
    """No token says whose the device is, so it fails closed. Fails if no rows count as one person."""
    cloud(store, "chat", room)
    store.set_picture("chat", "cloud", "laptop", ONE)
    assert cloud(store, "builder", room).picture is None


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
