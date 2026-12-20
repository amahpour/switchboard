"""An admin makes a public room private (#1185, DESIGN.md §44.1): its people keep it and the admin joins
them, everyone else loses it by every route as a person leaving a private room does, their agents leave with
the leave line, and nothing but an admin's POST can do it, once, and never back."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import InProcBroker
from fakes.fake_agent import FakeAgent
from test_passkeys import Browser, hosted_broker, stop
from test_people import add, join_as_bob, messages, set_up, signin

from switchboard.broker import agent_tokens
from switchboard.broker.hub import WsSubscriber
from switchboard.broker.service import PRIVATE_NEEDS_PEOPLE, ServiceError
from switchboard.broker.web import _ws_hello

NOPE = {"error": "not_found", "message": "no such room: #open"}


@pytest.fixture
def hosted() -> Iterator[InProcBroker]:
    b = hosted_broker()
    try:
        yield b
    finally:
        stop(b)


def make_admin(admin: Browser, hosted: InProcBroker, name: str) -> None:
    pid = hosted.state.store.person_named(name).id
    r = admin.post(f"/api/people/{pid}/admin", {"admin": True})
    assert r.status_code == 200, r.text


def room_names(br: Browser) -> list[str]:
    return [r["name"] for r in br.get("/api/rooms").json()["rooms"]]


def test_the_people_keep_it_and_the_admin_joins_them(hosted: InProcBroker) -> None:
    """Fails if the room stays public, if its members lose it, or if the admin isn't added."""
    admin = set_up(hosted)  # alice, the owner
    bob = join_as_bob(hosted, admin)
    make_admin(admin, hosted, "bob")
    assert bob.post("/api/rooms", {"name": "#open"}).status_code == 200
    assert "#open" in room_names(admin)  # public: alice sees it, without being a member
    r = bob.post("/api/rooms/open/private")
    assert r.status_code == 200, r.text
    assert (r.json()["room"]["private"], r.json()["room"]["people"]) == (True, ["bob"])
    assert "#open" in room_names(bob) and "#open" not in room_names(admin)
    assert ("notice", "switchboard", "#open was made private by bob") in messages(bob, "open")
    (ev,) = hosted.state.store.recent_events(kinds=["room_private"])
    assert ev.kind == "room_private"


def test_an_admin_not_in_the_room_is_added(hosted: InProcBroker) -> None:
    """The admin who makes it private keeps it: they join its people (the owner here, who was no member)."""
    admin = set_up(hosted)
    bob = join_as_bob(hosted, admin)
    assert bob.post("/api/rooms", {"name": "#open"}).status_code == 200
    bob_id = hosted.state.store.person_named("bob").id
    hosted.on_loop(lambda: hosted.state.store.room_person_remove(hosted.state.store.get_room("#open").id, 0))
    r = admin.post("/api/rooms/open/private")
    assert r.status_code == 200, r.text
    assert r.json()["room"]["people"] == ["bob", "alice"]
    assert bob_id in hosted.state.store.room_people(hosted.state.store.get_room("#open").id)
    assert "#open" in room_names(bob) and "#open" in room_names(admin)


