"""An agent's colour and letters over the web API (#1281, DESIGN.md §29.12): an admin sets, changes and
clears them for one agent (its name, harness and device) through any room it is in, and every room has them;
every place the page is sent the agent carries ``look``; a restart keeps it and another agent has none; and
nothing an agent is sent mentions it.

The agents are Codex sessions over HTTPS (``test_agents_http``), and the hosted broker's people are
``test_people``'s."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from conftest import InProcBroker, cookie_of, ws_connect
from test_agents_http import HOSTED, THREAD_A, THREAD_B, Codex, make_token
from test_agents_http_claude import Claude
from test_people import join_as_bob, set_up
from test_public_url import ws as public_ws

from switchboard.config import Config
from switchboard.models import session_key as make_session_key

pytest_plugins = ("test_people",)  # makes its hosted fixture available to this module

FAST = Config(human_name="alice").with_delivery(quiet_s=0.0, max_hold_s=0.0, rate_limit_s=0)
CODE = re.compile(r"\byk:j[0-9a-f]{16}\b")
TEAL = {"color": "teal", "letters": "QZ"}
PINK = {"color": "pink", "letters": "P"}
THREAD_C = "33333333-3333-4333-8333-333333333333"  # a third Codex thread: one on another device
PATH = "/api/rooms/build/members/planner/look"


@pytest.fixture
def broker(tmp_home) -> Iterator[InProcBroker]:
    b = InProcBroker(tmp_home, FAST).start()
    web = b.web_client()
    for room in ("#build", "#docs", "#ops", "#qa", "#web"):
        assert web.post("/api/rooms", json={"name": room}, headers=b.write_headers()).status_code == 200
    b.web = web
    b.token = make_token(b, "laptop")
    b.agents = []
    yield b
    for a in b.agents:
        a.c.close()
    web.close()
    b.stop()


def session(b: InProcBroker, token: str | None = None) -> Codex:
    c = Codex(b, token or b.token)
    assert c.start().status_code == 200
    b.agents.append(c)
    return c


def say(c: Codex, text: str, thread: str = THREAD_A, room: str = "#build") -> None:
    """The line is posted now: whatever is unread is read first, or the say waits behind it."""
    assert c.call("read", thread, room=room)["ok"]
    r = c.call("say", thread, room=room, text=text)
    assert r["ok"] and r["posted_id"], r


def join(c: Codex, thread: str = THREAD_A, name: str = "planner", room: str = "#build", **kw: Any) -> str:
    r = c.call("join", thread, room=room, screen_name=name, **kw)
    assert r["ok"], r
    return r["text"]


def put(b: InProcBroker, body: Any, path: str = PATH) -> httpx.Response:
    return b.web.put(path, content=json.dumps(body), headers=b.write_headers())


def clear(b: InProcBroker, path: str = PATH) -> httpx.Response:
    return b.web.delete(path, headers=b.write_headers())


def member(b: InProcBroker, name: str = "planner", room: str = "build") -> dict[str, Any]:
    got = b.web.get(f"/api/rooms/{room}/members").json()["members"]
    return next(m for m in got if m["name"] == name)


def events(b: InProcBroker) -> list[dict[str, Any]]:
    evs = b.on_loop(lambda: b.state.store.recent_events(kinds=["look"], limit=50))
    return [e.data for e in reversed(evs)]


def frames_sent(b: InProcBroker) -> list[str]:
    """The rooms a ``members`` frame was asked for from here on."""
    seen: list[str] = []

    def spy() -> None:
        real = b.state.hub.members_changed

        def record(room: str) -> None:
            seen.append(room)
            real(room)

        b.state.hub.members_changed = record

    b.on_loop(spy)
    return seen


def test_set_change_clear_and_the_same_again(broker: InProcBroker) -> None:
    """Each real change is stored, logged as a ``look`` event with who, which agent, old and new, and sent on
    the members frame; letters are kept in upper case. Setting what is already set, or clearing none, is
    a 200 with no event and no frame. Fails if a repeat logs or redraws, or a change doesn't."""
    join(session(broker))
    assert "look" not in member(broker)
    frames = frames_sent(broker)
    r = put(broker, {"color": "teal", "letters": "qz"})
    assert (r.status_code, r.json()) == (200, {"look": TEAL})
    assert member(broker)["look"] == TEAL and frames == ["#build"]
    assert put(broker, TEAL).status_code == 200
    assert frames == ["#build"] and len(events(broker)) == 1
    assert put(broker, {"color": "red", "letters": "Q"}).status_code == 200
    assert member(broker)["look"] == {"color": "red", "letters": "Q"}
    assert (clear(broker).status_code, clear(broker).status_code) == (200, 200)
    assert "look" not in member(broker) and frames == ["#build"] * 3
    assert events(broker) == [
        {"by": "alice", "agent": "planner", "old": None, "new": "teal:QZ"},
        {"by": "alice", "agent": "planner", "old": "teal:QZ", "new": "red:Q"},
        {"by": "alice", "agent": "planner", "old": "red:Q", "new": None},
    ]


