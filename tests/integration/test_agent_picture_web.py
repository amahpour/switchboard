"""An agent's own picture over the web API (#1281, DESIGN.md §29.12): an admin uploads a light and a dark
image for one agent (its name, harness and device) through any room it is in, every room has it in place of
the colour and letters, only someone who may see one of those rooms is served the files, and nothing an agent
is sent mentions it.

The agents are Codex sessions over HTTPS (``test_agent_look_web``'s helpers) and, for a connection's shared
picture (#1296), a cloud token's named agents (``test_cloud_agents``' client); the hosted broker's people are
``test_people``'s, and the pictures are generated (``tests/fakes/pictures.py``)."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from conftest import InProcBroker, cookie_of, ws_connect
from fakes import pictures
from test_agent_look_web import (
    TEAL,
    THREAD_A,
    THREAD_B,
    THREAD_C,
    broker,  # noqa: F401  (the fixture)
    clear,
    events,
    every_surface,
    frames_sent,
    join,
    member,
    put,
    say,
    seen_in,
    session,
)
from test_agents_http import HOSTED, Codex, make_token
from test_cloud_agents import Cloud, admin_switch
from test_cloud_agents import make_token as make_cloud_token
from test_people import join_as_bob, set_up

from switchboard.broker import agent_icons

pytest_plugins = ("test_people",)  # makes its hosted fixture available to this module

PNG = pictures.png(64, 48, (200, 30, 30, 255))
PNG_DARK = pictures.png(32, 32, (240, 240, 40, 255))
WEBP = pictures.webp(40, 40, (30, 30, 200, 255))
PICTURE = "/api/rooms/build/members/planner/picture"
ID_RE = re.compile(r"[0-9a-f]{32}")


def upload(
    b: InProcBroker, data: bytes = PNG, scheme: str = "light", path: str = PICTURE, ctype: str | None = None
) -> httpx.Response:
    headers = {**b.write_headers(), "Content-Type": ctype or "image/png"}
    return b.web.put(f"{path}/{scheme}", content=data, headers=headers)


def remove(b: InProcBroker, path: str = PICTURE) -> httpx.Response:
    return b.web.delete(path, headers=b.write_headers())


def picture_of(b: InProcBroker, name: str = "planner", room: str = "build") -> str | None:
    got = member(b, name, room).get("look") or {}
    return got.get("picture")


def stored(b: InProcBroker) -> list[tuple[str, str]]:
    """Every file there is: (id, scheme)."""
    return [(i.harness, i.scheme) for i in b.on_loop(b.state.store.agent_pictures)]


def held(b: InProcBroker) -> set[str]:
    """The picture ids any membership holds."""

    def work() -> set[str]:
        store = b.state.store
        rooms = [*store.list_rooms()]
        return {m.picture for r in rooms for m in store.room_memberships(r.id) if m.picture}

    return b.on_loop(work)


def icons_frames(b: InProcBroker) -> list[str]:
    """The ``icons`` frames published from here on."""
    seen: list[str] = []

    def spy() -> None:
        real = b.state.hub.publish

        def record(kind: str, room: str | None, data: dict[str, Any]) -> int:
            if kind == "icons":
                seen.append(kind)
            return real(kind, room, data)

        b.state.hub.publish = record

    b.on_loop(spy)
    return seen


def test_upload_replace_and_remove(broker: InProcBroker) -> None:  # noqa: F811
    """The first file gives the agent an id, which the members frame carries in the look's place; the file
    is served back with an avatar's headers, and revalidated each time; each real change is one ``look``
    event (no image in it), one ``icons`` frame and a members frame; the file it has already is none of
    these; Remove takes both schemes, the files and the id away. Fails if a repeat logs, a removed picture
    leaves a file, or the file is served in any other way, or cached for good."""
    join(session(broker))
    frames, icons = frames_sent(broker), icons_frames(broker)
    r = upload(broker)
    assert r.status_code == 200, r.text
    got = r.json()
    assert (got["scheme"], got["type"], got["width"], got["height"], got["bytes"]) == (
        "light",
        "image/png",
        64,
        48,
        len(PNG),
    )
    assert len(got["v"]) == 12 and set(got) == {"scheme", "type", "width", "height", "bytes", "v"}
    pid = picture_of(broker)
    assert pid and ID_RE.fullmatch(pid) and member(broker)["look"] == {"picture": pid}
    assert frames == ["#build"] and icons == ["icons"]

    url = f"/api/agent-pictures/{pid}/light"
    image = broker.web.get(f"{url}?v={got['v']}")
    assert image.status_code == 200 and image.content == PNG
    h = image.headers
    assert h["content-type"] == "image/png" and h["x-content-type-options"] == "nosniff"
    assert h["cache-control"] == "private, no-cache" and h["etag"] == f'"{got["v"]}"'
    for known, status in ((h["etag"], 304), (f'"x", W/{h["etag"]}', 304), ('"000000000000"', 200)):
        again = broker.web.get(f"{url}?v={got['v']}", headers={"If-None-Match": known})
        assert (again.status_code, again.content) == (status, b"" if status == 304 else PNG)
        assert again.headers["cache-control"] == "private, no-cache" and again.headers["etag"] == h["etag"]
    assert h["content-security-policy"] == "default-src 'none'; sandbox"
    assert h["cross-origin-resource-policy"] == "same-origin"
    for stale in (url, f"{url}?v=000000000000"):
        assert broker.web.get(stale).headers["cache-control"] == "private, no-cache"
    assert broker.web.get(f"/api/agent-pictures/{pid}/dark").status_code == 404  # only one stored

    assert upload(broker).status_code == 200  # the same file again
    assert frames == ["#build"] and icons == ["icons"] and len(events(broker)) == 1
    assert upload(broker, WEBP, "dark", ctype="image/webp").status_code == 200
    assert picture_of(broker) == pid  # the same agent, the same id
    assert broker.web.get(f"/api/agent-pictures/{pid}/dark").content == WEBP
    replaced = upload(broker, PNG_DARK).json()
    assert replaced["v"] != got["v"] and broker.web.get(url).content == PNG_DARK
    assert stored(broker) == [(pid, "light"), (pid, "dark")]
    detail = broker.web.get("/api/rooms/build/members/planner").json()
    assert [p["scheme"] for p in detail["pictures"]] == ["light", "dark"] and "own_look" not in detail

    r = remove(broker)
    assert (r.status_code, r.json()) == (200, {"removed": True})
    assert "look" not in member(broker) and stored(broker) == [] and held(broker) == set()
    assert broker.web.get(url).status_code == 404
    assert frames == ["#build"] * 4 and icons == ["icons"] * 4
    assert remove(broker).json() == {"removed": False}
    assert frames == ["#build"] * 4 and icons == ["icons"] * 4
    log = events(broker)
    assert log[0] == {
        "by": "alice",
        "agent": "planner",
        "picture": "set",
        "scheme": "light",
        "type": "image/png",
        "bytes": len(PNG),
        "sha": got["v"],
    }
    assert [e["picture"] for e in log] == ["set", "set", "set", "removed"]
    assert log[-1] == {"by": "alice", "agent": "planner", "picture": "removed"}


def test_a_page_hears_of_it_on_the_icons_and_members_frames(broker: InProcBroker) -> None:  # noqa: F811
    """A second page's socket gets the ``icons`` frame (fetch the sheet) and the members frame with the
    picture, then a message frame that carries it. Fails if the change waits for a reload."""
    agent = session(broker)
    join(agent)
    sock = ws_connect(broker, cookie_of(broker.web))
    try:
        sock.send(json.dumps({"t": "hello", "rooms": ["#build"], "after": {}}))

        def frame(want: Any) -> dict[str, Any]:
            while True:
                got = json.loads(sock.recv(timeout=10))
                if want(got):
                    return got

        frame(lambda f: f.get("t") == "members")
        assert upload(broker).status_code == 200
        frame(lambda f: f.get("t") == "icons")
        pid = picture_of(broker)
        frame(lambda f: f.get("t") == "members" and f["members"][0].get("look") == {"picture": pid})
        say(agent, "live line")
        got = frame(lambda f: f.get("t") == "msg" and f["msg"]["text"] == "live line")
        assert got["msg"]["look"] == {"picture": pid}
    finally:
        sock.close()


def test_every_surface_carries_the_picture_over_the_colour_and_letters(
    broker: InProcBroker,  # noqa: F811
) -> None:
    """Members, the Inspector, the log and the window around a line, the Mentions filter, pins, Home, Usage
    and a search hit all carry ``look: {picture}`` for an agent with a picture, whatever its colour and
    letters, and have those back after Remove. Fails if one read hands the page the colour instead."""
    agent = session(broker)
    join(agent)
    assert agent.call("hook", THREAD_A, event="UserPromptSubmit", session_id=THREAD_A) is not None
    say(agent, "the parser is done")
    assert broker.web.post(
        "/api/rooms/build/say", json={"text": "hello parser"}, headers=broker.write_headers()
    ).is_success
    say(agent, "@alice is the parser right?")
    first = next(
        m
        for m in broker.web.get("/api/rooms/build/messages").json()["messages"]
        if m["from"] == "planner" and m["kind"] == "chat"
    )
    assert broker.web.post(
        "/api/rooms/build/command", json={"text": f"/pin {first['id']}"}, headers=broker.write_headers()
    ).is_success

    def looks() -> dict[str, list[Any]]:
        who = ("from", "who", "agent", "name")
        return {
            where: [r.get("look") for r in got if next((r[k] for k in who if k in r), None) == "planner"]
            for where, got in every_surface(broker).items()
            if where != "home done"
        }

    assert put(broker, TEAL).status_code == 200
    assert upload(broker).status_code == 200
    want = {"picture": picture_of(broker)}
    got = looks()
    assert all(got.values()), got
    assert all(look == want for seen in got.values() for look in seen), got
    # the Inspector also says what is under the picture, for Change look
    assert broker.web.get("/api/rooms/build/members/planner").json()["own_look"] == TEAL
    assert remove(broker).status_code == 200
    back = looks()
    assert all(look == TEAL for seen in back.values() for look in seen), back


def test_the_same_picture_in_every_room_after_a_restart_and_in_one_joined_later(
    broker: InProcBroker,  # noqa: F811
) -> None:
    """One agent in #build and #docs, and a line in #ops it left: set through #build, every one has it,
    so has a room joined afterwards by a new session of the same agent, and it is still there after the
    broker restarts. The same name on another device has none. Fails if the picture stays in its room, is
    lost by a restart, is not copied by a join, or goes by the name alone."""
    agent = session(broker)
    for room in ("#build", "#docs", "#ops"):
        join(agent, room=room)
        say(agent, f"@alice is the parser in {room} right?", room=room)
    assert agent.call("leave", THREAD_A, room="#ops")["ok"]
    assert upload(broker).status_code == 200
    pid = picture_of(broker)
    want = {"picture": pid}
    seen = seen_in(broker, "docs")
    assert seen["member"] == [want] and seen["lines"] == [want] and seen["usage"] == [want]
    left = broker.web.get("/api/rooms/ops/messages").json()["messages"]
    assert [m.get("look") for m in left if m["from"] == "planner" and m["kind"] == "chat"] == [want]

    join(session(broker), THREAD_B, room="#qa")
    assert picture_of(broker, room="qa") == pid
    join(session(broker, make_token(broker, "desktop")), THREAD_C, room="#web")
    assert "look" not in member(broker, room="web")

    served = broker.web.get(f"/api/agent-pictures/{pid}/light").content
    broker.restart()
    broker.web = broker.web_client()
    assert picture_of(broker) == pid and picture_of(broker, room="docs") == pid
    assert broker.web.get(f"/api/agent-pictures/{pid}/light").content == served == PNG


def test_a_cleared_look_leaves_the_picture_and_a_removed_picture_the_look(
    broker: InProcBroker,  # noqa: F811
) -> None:
    """The two are set and cleared apart: clearing the colour and letters under a picture changes nothing the
    page is sent, and removing the picture then gives the harness's icon. Fails if either wipes the other."""
    join(session(broker))
    assert put(broker, TEAL).status_code == 200 and upload(broker).status_code == 200
    pid = picture_of(broker)
    assert clear(broker).status_code == 200
    assert picture_of(broker) == pid
    assert remove(broker).status_code == 200
    assert "look" not in member(broker)