async def test_everyone_else_loses_it_and_their_agents_leave(hosted: InProcBroker) -> None:
    """Fails if a non-member still reaches the room by a route, search or the socket, or their agent stays."""
    admin = set_up(hosted)  # alice: the owner, whose agent runs on the broker's machine
    bob = join_as_bob(hosted, admin)
    make_admin(admin, hosted, "bob")
    assert bob.post("/api/rooms", {"name": "#open"}).status_code == 200
    assert bob.post("/api/rooms/open/say", {"text": "plumbing plans"}).status_code == 200
    hosted.state.test_mode = True
    async with FakeAgent(hosted.home, "k1") as agent:
        assert (await agent.join("#open", "claude-1"))["ok"]
        # joining made alice a member (§63); she leaves, and her agent stays in the public room
        assert admin.post("/api/rooms/open/people", {"action": "remove", "name": "alice"}).status_code == 200
        assert [m["name"] for m in bob.get("/api/rooms/open/members").json()["members"]] == ["claude-1"]
        assert admin.get("/api/search?q=plumbing").json()["hits"]  # alice finds it while it is public
        sub = WsSubscriber()
        sub.person = 0
        assert hosted.on_loop(_ws_hello, hosted.state, sub, {"t": "hello", "rooms": ["#open"], "after": {}})
        assert sub.rooms == {"#open"}
        hosted.on_loop(lambda: hosted.state.hub.add(sub))
        assert bob.post("/api/rooms/open/private").status_code == 200
        # her open page stopped getting the room; a fresh hello subscribes nothing and replays nothing
        assert sub.rooms == set()
        again = WsSubscriber()
        again.person = 0
        assert hosted.on_loop(_ws_hello, hosted.state, again, {"t": "hello", "rooms": ["#open"], "after": {}})
        assert again.rooms == set() and again.q.empty()
        frames: list[Any] = []
        hosted.on_loop(hosted.state.service.rooms_changed)
        while not sub.q.empty():
            frames.append(sub.q.get_nowait())
        assert all("#open" not in f["rooms"] for f in frames if f and f.get("t") == "rooms")
        # every route says what it says of a room that isn't there
        for path in ("/api/rooms/open/messages", "/api/rooms/open/members", "/api/rooms/open/review"):
            r = admin.get(path)
            assert (r.status_code, r.json()) == (404, NOPE), path
        for path, body in (("/api/rooms/open/say", {"text": "hi"}),
                           ("/api/rooms/open/command", {"text": "/who"}),
                           ("/api/rooms/open/people", {"action": "add", "name": "alice"}),
                           ("/api/rooms/open/private", {})):  # fmt: skip
            r = admin.post(path, body)
            assert (r.status_code, r.json()) == (404, NOPE), path
        assert admin.get("/api/search?q=plumbing").json()["hits"] == []
        assert bob.get("/api/search?q=plumbing").json()["hits"]
        # her agent's membership ended, with the leave line a person leaving gives it
        members = bob.get("/api/rooms/open/members").json()["members"]
        assert [m["name"] for m in members] == []
        assert ("leave", "claude-1", "left: its person is no longer in the room") in messages(bob, "open")
        r = await agent.join("#open", "claude-1")
        assert not r["ok"] and r["error"].startswith("no such room #open")


def test_a_non_admin_is_refused_and_the_room_is_unchanged(hosted: InProcBroker) -> None:
    """Fails if any member can hide a shared room."""
    admin = set_up(hosted)
    bob = join_as_bob(hosted, admin)
    assert admin.post("/api/rooms", {"name": "#open"}).status_code == 200
    r = bob.post("/api/rooms/open/private")
    assert (r.status_code, r.json()["error"]) == (403, "forbidden")
    room = hosted.state.store.get_room("#open")
    assert room is not None and not room.private
    assert "#open" in room_names(bob)


def test_it_is_asked_for_a_fresh_check(hosted: InProcBroker) -> None:
    """Like the admin's other writes: an old session check is 'reauth', and nothing changed."""
    admin = set_up(hosted)
    assert admin.post("/api/rooms", {"name": "#open"}).status_code == 200
    hosted.on_loop(lambda: hosted.state.passkey_checks.clear())
    r = admin.post("/api/rooms/open/private")
    assert (r.status_code, r.json()["error"]) == (403, "reauth")
    room = hosted.state.store.get_room("#open")
    assert room is not None and not room.private