def test_a_page_hears_of_the_change_on_the_members_frame(broker: InProcBroker) -> None:
    """A second page's socket gets the members frame with the look, then a message frame that carries it.
    Fails if the change waits for a reload, or a live line lacks the field."""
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
        assert put(broker, TEAL).status_code == 200
        frame(lambda f: f.get("t") == "members" and f["members"][0].get("look") == TEAL)
        say(agent, "live line")
        got = frame(lambda f: f.get("t") == "msg" and f["msg"]["text"] == "live line")
        assert got["msg"]["look"] == TEAL
    finally:
        sock.close()


@pytest.mark.parametrize(
    "body",
    [
        {"color": "gold", "letters": "A"},
        {"color": "teal", "letters": "ABC"},
        {"color": "teal", "letters": ""},
        {"color": "teal", "letters": "<b"},
        {"color": "teal"},
        {},
        ["teal", "A"],
    ],
)
def test_a_wrong_value_is_a_400_that_says_what_to_send(broker: InProcBroker, body: Any) -> None:
    """Fails if a value outside the list or the letters is stored, or answers with anything but a 400 and a
    sentence the dialog can show."""
    join(session(broker))
    r = put(broker, body)
    assert r.status_code == 400 and r.json()["error"] == "bad_request" and r.json()["message"], r.text
    assert "look" not in member(broker) and events(broker) == []


def test_an_unknown_agent_a_person_and_a_request_from_elsewhere_change_nothing(broker: InProcBroker) -> None:
    """A name no agent in the room has (a person's too) is a 404; a request without the page's own Origin and
    header, or signed out, is refused. Fails if a look lands on anything but an agent in the room, or another
    site's script could set one."""
    join(session(broker))
    for name in ("nobody", "alice"):
        r = put(broker, TEAL, f"/api/rooms/build/members/{name}/look")
        assert (r.status_code, r.json()["error"]) == (404, "not_found"), r.text
    assert put(broker, TEAL, "/api/rooms/nowhere/members/planner/look").status_code == 404
    assert broker.web.put(PATH, json=TEAL).status_code == 403  # no X-Switchboard, no Origin
    with httpx.Client(base_url=broker.origin, headers=broker.write_headers()) as out:
        assert out.put(PATH, json=TEAL).status_code == 401
        assert out.delete(PATH).status_code == 401
    big = put(broker, {**TEAL, "pad": "x" * 200_000})
    assert big.status_code in (400, 413), big.status_code
    assert "look" not in member(broker) and events(broker) == []


def every_surface(b: InProcBroker) -> dict[str, list[dict[str, Any]]]:
    """Each place the page is sent the agent ``planner``, as the rows that name it."""
    get = lambda path, **params: b.web.get(path, params=params or None).json()  # noqa: E731
    messages = get("/api/rooms/build/messages")["messages"]
    mine = [m for m in messages if m["from"] == "planner" and m["kind"] == "chat"]
    room = next(r for r in get("/api/rooms")["rooms"] if r["name"] == "#build")
    home = get("/api/home")
    return {
        "members": [member(b)],
        "inspector": [get("/api/rooms/build/members/planner")["member"]],
        "messages": mine,
        "around": get("/api/rooms/build/messages", around=mine[0]["id"])["messages"][-2:],
        "mentions": get("/api/rooms/build/filter", show="mentions")["messages"],
        "pins": room["pins"],
        "home waiting": [c for c in home["waiting"] if c["kind"] == "question"],
        "home done": [c for c in home["done"] if c["kind"] == "turn"],
        "home live": [c for c in home["live"] if c["kind"] == "agent"],
        "home agents": [a for a in home["agents"] if a["name"] == "planner"],
        "usage": [a for a in get("/api/usage")["agents"] if a["name"] == "planner"],
        "search": get("/api/search", q="parser")["hits"],
    }