@pytest.mark.parametrize(
    ("data", "ctype", "status", "code"),
    [
        (pictures.SVG, "image/svg+xml", 415, "svg"),
        (pictures.SVG, "image/png", 415, "svg"),
        (b"GIF89a" + b"\x00" * 40, "image/gif", 415, "not_an_image"),
        (PNG, "image/webp", 400, "mismatch"),
        (PNG[:-7], "image/png", 400, "bad_png"),
        (b"", "image/png", 400, "empty"),
        (pictures.png(513, 8), "image/png", 400, "dimensions"),
        (pictures.png(64, 64, pad=300_000), "image/png", 413, "too_large"),
    ],
)
def test_a_refused_file_changes_nothing(
    broker: InProcBroker,  # noqa: F811
    data: bytes,
    ctype: str,
    status: int,
    code: str,
) -> None:
    """An avatar's check and limits, with its codes and sentences: nothing is stored, no id is given, nothing
    is logged or sent. Fails if a picture is taken that an avatar upload refuses."""
    join(session(broker))
    frames, icons = frames_sent(broker), icons_frames(broker)
    r = upload(broker, data, ctype=ctype)
    assert (r.status_code, r.json()["error"]) == (status, code), r.text
    headers = {**broker.write_headers(), "Content-Type": ctype}
    same = broker.web.put("/api/agent-icons/codex/light", content=data, headers=headers)
    assert (same.status_code, same.json()) == (r.status_code, r.json())
    assert stored(broker) == [] and held(broker) == set() and events(broker) == []
    assert frames == [] and icons == []