def test_a_private_room_and_a_closed_room_are_refused(hosted: InProcBroker) -> None:
    """Once, and never back: a private room can't be made private again, and a closed room isn't a room."""
    admin = set_up(hosted)
    assert admin.post("/api/rooms", {"name": "#open"}).status_code == 200
    assert admin.post("/api/rooms", {"name": "#shut"}).status_code == 200
    assert admin.post("/api/rooms/open/private").status_code == 200
    r = admin.post("/api/rooms/open/private")
    assert (r.status_code, r.json()["message"]) == (409, "#open is private already")
    assert admin.post("/api/rooms/shut/command", {"text": "/close"}).status_code == 200
    r = admin.post("/api/rooms/shut/private")
    assert r.status_code == 404 and r.json()["error"] == "not_found"
    # and the service itself, handed a closed room, refuses it
    store = hosted.state.store
    closed = store.list_rooms(closed=True)[0]
    with pytest.raises(ServiceError) as e:
        hosted.state.service.make_room_private(closed, 0, hosted=True)
    assert e.value.code == "bad_request" and "is closed" in str(e.value)
    assert not store.room_by_id(closed.id).private  # type: ignore[union-attr]
    # nothing in the people route or the create route turns a private room public
    assert admin.post("/api/rooms/open/people", {"action": "add", "name": "alice"}).status_code == 409
    assert store.get_room("#open").private  # type: ignore[union-attr]


def test_a_desktop_broker_refuses_with_the_words_private_has_at_creation(broker: InProcBroker) -> None:
    """One person: a private room would be every room (§44.1)."""
    broker.on_loop(lambda: broker.state.service.create_room("#solo"))
    web = broker.web_client()
    try:
        r = web.post("/api/rooms/solo/private", json={}, headers=broker.write_headers())
        assert (r.status_code, r.json()["message"]) == (400, PRIVATE_NEEDS_PEOPLE)
        room = broker.state.store.get_room("#solo")
        assert room is not None and not room.private
    finally:
        web.close()


def test_no_command_and_no_tool_can_do_it() -> None:
    """Only the one route reaches the method that sets ``rooms.private``: not a slash command, not an MCP
    tool, not an agent's HTTP call. Fails if one of those modules names it."""
    from pathlib import Path  # noqa: PLC0415

    import switchboard  # noqa: PLC0415

    root = Path(switchboard.__file__).parent
    users = sorted(
        str(p.relative_to(root))
        for p in root.rglob("*.py")
        if "make_room_private" in p.read_text() or "set_room_private" in p.read_text()
    )
    assert users == ["broker/service.py", "broker/web.py", "store.py"]


def hosted_call_of(hosted: InProcBroker, room: str, person: int | None, device: str, tag: str) -> int:
    """A call hosted on ``person``'s machine (§54) open in ``room``, registered as the host script does."""
    store = hosted.state.store
    token = hosted.on_loop(agent_tokens.make, hosted.state, person, device, "alice")
    row = hosted.on_loop(
        lambda: store.insert_hosted_meeting(
            store.get_room(room).id,  # type: ignore[union-attr]
            started_by="x",
            platform="zoom",
            key_hash=tag * 64,
            token_id=token["id"],
            owner_person_id=person,
            host=device,
            model="",
        )
    )
    return int(row.id)


def call_ended(hosted: InProcBroker, mid: int) -> bool:
    row = hosted.state.store.meeting_by_id(mid)
    return row is not None and row.ended_at is not None


def test_making_a_room_private_ends_a_non_keepers_hosted_call_and_leaves_a_keepers(
    hosted: InProcBroker,
) -> None:
    """Fails if a call hosted from a dropped person's machine keeps posting into the room (F1), or if the
    sweep also ends a call owned by a person who keeps the room."""
    admin = set_up(hosted)
    bob = join_as_bob(hosted, admin)
    make_admin(admin, hosted, "bob")
    bob_id = hosted.state.store.person_named("bob").id
    assert bob.post("/api/rooms", {"name": "#open"}).status_code == 200
    mid = hosted_call_of(hosted, "#open", None, "alice-laptop", "a")  # the owner's: dropped
    assert bob.post("/api/rooms/open/private").status_code == 200
    assert call_ended(hosted, mid)
    assert ("notice", "switchboard", "The call ended because its host is no longer in the room.") in messages(
        bob, "open"
    )
    # and a keeper's call runs on
    assert bob.post("/api/rooms", {"name": "#two"}).status_code == 200
    kept = hosted_call_of(hosted, "#two", bob_id, "bob-laptop", "b")
    assert bob.post("/api/rooms/two/private").status_code == 200
    assert not call_ended(hosted, kept)