def test_every_surface_carries_the_look_and_none_of_them_when_it_is_not_set(broker: InProcBroker) -> None:
    """Members, the Inspector, the loaded log and the window around a line, the Mentions filter, pins, Home's
    cards and rows, the Usage page and a search hit all carry ``look`` when it is set and no such key when it
    is not; a person's line never has one. Fails if one of the reads dropped its join."""
    agent = session(broker)
    join(agent)
    assert agent.call("hook", THREAD_A, event="UserPromptSubmit", session_id=THREAD_A) is not None
    say(agent, "the parser is done")
    # a second agent's line is Home's "done" card for it, since planner's newest line is a question
    other = session(broker)
    join(other, THREAD_B, "helper")
    assert put(broker, {"color": "blue", "letters": "H"}, "/api/rooms/build/members/helper/look").is_success
    assert broker.web.post(
        "/api/rooms/build/say", json={"text": "hello parser"}, headers=broker.write_headers()
    ).is_success
    say(agent, "@alice is the parser right?")
    assert agent.call("say", THREAD_A, room="#docs", text="not joined here")["ok"] is False
    first = next(
        m for m in broker.web.get("/api/rooms/build/messages").json()["messages"] if m["from"] == "planner"
        and m["kind"] == "chat"
    )  # fmt: skip
    command = {"text": f"/pin {first['id']}"}
    assert broker.web.post(
        "/api/rooms/build/command", json=command, headers=broker.write_headers()
    ).is_success

    def rows(name: str) -> dict[str, list[dict[str, Any]]]:
        """The rows of each surface that are the agent ``name``'s: every surface but the done cards (the next
        test's) has at least one of planner's."""
        who = ("from", "who", "agent", "name")
        return {
            where: [r for r in got if next((r[k] for k in who if k in r), None) == name]
            for where, got in every_surface(broker).items()
            if where != "home done"
        }

    for where, got in rows("planner").items():
        assert got, where
        assert all("look" not in r for r in got), (where, got)
    assert put(broker, TEAL).status_code == 200
    for where, got in rows("planner").items():
        assert got, where
        assert all(r.get("look") == TEAL for r in got), (where, got)
    people = broker.web.get("/api/rooms/build/messages").json()["messages"]
    assert all("look" not in m for m in people if m["sender_kind"] != "agent")


def test_a_finished_turn_card_and_a_reviewer_row_carry_the_look(broker: InProcBroker) -> None:
    """Home's "done" card of an agent's last line, and the Usage page's reviewer rows, say the look too. Fails
    if the turn card or the review figures keep the harness alone."""
    agent = session(broker)
    join(agent)
    say(agent, "parser finished")

    def turns() -> list[dict[str, Any]]:
        return [c for c in broker.web.get("/api/home").json()["done"] if c["kind"] == "turn"]

    assert [c["who"] for c in turns()] == ["planner"] and "look" not in turns()[0]
    assert put(broker, TEAL).status_code == 200
    assert turns()[0]["look"] == TEAL
    # a review board in a room the look was not set through: the reviewer's row there
    join(agent, room="#docs")
    board = dict(room="#docs", action="open", url="https://example.com/shop/pull/7", head="4f2c9e1a7b30")
    assert agent.call("review", THREAD_A, **board)["ok"]
    assert agent.call("review", THREAD_A, room="#docs", action="raise", title="Discount after tax")["ok"]
    rows = broker.web.get("/api/usage").json()["reviews"]["agents"]
    assert [(r["room"], r["name"], r.get("look")) for r in rows] == [("#docs", "planner", TEAL)]