def test_a_streamed_body_is_cut_at_the_cap(broker: InProcBroker) -> None:  # noqa: F811
    """A body with no Content-Length is read only up to the cap, and the rest is never taken. The app is
    called with no server between, so a chunk is made only when the route asks for one, and they are counted.
    Fails if the route reads the body whole before it judges it: the answer is the same 413, 4 MB later."""
    join(session(broker))
    made: list[int] = []

    async def body() -> AsyncIterator[bytes]:
        for _ in range(64):
            made.append(65536)
            yield b"\x00" * 65536

    async def send() -> httpx.Response:
        app = httpx.ASGITransport(app=broker.app)
        headers = {**broker.write_headers(), "Content-Type": "image/png"}
        async with httpx.AsyncClient(transport=app, base_url=broker.base, cookies=broker.web.cookies) as c:
            r = await c.put(f"{PICTURE}/light", content=body(), headers=headers)
            assert "content-length" not in r.request.headers
            return r

    assert broker.loop is not None
    r = asyncio.run_coroutine_threadsafe(send(), broker.loop).result(60)
    assert (r.status_code, r.json()["error"]) == (413, "too_large"), r.text
    assert sum(made) <= agent_icons.MAX_BYTES + 65536
    assert stored(broker) == [] and held(broker) == set()