def test_a_person_leaving_a_private_room_ends_their_own_hosted_call_there(hosted: InProcBroker) -> None:
    """Fails if leaving a private room (§44.3) leaves the leaver's hosted call open in it."""
    admin = set_up(hosted)
    bob = join_as_bob(hosted, admin)
    assert admin.post("/api/rooms", {"name": "#priv", "private": True}).status_code == 200
    assert admin.post("/api/rooms/priv/people", {"action": "add", "name": "bob"}).status_code == 200
    bob_id = hosted.state.store.person_named("bob").id
    mine = hosted_call_of(hosted, "#priv", bob_id, "bob-laptop", "c")
    assert bob.post("/api/rooms/priv/people", {"action": "remove", "name": "bob"}).status_code == 200
    assert call_ended(hosted, mine)


async def test_a_dropped_hosts_waiting_poll_is_answered_ended_and_names_nobody(hosted: InProcBroker) -> None:
    """The host's long poll, waiting when the room is made private, is answered ``ended`` with no names, no
    line and no snapshot, so a host who has just lost the room can't learn who stays in it. Fails if the
    ended answer still carries the room's names as hints (codex-1190 on #1190)."""
    admin = set_up(hosted)
    join_as_bob(hosted, admin)
    bob_id = hosted.state.store.person_named("bob").id
    assert admin.post("/api/rooms", {"name": "#open"}).status_code == 200
    hosted.state.test_mode = True
    async with FakeAgent(hosted.home, "k2") as agent:
        assert (await agent.join("#open", "claude-1"))["ok"]  # the owner's agent: she keeps the room
        mid = hosted_call_of(hosted, "#open", bob_id, "bob-laptop", "d")  # bob's call: he is dropped
        calls = hosted.state.hosted_calls
        row = hosted.state.store.meeting_by_id(mid)
        assert row is not None and hosted.loop is not None
        poll = asyncio.run_coroutine_threadsafe(calls.speech(row, 25), hosted.loop)
        assert hosted.on_loop(lambda: any(c.polling for c in calls._calls.values()))  # it is waiting
        assert admin.post("/api/rooms/open/private").status_code == 200
        got = await asyncio.wrap_future(poll)
        assert got["ended"] is True
        assert got["hints"] == [] and got["lines"] == [] and got["snapshot"] is None


async def test_no_non_keepers_page_gets_a_leave_line_or_the_notice(hosted: InProcBroker) -> None:
    """Fails if a later non-keeper's open page still gets the earlier one's agent's leave line (F2)."""
    admin = set_up(hosted)
    carol_pw = add(admin, "carol")["password"]
    carol = Browser(hosted)
    assert signin(carol, "carol@example.com", carol_pw).status_code == 200
    assert carol.post("/api/me/password", {"password": "carol's own secret 1"}).status_code == 200
    bob = join_as_bob(hosted, admin)
    make_admin(admin, hosted, "carol")
    assert carol.post("/api/rooms", {"name": "#open"}).status_code == 200
    hosted.state.test_mode = True
    async with FakeAgent(hosted.home, "k1") as agent:
        assert (await agent.join("#open", "claude-1"))["ok"]  # the owner's agent: dropped first (key 0)
        assert admin.post("/api/rooms/open/people", {"action": "remove", "name": "alice"}).status_code == 200
        bob_id = hosted.state.store.person_named("bob").id
        subs = []
        for who in (0, bob_id):
            sub = WsSubscriber()
            sub.person = who
            sub.rooms = {"#open"}
            hosted.on_loop(lambda s=sub: hosted.state.hub.add(s))
            subs.append(sub)
        assert carol.post("/api/rooms/open/private").status_code == 200
        for sub in subs:
            frames = []
            while not sub.q.empty():
                frames.append(sub.q.get_nowait())
            texts = [f["msg"]["text"] for f in frames if f and f.get("t") == "msg"]
            assert not texts, (sub.person, texts)
    assert bob  # signed in, never a member