def test_a_restart_keeps_the_look_and_a_new_holder_of_the_name_has_none(broker: InProcBroker) -> None:
    """A new session that takes the name back with its join code keeps the look, and the lines from before
    match; setting it again changes the old lines too. Once it has left, an agent on another harness's or a
    new name's join gets none. Fails if a restart loses the colour, or the next holder inherits it."""
    old = session(broker)
    code = CODE.search(join(old)).group(0)
    say(old, "before the restart")
    assert put(broker, TEAL).status_code == 200
    assert old.call("leave", THREAD_A, room="#build")["ok"]
    new = session(broker)
    join(new, THREAD_B, resume=code)
    assert member(broker)["look"] == TEAL
    say(new, "after the restart", THREAD_B)
    assert put(broker, {"color": "pink", "letters": "P"}).status_code == 200
    lines = broker.web.get("/api/rooms/build/messages").json()["messages"]
    said = {m["text"]: m.get("look") for m in lines if m["kind"] == "chat"}
    pink = {"color": "pink", "letters": "P"}
    assert said == {"before the restart": pink, "after the restart": pink}


def test_the_same_session_back_keeps_it_and_another_name_has_none(broker: InProcBroker) -> None:
    """The same session leaving and joining again as the same name is the same agent, so it keeps the look.
    Another session can't take the name without the code, and neither it under another name nor the same
    session under a new one picks the look up. Fails if a fresh join is born with a colour."""
    agent = session(broker)
    join(agent)
    assert put(broker, TEAL).status_code == 200
    assert agent.call("leave", THREAD_A, room="#build")["ok"]
    join(agent)
    assert member(broker)["look"] == TEAL
    other = session(broker)
    r = other.call("join", THREAD_B, room="#build", screen_name="planner")
    assert r["ok"] is False and r["code"] == "name_taken"
    join(other, THREAD_B, "planner-2")
    assert "look" not in member(broker, "planner-2")
    assert agent.call("leave", THREAD_A, room="#build")["ok"]
    join(agent, THREAD_A, "planner-3")
    assert "look" not in member(broker, "planner-3")


def seen_in(b: InProcBroker, room: str) -> dict[str, list[Any]]:
    """Every look ``planner`` is sent with for the room ``room``, surface by surface."""
    get = lambda path, **params: b.web.get(path, params=params or None).json()  # noqa: E731
    lines = [m for m in get(f"/api/rooms/{room}/messages")["messages"] if m["from"] == "planner"]
    home = get("/api/home")
    mine = ("name", "agent", "from", "who")

    def of_planner(rows: list[dict[str, Any]]) -> list[Any]:
        here = [r for r in rows if r.get("room") == f"#{room}"]
        return [r.get("look") for r in here if any(r.get(k) == "planner" for k in mine)]

    return {
        "member": [member(b, room=room).get("look")],
        "lines": [m.get("look") for m in lines if m["kind"] == "chat"],
        "pins": [p.get("look") for r in get("/api/rooms")["rooms"] if r["name"] == f"#{room}"
                 for p in r["pins"]],
        "home cards": of_planner(home["waiting"] + home["done"] + home["live"]),
        "home agents": [a.get("look") for a in home["agents"] if a["name"] == "planner"],
        "usage": of_planner(get("/api/usage")["agents"]),
        "search": [h.get("look") for h in get("/api/search", q="parser")["hits"]
                   if h["room"] == f"#{room}" and h["from"] == "planner"],
    }  # fmt: skip


def test_set_in_one_room_shows_in_every_room_and_cleared_in_another_is_gone_in_the_first(
    broker: InProcBroker,
) -> None:
    """One agent in #build and #docs, with lines from before the change in both, one of them pinned in #docs,
    and lines it left behind in #ops. Set through #build: #docs has it on the member, the lines from before
    and after, its pin, Home, Usage and search, and so do the lines in the room it left. Cleared through
    #docs: gone in #build. Fails if the look stays in the room it was set in."""
    agent = session(broker)
    for room in ("#build", "#docs", "#ops"):
        join(agent, room=room)
        say(agent, f"@alice is the parser in {room} right?", room=room)
    assert agent.call("hook", THREAD_A, event="UserPromptSubmit", session_id=THREAD_A) is not None
    assert agent.call("leave", THREAD_A, room="#ops")["ok"]
    first = next(
        m
        for m in broker.web.get("/api/rooms/docs/messages").json()["messages"]
        if m["from"] == "planner" and m["kind"] == "chat"
    )
    assert broker.web.post(
        "/api/rooms/docs/command", json={"text": f"/pin {first['id']}"}, headers=broker.write_headers()
    ).is_success

    before = seen_in(broker, "docs")
    assert all(before[k] for k in before), before  # every surface has something to carry it
    assert all(look is None for got in before.values() for look in got), before
    assert put(broker, TEAL).status_code == 200
    say(agent, "the parser again, after", room="#docs")
    after = seen_in(broker, "docs")
    assert len(after["lines"]) == 2
    assert all(after[k] and set(map(json.dumps, after[k])) == {json.dumps(TEAL)} for k in after), after
    left = broker.web.get("/api/rooms/ops/messages").json()["messages"]
    assert [m.get("look") for m in left if m["from"] == "planner" and m["kind"] == "chat"] == [TEAL]

    assert clear(broker, PATH.replace("/build/", "/docs/")).status_code == 200
    for room in ("build", "docs"):
        gone = seen_in(broker, room)
        assert all(look is None for got in gone.values() for look in got), (room, gone)