def test_a_room_the_agent_has_left_hears_of_it_too(broker: InProcBroker) -> None:  # noqa: F811
    """planner has left #build and is in #docs: each change, of the picture and of the colour and letters
    under it, sends #docs a members frame and #build a ``look`` frame with what its old lines show from then
    on, and a repeat sends neither. Fails if a page that sees only #build is told nothing: a removed
    picture's tiles there would be empty, since the stylesheet has lost the rule."""
    agent = session(broker)
    join(agent)
    say(agent, "done here")
    join(agent, room="#docs")
    assert agent.call("leave", THREAD_A, room="#build")["ok"]
    docs = "/api/rooms/docs/members/planner/picture"
    looks: list[tuple[str | None, Any]] = []

    def spy() -> None:
        real = broker.state.hub.publish

        def record(kind: str, room: str | None, data: dict[str, Any]) -> int:
            if kind == "look":
                looks.append((room, data["agent"]))
            return real(kind, room, data)

        broker.state.hub.publish = record

    broker.on_loop(spy)
    frames = frames_sent(broker)
    who = {"name": "planner", "host": "laptop", "harness": "codex"}

    def told(look: dict[str, str] | None) -> None:
        assert frames == ["#docs"]
        assert looks == [("#build", who if look is None else {**who, "look": look})]
        frames.clear()
        looks.clear()

    assert upload(broker, path=docs).status_code == 200
    pid = picture_of(broker, room="docs")
    assert pid
    told({"picture": pid})
    assert upload(broker, path=docs).status_code == 200  # the same file again
    assert frames == [] and looks == []
    assert put(broker, TEAL, "/api/rooms/docs/members/planner/look").status_code == 200
    told({"picture": pid})  # the picture still covers it
    assert remove(broker, docs).status_code == 200
    told(TEAL)
    line = broker.web.get("/api/rooms/build/messages").json()["messages"]
    assert next(x for x in line if x["text"] == "done here")["look"] == TEAL  # as a reload shows it