def test_a_new_session_of_the_same_agent_has_it_and_another_agent_has_none(broker: InProcBroker) -> None:
    """The same name, harness and device is the same agent: a session never seen before has the look at its
    first join of another room. The name on another device, on another harness, or another name, is another
    agent and has none. Fails if the join copies by room or session, or by the name alone."""
    join(session(broker))
    assert put(broker, TEAL).status_code == 200
    join(session(broker), THREAD_B, room="#docs")
    assert member(broker, room="docs")["look"] == TEAL
    join(session(broker, make_token(broker, "desktop")), THREAD_C, room="#ops")
    assert "look" not in member(broker, room="ops")
    claude = Claude(broker, broker.token, "11111111-2222-4333-8444-555555555555")
    broker.agents.append(claude)
    assert claude.call("join", room="#qa", screen_name="planner")["ok"]
    assert (member(broker, room="qa")["harness"], member(broker, room="qa").get("look")) == ("claude", None)
    join(session(broker), THREAD_B, "scribe", room="#web")
    assert "look" not in member(broker, "scribe", room="web")


def test_a_cleared_look_comes_back_from_no_old_membership(broker: InProcBroker) -> None:
    """Set while the agent is in two rooms, then it leaves one and the look is cleared. Joining again, that
    room or a new one, and a restart with the resume code, give none. Fails if the clear skips ended
    memberships, so that a later join copies an old row's."""
    agent = session(broker)
    code = CODE.search(join(agent)).group(0)
    join(agent, room="#docs")
    assert put(broker, TEAL).status_code == 200
    assert agent.call("leave", THREAD_A, room="#docs")["ok"]
    assert clear(broker).status_code == 200
    join(agent, room="#docs")
    join(agent, room="#ops")
    for room in ("docs", "ops"):
        assert "look" not in member(broker, room=room), room
    assert agent.call("leave", THREAD_A, room="#build")["ok"]
    new = session(broker)
    join(new, THREAD_B, resume=code)
    assert "look" not in member(broker)


def test_a_restart_or_a_new_session_carries_a_look_set_before_it(broker: InProcBroker) -> None:
    """The look outlives every membership's end: all left, a new session of the same agent joins a room it was
    never in and has it. Fails if only an active membership is copied from."""
    agent = session(broker)
    join(agent)
    assert put(broker, TEAL).status_code == 200
    assert agent.call("leave", THREAD_A, room="#build")["ok"]
    join(session(broker), THREAD_B, room="#web")
    assert member(broker, room="web")["look"] == TEAL


def test_one_event_and_a_frame_to_each_room_the_agent_is_in_now(broker: InProcBroker) -> None:
    """In #build and #docs, gone from #ops, and another agent in #qa: a change made through #docs is one event
    there and a members frame to #build and #docs only; the same again is neither. Fails if a room misses the
    change, a room without the agent is told, or each room logs its own event."""
    agent = session(broker)
    for room in ("#build", "#docs", "#ops"):
        join(agent, room=room)
    assert agent.call("leave", THREAD_A, room="#ops")["ok"]
    join(session(broker), THREAD_B, "helper", room="#qa")
    docs = PATH.replace("/build/", "/docs/")
    frames = frames_sent(broker)
    assert put(broker, TEAL, docs).status_code == 200
    assert sorted(frames) == ["#build", "#docs"]
    logged = broker.on_loop(lambda: broker.state.store.recent_events(kinds=["look"], limit=50))
    there = broker.on_loop(broker.state.store.get_room, "#docs")
    assert [(e.room_id, e.data["new"]) for e in logged] == [(there.id, "teal:QZ")]
    frames.clear()
    assert put(broker, TEAL).status_code == 200  # through the other room: already set
    assert put(broker, TEAL, docs).status_code == 200
    assert frames == [] and len(events(broker)) == 1