def test_who_and_what_else_is_refused_changes_nothing(broker: InProcBroker) -> None:  # noqa: F811
    """An unknown agent, a person's name, an unknown room or scheme is a 404; a request without the page's own
    Origin and header, or signed out, is refused. A refused removal leaves the picture. Fails if any of them
    stores, removes or serves a file."""
    join(session(broker))
    for path in (
        "/api/rooms/build/members/nobody/picture",
        "/api/rooms/build/members/alice/picture",
        "/api/rooms/nowhere/members/planner/picture",
    ):
        assert upload(broker, path=path).status_code == 404, path
        assert remove(broker, path).status_code == 404, path
    assert upload(broker, scheme="sepia").status_code == 404
    assert broker.web.put(f"{PICTURE}/light", content=PNG).status_code == 403  # no Origin, no header
    with httpx.Client(base_url=broker.origin, headers=broker.write_headers()) as out:
        assert out.put(f"{PICTURE}/light", content=PNG).status_code == 401
        assert out.delete(PICTURE).status_code == 401
    assert stored(broker) == [] and held(broker) == set() and events(broker) == []

    assert upload(broker).status_code == 200
    pid = picture_of(broker)
    assert broker.web.delete(PICTURE).status_code == 403
    with httpx.Client(base_url=broker.origin, headers=broker.write_headers()) as out:
        assert out.delete(PICTURE).status_code == 401
        assert out.get(f"/api/agent-pictures/{pid}/light").status_code == 401
    assert stored(broker) == [(pid, "light")]
    for url in (
        f"/api/agent-pictures/{'0' * 32}/light",
        f"/api/agent-pictures/{pid.upper()}/light",
        f"/api/agent-pictures/{pid}/sepia",
        "/api/agent-pictures/nope/light",
    ):
        assert broker.web.get(url).status_code == 404, url


def test_a_hundred_agents_may_have_a_picture_and_one_more_may_not(
    broker: InProcBroker,  # noqa: F811
) -> None:
    """With 99 other agents' pictures stored, this agent's is the hundredth; a second agent's is a 409 with a
    sentence, and nothing of it is stored; the first can still replace and add to its own. Fails if the cap is
    off by one, counts files instead of agents, or refuses a change to a picture already there."""
    join(session(broker))
    join(session(broker), THREAD_B, "helper")

    def fill() -> None:
        for i in range(99):
            for scheme in ("light", "dark"):
                broker.state.store.agent_picture_set(f"{i:032x}", scheme, "image/png", PNG, 1, 1, "0" * 64)

    broker.on_loop(fill)
    assert upload(broker).status_code == 200
    other = "/api/rooms/build/members/helper/picture"
    r = upload(broker, path=other)
    assert r.status_code == 409 and r.json()["error"] == "conflict", r.text
    assert r.json()["message"] == "100 agents have a picture already, which is the most: remove one first"
    assert "look" not in member(broker, "helper") and len(held(broker)) == 1
    assert len({i for i, _ in stored(broker)}) == 100
    assert upload(broker, PNG_DARK, "dark").status_code == 200
    assert remove(broker).status_code == 200
    assert upload(broker, path=other).status_code == 200


def test_the_sheet_has_rules_for_each_picture_and_names_no_agent_or_room(
    broker: InProcBroker,  # noqa: F811
) -> None:
    """``/api/agent-icons.css`` gains ``.avatar.p-<id>`` rules, light and dark, whose addresses carry the
    file's current ``v``; a replaced image changes the address; a removed one goes. No agent or room name is
    in it. Fails if the page has nothing to draw, or keeps showing the old bytes."""
    join(session(broker))
    sheet = lambda: broker.web.get("/api/agent-icons.css").text  # noqa: E731
    assert "agent-pictures" not in sheet()
    v1 = upload(broker).json()["v"]
    pid = picture_of(broker)
    one = sheet()
    url = f"url('/api/agent-pictures/{pid}/light?v={v1}')"
    assert one.count(url) == 4  # the tile's light and two dark cases, and the dialog's preview
    assert f".avatar.p-{pid} {{ background-color: transparent;" in one
    assert "planner" not in one and "build" not in one
    v2 = upload(broker, PNG_DARK).json()["v"]
    assert v2 != v1 and f"?v={v2}" in sheet() and f"?v={v1}" not in sheet()
    assert remove(broker).status_code == 200
    assert "agent-pictures" not in sheet() and pid not in sheet()