def test_the_store_matches_a_name_without_case_and_usage_keeps_an_earlier_holders_look(
    broker: InProcBroker,
) -> None:
    """Names compare without case in the set, the rooms and the join's copy, on both engines. Where another
    harness's session holds the name in a room later, Usage still knows the earlier agent's look. Fails if a
    stored capital is missed, or the newest holder of a name hides an earlier one's look."""

    def work() -> None:
        store = broker.state.store
        room, docs = store.get_room("#build"), store.get_room("#docs")

        def joined(harness: str, sid: str, name: str, room_id: int) -> Any:
            key = make_session_key(harness, "laptop", sid)
            p = store.upsert_participant(harness, key, session_id=sid, host="laptop")
            return store.create_membership(room_id, p.id, name)

        first = joined("codex", "one", "Planner", room.id)
        store.set_look("planner", "codex", "laptop", "teal:QZ")
        assert store.get_membership(first.id).look == "teal:QZ"
        assert store.agent_rooms("PLANNER", "codex", "laptop") == [("#build", True)]
        assert joined("codex", "two", "planner", docs.id).look == "teal:QZ"
        store.end_membership(first.id, "left")
        assert store.agent_rooms("planner", "codex", "laptop") == [("#build", False), ("#docs", True)]
        assert joined("claude", "three", "planner", room.id).look is None
        who, looks = store.usage_agents([room.id])
        assert who[(room.id, "planner")] == ("claude", "laptop")
        assert looks == {("planner", "codex", "laptop"): "teal:QZ"}

    broker.on_loop(work)


def test_homes_agent_row_folds_the_names_one_session_goes_by(broker: InProcBroker) -> None:
    """One session in two rooms under two names is one row of Home's agents, and two agents by the look's rule
    (§29.12): the row shows the look one of its names has, and the harness's icon when the two differ. Fails
    if the row takes its first room's look."""
    agent = session(broker)
    join(agent)
    join(agent, name="scribe", room="#docs")
    other = "/api/rooms/docs/members/scribe/look"

    def row() -> Any:
        agents = broker.web.get("/api/home").json()["agents"]
        assert len(agents) == 1
        return agents[0].get("look")

    for one, two in ((PATH, other), (other, PATH)):
        assert put(broker, TEAL, one).status_code == 200
        assert row() == TEAL
        assert put(broker, TEAL, two).status_code == 200
        assert row() == TEAL
        assert put(broker, PINK, two).status_code == 200
        assert row() is None
        assert (clear(broker, one).status_code, clear(broker, two).status_code) == (200, 200)


def test_nothing_an_agent_is_sent_mentions_it(broker: InProcBroker) -> None:
    """No tool, join text, who(), read(), search, history or hook answer says the colour or the letters, and
    no tool sets them. Fails if the look reaches what an agent reads."""
    agent = session(broker)
    said = [join(agent)]
    say(agent, "hello parser")
    assert put(broker, TEAL).status_code == 200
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
    command = {"text": "/who"}
    assert broker.web.post(
        "/api/rooms/build/command", json=command, headers=broker.write_headers()
    ).is_success
    said.append(json.dumps(broker.web.get("/api/rooms/build/messages").json()["messages"][-1]))
    assert not any(t for t in peer.tools() if "look" in t)
    text = "\n".join(said)
    assert "QZ" not in text and "teal" not in text and '"look"' not in text


def test_only_an_admin_and_only_in_a_room_they_can_see(hosted: InProcBroker) -> None:
    """On a hosted broker bob gets a 403 whatever he sends, before it is judged; the admin gets the words of a
    room that doesn't exist for bob's private room. Fails if a person who can't upload an avatar can set a
    look, or the admin learns a private room's name from the refusal."""
    admin = set_up(hosted)
    bob = join_as_bob(hosted, admin)
    try:
        assert bob.post("/api/rooms", {"name": "#secret", "private": True}).status_code == 200
        assert admin.post("/api/rooms", {"name": "#build"}).status_code == 200
        path = "/api/rooms/build/members/planner/look"

        def call(who: Any, method: str, url: str, body: Any = None) -> Any:
            r = who.c.request(method, url, json=body, headers=who.headers(True))
            who.take(r)
            return r

        for method, body in (("PUT", TEAL), ("PUT", {"color": "nope"}), ("DELETE", None)):
            r = call(bob, method, path, body)
            assert (r.status_code, r.json()["error"]) == (403, "forbidden"), r.text
        for method, body in (("PUT", TEAL), ("DELETE", None)):
            r = call(admin, method, "/api/rooms/secret/members/planner/look", body)
            assert (r.status_code, r.json()) == (
                404,
                {"error": "not_found", "message": "no such room: #secret"},
            ), r.text
        r = call(admin, "PUT", path, TEAL)
        assert r.status_code == 404 and "no agent called planner" in r.json()["message"]
    finally:
        bob.close()
        admin.close()