def test_nothing_an_agent_is_sent_mentions_it(broker: InProcBroker) -> None:  # noqa: F811
    """No tool, join text, who(), read(), search or hook answer says the picture's id or that there is one,
    and no tool or command sets it. Fails if it reaches what an agent reads."""
    agent = session(broker)
    said = [join(agent)]
    say(agent, "hello parser")
    assert upload(broker).status_code == 200
    pid = picture_of(broker)
    peer = session(broker)
    said.append(join(peer, THREAD_B, "helper"))
    assert broker.web.post(
        "/api/rooms/build/say", json={"text": "@planner @helper go"}, headers=broker.write_headers()
    ).is_success
    for tool, args in (
        ("who", {"room": "#build"}),
        ("read", {"room": "#build"}),
        ("read", {"room": "#build", "before": 10_000}),
        ("search", {"query": "parser"}),
        ("rooms", {}),
        ("join", {"room": "#build", "screen_name": "helper"}),
    ):
        said.append(peer.raw(tool, THREAD_B, **args).text)
    said.append(json.dumps(agent.call("hook", THREAD_A, event="UserPromptSubmit", session_id=THREAD_A)))
    assert broker.web.post(
        "/api/rooms/build/command", json={"text": "/who"}, headers=broker.write_headers()
    ).is_success
    said.append(json.dumps(broker.web.get("/api/rooms/build/messages").json()["messages"][-1]))
    assert not any(t for t in peer.tools() if "picture" in t or "look" in t)
    text = "\n".join(said)
    assert pid and pid not in text and '"picture"' not in text and "agent-pictures" not in text


def test_only_an_admin_and_only_someone_who_can_see_a_room_of_the_agents(hosted: InProcBroker) -> None:
    """bob's agent is only in bob's private #secret. Bob, not an admin, is refused before his file is judged.
    The admin, who is not in #secret, gets the words of a room that doesn't exist, and for the picture bob's
    broker holds the same 404 as for an id that never was. Once the agent is in a public room too, the admin
    can set and everyone signed in is served. Fails if a private room's agent's picture reaches someone who
    can see none of its rooms, or a person who can't upload an avatar can set one."""
    admin = set_up(hosted)
    bob = join_as_bob(hosted, admin)
    agent = None
    try:
        assert bob.post("/api/rooms", {"name": "#secret", "private": True}).status_code == 200
        assert admin.post("/api/rooms", {"name": "#build"}).status_code == 200
        person = hosted.on_loop(hosted.state.store.person_named, "bob")
        agent = Codex(hosted, make_token(hosted, "laptop", person.id))
        url = f"http://127.0.0.1:{hosted.port}"
        agent.c = httpx.Client(base_url=url, timeout=30.0, headers={"host": HOSTED})
        assert agent.start().status_code == 200
        join(agent, room="#secret")

        def call(who: Any, method: str, path: str, data: bytes | None = None) -> httpx.Response:
            headers = {**who.headers(True), "Content-Type": "image/png"}
            r = who.c.request(method, path, content=data, headers=headers)
            who.take(r)
            return r

        public = "/api/rooms/build/members/planner/picture"
        private = "/api/rooms/secret/members/planner/picture"
        for method, path, data in (
            ("PUT", f"{public}/light", PNG),
            ("PUT", f"{private}/light", b"not a picture"),
            ("DELETE", private, None),
        ):
            r = call(bob, method, path, data)
            assert (r.status_code, r.json()["error"]) == (403, "forbidden"), r.text
        for method, path, data in (("PUT", f"{private}/light", PNG), ("DELETE", private, None)):
            r = call(admin, method, path, data)
            assert (r.status_code, r.json()) == (
                404,
                {"error": "not_found", "message": "no such room: #secret"},
            ), r.text
        assert stored(hosted) == []

        # a picture the private room's agent already has (set while an admin could see it)
        pid = "a" * 32

        def plant() -> None:
            store = hosted.state.store
            store.set_picture("planner", "codex", "laptop", pid)
            store.agent_picture_set(pid, "light", "image/png", PNG, 64, 48, "0" * 64)

        hosted.on_loop(plant)
        theirs = call(bob, "GET", f"/api/agent-pictures/{pid}/light")
        assert theirs.status_code == 200 and theirs.content == PNG
        hidden = call(admin, "GET", f"/api/agent-pictures/{pid}/light")
        never = call(admin, "GET", f"/api/agent-pictures/{'b' * 32}/light")
        assert (hidden.status_code, hidden.content) == (never.status_code, never.content)
        assert hidden.status_code == 404
        # whoever has a copy is asked again: a known ETag doesn't get past the room's check
        known = {**admin.headers(True), "If-None-Match": theirs.headers["etag"]}
        assert admin.c.get(f"/api/agent-pictures/{pid}/light", headers=known).status_code == 404

        join(agent, room="#build")  # a public room: now anyone signed in may see it there
        assert call(admin, "GET", f"/api/agent-pictures/{pid}/light").content == PNG
        assert call(admin, "PUT", f"{public}/dark", PNG_DARK).status_code == 200
        assert call(bob, "GET", f"/api/agent-pictures/{pid}/dark").content == PNG_DARK
        # a room it has left still counts
        assert agent.call("leave", THREAD_A, room="#build")["ok"]
        assert call(admin, "GET", f"/api/agent-pictures/{pid}/light").status_code == 200
    finally:
        if agent is not None:
            agent.c.close()
        bob.close()
        admin.close()