def test_a_private_room_the_admin_is_not_in_wears_it_and_is_never_named(
    hosted: InProcBroker, caplog: pytest.LogCaptureFixture
) -> None:
    """bob's agent is in #build and in bob's private #secret. The admin sets its look through #build: it
    applies in #secret, and bob, following that room alone, gets the change live. Nothing the admin is
    answered or sent, and nothing logged, names #secret. Fails if the change stops at the rooms the admin
    sees, or tells them of one they don't."""
    admin = set_up(hosted)
    bob = join_as_bob(hosted, admin)
    agent = None
    socks = []
    try:
        assert bob.post("/api/rooms", {"name": "#secret", "private": True}).status_code == 200
        assert admin.post("/api/rooms", {"name": "#build"}).status_code == 200
        person = hosted.on_loop(hosted.state.store.person_named, "bob")
        agent = Codex(hosted, make_token(hosted, "laptop", person.id))
        # the public URL's Host, as its proxy forwards it
        url = f"http://127.0.0.1:{hosted.port}"
        agent.c = httpx.Client(base_url=url, timeout=30.0, headers={"host": HOSTED})
        assert agent.start().status_code == 200
        for room in ("#build", "#secret"):
            join(agent, room=room)
        say(agent, "private line", room="#secret")

        def follow(who: Any, rooms: list[str]) -> Any:
            sock = public_ws(hosted, who.cookies["switchboard_session"])
            socks.append(sock)
            sock.send(json.dumps({"t": "hello", "rooms": rooms, "after": {}}))
            return sock

        def until(sock: Any, want: Any) -> tuple[dict[str, Any], list[str]]:
            seen: list[str] = []
            while True:
                raw = sock.recv(timeout=10)
                seen.append(raw)
                got = json.loads(raw)
                if want(got):
                    return got, seen

        members_of = lambda room: lambda f: f.get("t") == "members" and f.get("room") == room  # noqa: E731
        theirs = follow(bob, ["#secret"])
        until(theirs, members_of("#secret"))
        mine = follow(admin, ["#build", "#secret"])
        until(mine, members_of("#build"))

        def look_of(f: dict[str, Any]) -> Any:
            return next(m for m in f["members"] if m["name"] == "planner").get("look")

        caplog.clear()
        caplog.set_level("DEBUG", logger="switchboard")
        path = "/api/rooms/build/members/planner/look"
        r = admin.c.request("PUT", path, json=TEAL, headers=admin.headers(True))
        admin.take(r)
        assert (r.status_code, r.json()) == (200, {"look": TEAL})
        live, _ = until(theirs, lambda f: members_of("#secret")(f) and look_of(f) == TEAL)
        lines = bob.get("/api/rooms/secret/messages").json()["messages"]
        assert [m.get("look") for m in lines if m["text"] == "private line"] == [TEAL]
        _, seen = until(mine, lambda f: members_of("#build")(f) and look_of(f) == TEAL)
        # a line posted after the change: every frame the admin was sent before it has been read
        assert admin.post("/api/rooms/build/say", {"text": "marker"}).status_code == 200
        _, rest = until(mine, lambda f: f.get("t") == "msg" and f["msg"]["text"] == "marker")
        pages = [admin.get(p).text for p in ("/api/rooms", "/api/home", "/api/usage", "/api/closed")]
        pages.append(admin.get("/api/search?q=private").text)
        assert "secret" not in "\n".join([r.text, *seen, *rest, *pages, caplog.text])
    finally:
        for sock in socks:
            sock.close()
        if agent is not None:
            agent.c.close()
        bob.close()
        admin.close()