# ------------------------------------------------------- a cloud connection's agents share one (#1296)
CHAT = "/api/rooms/build/members/chat/picture"
BUILDER = "/api/rooms/build/members/builder/picture"


def named(clients: list[Cloud], b: InProcBroker, token: str, name: str, room: str = "#build") -> Cloud:
    """A new connection of the cloud token, joined as ``name``."""
    c = Cloud(b, token)
    clients.append(c)
    assert c.start().call("join", room=room, screen_name=name)["ok"]
    return c


@pytest.fixture
def connection(broker: InProcBroker) -> Iterator[Any]:  # noqa: F811
    """Join a named agent of one cloud token; each call is a new connection."""
    admin_switch(broker, True)
    token = make_cloud_token(broker, "phone-chat", cloud=True)
    clients: list[Cloud] = []
    yield lambda name, room="#build": named(clients, broker, token, name, room)
    for c in clients:
        c.close()


def image(b: InProcBroker, pid: str, scheme: str) -> tuple[int, bytes]:
    r = b.web.get(f"/api/agent-pictures/{pid}/{scheme}")
    return r.status_code, r.content if r.status_code == 200 else b""


def test_a_second_named_agent_starts_with_the_connections_picture(
    broker: InProcBroker,  # noqa: F811
    connection: Any,
) -> None:
    """One cloud token, a picture on its first agent: a second name shows it in Members and on its first
    line, and still after a restart. Fails if it starts with the grey tile."""
    connection("chat")
    assert upload(broker, path=CHAT).status_code == 200
    pid = picture_of(broker, "chat")
    builder = connection("builder")
    assert builder.call("say", room="#build", text="taking it")["ok"]

    def seen() -> list[Any]:
        msgs = broker.web.get("/api/rooms/build/messages").json()["messages"]
        line = next(m for m in msgs if m["text"] == "taking it")
        return [member(broker, "builder").get("look"), line.get("look")]

    assert seen() == [{"picture": pid}] * 2
    broker.restart()
    broker.web = broker.web_client()
    assert seen() == [{"picture": pid}] * 2


def test_a_change_to_a_shared_picture_changes_that_agent_only(
    broker: InProcBroker,  # noqa: F811
    connection: Any,
) -> None:
    """chat and builder share an id. The file they have already writes nothing. Another light image for chat
    gives chat a new id with that file and its old dark one; builder keeps its id and both its files. Fails
    if builder's tile changes, chat loses its other image, or a repeat gives a new id."""
    connection("chat")
    assert upload(broker, path=CHAT).status_code == 200
    assert upload(broker, WEBP, "dark", CHAT, "image/webp").status_code == 200
    old = picture_of(broker, "chat")
    connection("builder")
    assert old and picture_of(broker, "builder") == old

    frames, icons, before = frames_sent(broker), icons_frames(broker), len(events(broker))
    assert upload(broker, path=CHAT).status_code == 200  # the same file again
    assert picture_of(broker, "chat") == old and stored(broker) == [(old, "light"), (old, "dark")]
    assert frames == [] and icons == [] and len(events(broker)) == before

    assert upload(broker, PNG_DARK, path=CHAT).status_code == 200
    new = picture_of(broker, "chat")
    assert new and new != old and picture_of(broker, "builder") == old
    assert image(broker, new, "light") == (200, PNG_DARK) and image(broker, new, "dark") == (200, WEBP)
    assert image(broker, old, "light") == (200, PNG) and image(broker, old, "dark") == (200, WEBP)
    assert icons == ["icons"] and len(events(broker)) == before + 1

    # chat's is its own now: a further change stays under its id
    assert upload(broker, PNG, "dark", CHAT).status_code == 200
    assert picture_of(broker, "chat") == new and image(broker, old, "dark") == (200, WEBP)


def test_the_cap_refuses_a_change_that_would_need_one_more_picture(
    broker: InProcBroker,  # noqa: F811
    connection: Any,
) -> None:
    """With 100 pictures, one of them shared by two agents, a new image for one would be the 101st: the same
    409, and nothing changes. Fails if the cap is only checked for an agent with no picture."""
    connection("chat")
    assert upload(broker, path=CHAT).status_code == 200
    connection("builder")
    pid = picture_of(broker, "chat")

    def fill() -> None:
        for i in range(99):
            broker.state.store.agent_picture_set(f"{i:032x}", "light", "image/png", PNG, 1, 1, "0" * 64)

    broker.on_loop(fill)
    files, logged = stored(broker), events(broker)
    r = upload(broker, PNG_DARK, path=CHAT)
    assert r.status_code == 409 and r.json()["error"] == "conflict", r.text
    assert r.json()["message"] == "100 agents have a picture already, which is the most: remove one first"
    assert picture_of(broker, "chat") == pid and picture_of(broker, "builder") == pid
    assert stored(broker) == files and events(broker) == logged and image(broker, pid, "light") == (200, PNG)


def test_removing_a_shared_picture_from_one_agent_keeps_it_for_the_other(
    broker: InProcBroker,  # noqa: F811
    connection: Any,
) -> None:
    """Remove on one of two leaves the other's image loading; on the last it deletes the files. Fails if
    Remove takes the other's image, or leaves a file nobody has."""
    connection("chat")
    assert upload(broker, path=CHAT).status_code == 200
    connection("builder")
    pid = picture_of(broker, "chat")
    assert pid
    assert remove(broker, CHAT).status_code == 200
    assert "look" not in member(broker, "chat") and picture_of(broker, "builder") == pid
    assert image(broker, pid, "light") == (200, PNG)
    assert remove(broker, BUILDER).status_code == 200
    assert stored(broker) == [] and image(broker, pid, "light") == (404, b"")


def test_a_shared_picture_is_served_to_whoever_sees_a_room_of_either_agent(hosted: InProcBroker) -> None:
    """bob's cloud agent chat is only in bob's private #secret: the admin, who sees no room of its, gets a
    404. builder, on the same connection, then joins public #build with the same picture, and the admin, who
    sees only that room, may load it. Fails if the rooms of one agent with the id alone decide."""
    admin = set_up(hosted)
    bob = join_as_bob(hosted, admin)
    clients: list[Cloud] = []
    try:
        assert bob.post("/api/rooms", {"name": "#secret", "private": True}).status_code == 200
        assert admin.post("/api/rooms", {"name": "#build"}).status_code == 200
        admin_switch(hosted, True)
        person = hosted.on_loop(hosted.state.store.person_named, "bob")
        token = make_cloud_token(hosted, "phone-chat", cloud=True, person=person.id)

        def joined(name: str, room: str) -> None:
            c = Cloud(hosted, token)
            url = f"http://127.0.0.1:{hosted.port}"
            c.c = httpx.Client(base_url=url, timeout=30.0, headers={"host": HOSTED})
            clients.append(c)
            assert c.start().call("join", room=room, screen_name=name)["ok"]

        joined("chat", "#secret")
        pid = "c" * 32

        def plant() -> None:
            store = hosted.state.store
            store.set_picture("chat", "cloud", "phone-chat", pid)
            store.agent_picture_set(pid, "light", "image/png", PNG, 64, 48, "0" * 64)

        hosted.on_loop(plant)
        url = f"/api/agent-pictures/{pid}/light"
        assert admin.c.get(url, headers=admin.headers(True)).status_code == 404
        joined("builder", "#build")
        got = admin.c.get(url, headers=admin.headers(True))
        assert (got.status_code, got.content) == (200, PNG)
        members = admin.c.get("/api/rooms/build/members", headers=admin.headers(True)).json()["members"]
        assert [m.get("look") for m in members] == [{"picture": pid}]
    finally:
        for c in clients:
            c.close()
        bob.close()
        admin.close()
