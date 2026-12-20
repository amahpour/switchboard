"""A cloud token's named agents (#1064, DESIGN.md §49.16): one sign-in, up to twenty agents, each the token
and the name it joins with.

The clients are the plain Streamable-HTTP MCP client of ``test_cloud_agents`` (``Cloud``): each ``start()`` is
a new MCP connection, as a reconnect, a new chat or a new routine run is. Nothing a client says about itself
(``clientInfo``, headers, ``_meta``) picks an agent. A join names the agent of the connection it came on, and
a call's own ``screen_name`` names one of its token's agents for that call (#1068).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import FakeClock, InProcBroker
from fakes.fire_endpoint import TOKEN, FireEndpoint
from test_cloud_agents import Cloud, admin_switch, make_token, members, room_switch

from switchboard import routine_wake as pure
from switchboard.adapters import cloud
from switchboard.broker import agent_tokens, cloud_agents, routine_wake


@pytest.fixture
def build(broker: InProcBroker, web: httpx.Client) -> InProcBroker:
    """#build and #ops, both letting cloud agents in, with the admin's switch on."""
    for name in ("#build", "#ops"):
        broker.call("room.create", {"name": name})
    admin_switch(broker, True)
    for name in ("#build", "#ops"):
        assert room_switch(web, broker, name, True)["status"] == 200
    return broker


def token_id(b: InProcBroker, token: str) -> int:
    return int(b.on_loop(lambda: b.state.store.agent_token_by_hash(agent_tokens.token_hash(token))).id)


def history(b: InProcBroker, room: str) -> list[tuple[str, str]]:
    msgs = b.call("room.history", {"room": room})["messages"]
    return [(m["from"], m["text"]) for m in msgs if m.get("kind", "chat") == "chat"]


def test_two_connections_of_one_token_are_two_agents_each_saying_as_itself(
    build: InProcBroker, web: httpx.Client
) -> None:
    """Two connections of one cloud token joining as two names are two cloud members on the token's device,
    and each one's say is stored under its own name, as its own session. Fails if a token can still be only
    one agent, or one connection's say lands under the other's name."""
    token = make_token(build, "phone-chat", cloud=True)
    chat, builder = Cloud(build, token).start(), Cloud(build, token).start()
    try:
        assert chat.call("join", room="#build", screen_name="chat")["ok"]
        assert builder.call("join", room="#build", screen_name="builder")["ok"]
        assert members(build, "#build") == {
            "chat": ("cloud", "phone-chat"),
            "builder": ("cloud", "phone-chat"),
        }
        assert chat.call("say", room="#build", text="the plan is in")["ok"]
        assert builder.call("say", room="#build", text="taking it")["ok"]
        assert history(build, "#build")[-2:] == [("chat", "the plan is in"), ("builder", "taking it")]
        tid = token_id(build, token)
        keys = {
            build.on_loop(build.state.store.get_participant, a["participant_id"]).session_key
            for a in build.on_loop(build.state.store.cloud_agents_of, cloud.token_prefix("phone-chat", tid))
        }
        assert keys == {f"cloud@phone-chat:token-{tid}:chat", f"cloud@phone-chat:token-{tid}:builder"}
        # both are cloud agents whatever they call themselves: neither is offered wait()
        assert "wait" not in chat.tools() and "wait" not in builder.tools()
    finally:
        chat.close()
        builder.close()


def test_a_connection_acts_as_the_name_it_joined_as_until_it_joins_as_another(build: InProcBroker) -> None:
    """A connection that joined as one name acts as it, even once the token has more agents; after it joins as
    another it acts as that one. A call may name one of its token's agents (#1068), for that call only: it
    never moves the connection. Fails if a later join on another connection moved a connection to an
    agent it didn't join as."""
    token = make_token(build, "phone-chat", cloud=True)
    a, b = Cloud(build, token).start(), Cloud(build, token).start()
    try:
        assert a.call("join", room="#build", screen_name="chat")["ok"]
        assert b.call("join", room="#build", screen_name="builder")["ok"]
        assert a.call("say", room="#build", text="one")["ok"]
        assert a.call("join", room="#ops", screen_name="reviewer")["ok"]
        assert a.call("say", room="#ops", text="two")["ok"]
        # it is reviewer now, which is not in #build: chat's membership is not its own any more
        got = a.call("say", room="#build", text="three")
        assert not got["ok"] and got["code"] == "not_member"
        assert history(build, "#build")[-1] == ("chat", "one")
        assert history(build, "#ops")[-1] == ("reviewer", "two")
    finally:
        a.close()
        b.close()


def test_a_reconnect_that_joins_again_is_the_same_agent_with_its_unread_place(build: InProcBroker) -> None:
    """A new connection (a reconnect, a new chat, a new routine run) that joins again with its name gets its
    membership back, with its unread place: it reads only what came after what it read and confirmed (a cloud
    agent's next call confirms its read). Fails if a new connection makes a new agent, or starts its reading
    from the start again."""
    token = make_token(build, "phone-chat", cloud=True)
    chat = Cloud(build, token).start()
    assert chat.call("join", room="#build", screen_name="chat")["ok"]  # the token is two agents
    chat.close()
    first = Cloud(build, token).start()
    try:
        assert first.call("join", room="#build", screen_name="builder")["ok"]
        build.call("human.say", {"room": "#build", "text": "@builder the first one"})
        assert "the first one" in first.call("read", room="#build")["text"]
        assert first.call("who", room="#build")["ok"]  # its next call confirms what it read
        mid = build.on_loop(
            build.state.store.active_membership_by_name,
            build.on_loop(build.state.store.get_room, "#build").id,
            "builder",
        ).id
    finally:
        first.close()
    build.call("human.say", {"room": "#build", "text": "@builder the second one"})
    again = Cloud(build, token).start()
    try:
        joined = again.call("join", room="#build", screen_name="builder")
        assert joined["ok"]
        room = build.on_loop(build.state.store.get_room, "#build")
        assert build.on_loop(build.state.store.active_membership_by_name, room.id, "builder").id == mid
        text = again.call("read", room="#build")["text"]
        assert "the second one" in text and "the first one" not in text
        assert members(build, "#build") == {
            "chat": ("cloud", "phone-chat"),
            "builder": ("cloud", "phone-chat"),
        }
    finally:
        again.close()


def test_a_call_before_joining_is_the_tokens_only_agent_and_refused_once_it_has_two(
    build: InProcBroker,
) -> None:
    """A connection that hasn't joined and names no agent (#1068) acts as the token's one agent when it has
    exactly one, and is refused, with words that say to join with its name first, once the token has two; a
    connection that joined is still its own agent. ``rooms()`` names no agent and still answers. Fails if an
    unjoined connection is taken for one of several agents (a guess), or a token's only agent can't be reached
    without a join."""
    token = make_token(build, "phone-chat", cloud=True)
    chat = Cloud(build, token).start()
    try:
        assert chat.call("join", room="#build", screen_name="chat")["ok"]
        fresh = Cloud(build, token).start()
        assert fresh.call("say", room="#build", text="from a new chat")["ok"]
        assert history(build, "#build")[-1] == ("chat", "from a new chat")
        fresh.close()
        builder = Cloud(build, token).start()
        assert builder.call("join", room="#build", screen_name="builder")["ok"]
        builder.close()
        unnamed = Cloud(build, token).start()
        for tool, args in (
            ("say", {"room": "#build", "text": "who am I?"}),
            ("read", {"room": "#build"}),
            ("leave", {"room": "#build"}),
            ("who", {"room": "#build"}),
        ):
            got = unnamed.call(tool, **args)
            assert not got["ok"] and got["error"] == cloud_agents.unnamed(["builder", "chat"]), (tool, got)
        assert "#build" in unnamed.call("rooms")["text"]
        unnamed.close()
        assert history(build, "#build")[-1] == ("chat", "from a new chat")
        assert set(members(build, "#build")) == {"chat", "builder"}
        # the connection that joined as chat is chat still: its leave is chat's
        assert chat.call("leave", room="#build")["ok"]
        assert set(members(build, "#build")) == {"builder"}
    finally:
        chat.close()


def test_a_call_names_its_agent_on_a_connection_that_never_joined(build: InProcBroker) -> None:
    """Claude's connector keeps no MCP session across a run's calls (#1068): each call is a new connection.
    On a token of two agents, a ``say`` that carries ``screen_name`` posts as that agent; without it, it
    is refused with words that name both agents; with a name the token doesn't have, it is refused and
    posts nothing, and it is never the connection's join or the only agent. Fails if the call's own name is
    ignored (the ``not_member`` refusal of a connection that never joined), or a name the token lacks
    falls back."""
    token = make_token(build, "phone-chat", cloud=True)
    for name in ("chat", "builder", "reviewer", "tester"):  # each posts once: a sender is rate limited
        joiner = Cloud(build, token).start()
        assert joiner.call("join", room="#build", screen_name=name)["ok"]
        joiner.close()

    def once(tool: str, **args: Any) -> dict[str, Any]:
        c = Cloud(build, token).start()  # a new MCP connection for every call
        try:
            return c.call(tool, **args)
        finally:
            c.close()

    assert once("say", room="#build", text="from builder", screen_name="builder")["ok"]
    assert once("say", room="#build", text="from chat", screen_name=" @Chat ")["ok"]  # cut as join cuts it
    assert history(build, "#build") == [("builder", "from builder"), ("chat", "from chat")]
    got = once("say", room="#build", text="nameless")
    assert not got["ok"] and got["code"] == "not_member"
    assert got["error"] == cloud_agents.unnamed(["builder", "chat", "reviewer", "tester"])
    assert all(n in got["error"] for n in ("builder", "chat", "reviewer", "tester"))
    for bad in ("nobody", "", "x" * 500):
        got = once("say", room="#build", text="not an agent", screen_name=bad)
        assert not got["ok"] and got["code"] == "not_member", (bad[:10], got)
    # a name the token lacks doesn't fall back to the name its own connection joined as
    c = Cloud(build, token).start()
    try:
        assert c.call("join", room="#build", screen_name="reviewer")["ok"]
        got = c.call("say", room="#build", text="not an agent", screen_name="nobody")
        assert not got["ok"] and got["code"] == "not_member"
        assert c.call("say", room="#build", text="its own join")["ok"]
        assert c.call("say", room="#build", text="named over its join", screen_name="tester")["ok"]
    finally:
        c.close()
    assert not [h for h in history(build, "#build") if h[1] in ("nameless", "not an agent")]
    assert history(build, "#build")[-2:] == [("reviewer", "its own join"), ("tester", "named over its join")]
    # a token with one agent, where a name it doesn't have is still refused (not the only agent's)
    solo = make_token(build, "laptop-chat", cloud=True)
    one = Cloud(build, solo).start()
    try:
        assert one.call("join", room="#build", screen_name="solo")["ok"]
        assert one.call("say", room="#build", text="mine")["ok"]
        got = one.call("say", room="#build", text="not mine", screen_name="builder")  # another token's agent
        assert not got["ok"] and got["code"] == "not_member"
        assert history(build, "#build")[-1] == ("solo", "mine")
    finally:
        one.close()


def test_only_a_cloud_tokens_tool_list_offers_screen_name(build: InProcBroker) -> None:
    """A cloud token's ``tools/list`` shows an optional ``screen_name`` on every tool but ``join`` (``say``,
    ``read`` and ``pass`` among them), described; a coding agent's token shows it on none, and ``join`` keeps
    its own required one. Fails if it isn't offered to a cloud agent, or leaks to another harness."""
    cloud_token = make_token(build, "phone-chat", cloud=True)
    code_token = make_token(build, "laptop", cloud=False)
    c = Cloud(build, cloud_token).start()
    other = Cloud(build, code_token, client="claude-code").start()
    try:
        listed = {t["name"]: t["inputSchema"] for t in c.rpc("tools/list", {})["result"]["tools"]}
        for tool in ("say", "read", "pass"):
            props = listed[tool]["properties"]
            assert props["screen_name"]["description"], tool
            assert "screen_name" not in listed[tool].get("required", []), tool
        assert "screen_name" in listed["join"]["required"]
        assert "Send it on every call" in listed["say"]["properties"]["screen_name"]["description"]
        plain = {t["name"]: t["inputSchema"] for t in other.rpc("tools/list", {})["result"]["tools"]}
        assert all("screen_name" not in s["properties"] for n, s in plain.items() if n != "join")
    finally:
        c.close()
        other.close()


def test_a_name_past_the_cap_on_one_token_is_refused(build: InProcBroker) -> None:
    """A cloud token may be ``MAX_AGENTS`` (20) named agents: one more name is refused, while one of them
    joins again (another room too), and once one leaves every room its place is free. Another token's
    agents don't count. Fails if a token can be any number of agents, or the cap counts a name twice."""
    token = make_token(build, "phone-chat", cloud=True)
    names = [f"a{i}" for i in range(1, cloud.MAX_AGENTS + 1)]
    assert len(names) == cloud.MAX_AGENTS == 20  # #1193: it was 5
    conns = {n: Cloud(build, token).start() for n in names}
    extra = Cloud(build, token).start()
    other = Cloud(build, make_token(build, "laptop-chat", cloud=True)).start()
    try:
        for n in names:
            assert conns[n].call("join", room="#build", screen_name=n)["ok"], n
        got = extra.call("join", room="#build", screen_name="over")
        assert not got["ok"] and got["code"] == "conflict" and got["error"] == cloud.TOO_MANY
        assert "over" not in members(build, "#build")
        assert conns["a1"].call("join", room="#build", screen_name="a1")["ok"]  # the same agent again
        assert conns["a2"].call("join", room="#ops", screen_name="a2")["ok"]  # one of them, elsewhere
        assert other.call("join", room="#build", screen_name="b1")["ok"]
        assert conns[names[-1]].call("leave", room="#build")["ok"]
        assert extra.call("join", room="#build", screen_name="over")["ok"]
    finally:
        for c in (*conns.values(), extra, other):
            c.close()


def test_revoking_the_token_or_a_switch_ends_all_of_its_agents(
    build: InProcBroker, web: httpx.Client
) -> None:
    """Revoking the token ends every one of its named agents in every room; so does either cloud-agent switch
    saying no. Fails if an agent of a token outlives its revoke or a no."""
    token = make_token(build, "phone-chat", cloud=True)
    a, b = Cloud(build, token).start(), Cloud(build, token).start()
    try:
        assert a.call("join", room="#build", screen_name="chat")["ok"]
        assert b.call("join", room="#ops", screen_name="builder")["ok"]
        room_switch(web, build, "#ops", False)
        assert set(members(build, "#ops")) == set() and set(members(build, "#build")) == {"chat"}
        room_switch(web, build, "#ops", True)
        assert b.call("join", room="#ops", screen_name="builder")["ok"]
        admin_switch(build, False)
        assert members(build, "#build") == {} and members(build, "#ops") == {}
        admin_switch(build, True)
        assert a.call("join", room="#build", screen_name="chat")["ok"]
        assert b.call("join", room="#ops", screen_name="builder")["ok"]
        tid = token_id(build, token)
        r = web.post(f"/api/agent-tokens/{tid}/revoke", json={}, headers=build.write_headers())
        assert r.status_code == 200 and r.json()["ended"] == 2
        assert members(build, "#build") == {} and members(build, "#ops") == {}
    finally:
        a.close()
        b.close()


def test_settings_lists_a_cloud_tokens_agents_under_it(build: InProcBroker, web: httpx.Client) -> None:
    """``GET /api/agent-tokens`` lists a cloud token's agents under it, each with its rooms and its wake, and
    the cap; a coding agent's token lists none. Fails if the agents aren't listed, or a coding token's are."""
    token = make_token(build, "phone-chat", cloud=True)
    make_token(build, "laptop", cloud=False)
    a, b = Cloud(build, token).start(), Cloud(build, token).start()
    try:
        assert a.call("join", room="#build", screen_name="chat")["ok"]
        assert a.call("join", room="#ops", screen_name="chat")["ok"]
        assert b.call("join", room="#build", screen_name="builder")["ok"]
        tokens = {t["device"]: t for t in web.get("/api/agent-tokens").json()["tokens"]}
        assert tokens["phone-chat"]["agents"] == [
            {"name": "builder", "rooms": ["#build"], "wake": {"set": False}},
            {"name": "chat", "rooms": ["#build", "#ops"], "wake": {"set": False}},
        ]
        assert tokens["phone-chat"]["max_agents"] == cloud.MAX_AGENTS == 20
        assert "agents" not in tokens["laptop"]
    finally:
        a.close()
        b.close()


# ---------------------------------------------------------------- each agent's wake (§49.17)
ROUTINES = {"chat": "trig_01ChatRoutine", "builder": "trig_01BuildRoutine"}


def fire_url(routine: str) -> str:
    return f"https://api.anthropic.com/v1/claude_code/routines/{routine}/fire"


@pytest.fixture
def two(tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """A broker on a FakeClock with one cloud token that is two agents in #build, chat and builder, the waker
    pointed at a stand-in fire endpoint and ticked by hand."""
    monkeypatch.setattr(routine_wake, "TICK_S", 3600.0)
    fire = FireEndpoint()
    clock = FakeClock()
    b = InProcBroker(tmp_home, clock=clock).start()
    web = b.web_client()
    conns: list[Cloud] = []
    try:
        b.call("room.create", {"name": "#build"})
        admin_switch(b, True)
        assert room_switch(web, b, "#build", True)["status"] == 200

        def point() -> None:
            w = b.state.waker
            w.resolve, w.context, w.port, w.allow_private = fire.resolve, fire.context, fire.port, True

        b.on_loop(point)
        token = make_token(b, "phone-chat", cloud=True)
        for name in ("chat", "builder"):
            c = Cloud(b, token).start()
            assert c.call("join", room="#build", screen_name=name)["ok"]
            conns.append(c)
        yield {
            "b": b,
            "web": web,
            "fire": fire,
            "tid": token_id(b, token),
            "chat": conns[0],
            "builder": conns[1],
        }
    finally:
        for c in conns:
            c.close()
        web.close()
        b.stop()
        fire.stop()


def tick(b: InProcBroker) -> None:
    assert b.loop is not None
    asyncio.run_coroutine_threadsafe(b.state.waker.tick(), b.loop).result(30)


def save(w: dict[str, Any], agent: str) -> httpx.Response:
    return w["web"].put(
        f"/api/agent-tokens/{w['tid']}/agents/{agent}/wake",
        json={"url": fire_url(ROUTINES[agent]), "token": TOKEN},
        headers=w["b"].write_headers(),
    )


def test_each_agents_wake_fires_for_its_own_mentions_only(two: dict[str, Any]) -> None:
    """A token's chat and its builder each have their own wake: a mention of builder fires builder's routine
    alone, with builder's name in its text, and a mention of chat fires chat's alone; a pass() of one ends
    only its own run. Fails if a wake still belongs to the token (one mention starting the other's routine),
    or one agent's pass ends the other's run."""
    w = two
    b, fire = w["b"], w["fire"]
    assert save(w, "builder").status_code == 200
    assert save(w, "chat").status_code == 200
    mid = int(b.call("human.say", {"room": "#build", "text": "@builder take the findings"})["id"])
    tick(b)
    fires = fire.fires()
    assert [f["path"] for f in fires] == [f"/v1/claude_code/routines/{ROUTINES['builder']}/fire"]
    assert fires[0]["body"] == {"text": pure.fire_text("#build", "builder", mid)}
    mid2 = int(b.call("human.say", {"room": "#build", "text": "@chat how is it going?"})["id"])
    tick(b)
    fires = fire.fires()
    assert [f["path"] for f in fires][1:] == [f"/v1/claude_code/routines/{ROUTINES['chat']}/fire"]
    assert fires[1]["body"] == {"text": pure.fire_text("#build", "chat", mid2)}
    # chat's pass ends chat's run only: builder's is in flight, so a new mention of builder waits for it
    assert w["chat"].call("pass", room="#build")["ok"]
    b.call("human.say", {"room": "#build", "text": "@builder one more"})
    b.call("human.say", {"room": "#build", "text": "@chat one more"})
    tick(b)
    paths = [f["path"] for f in fire.fires()][2:]
    assert paths == [f"/v1/claude_code/routines/{ROUTINES['chat']}/fire"]
    tokens = w["web"].get("/api/agent-tokens").json()["tokens"]
    agents = {a["name"]: a for a in next(t for t in tokens if t["id"] == w["tid"])["agents"]}
    assert agents["builder"]["wake"]["routine"] == ROUTINES["builder"]
    assert agents["chat"]["wake"]["routine"] == ROUTINES["chat"]


def test_a_wake_is_saved_only_on_an_agent_the_token_is(two: dict[str, Any]) -> None:
    """A wake names one of the token's agents: a name nothing has joined as on this token, or one that isn't a
    screen name, is a 404 and saves nothing; removing one agent's wake leaves the other's. Fails if a wake can
    be pointed at a name the token isn't, or Remove takes every agent's."""
    w = two
    b = w["b"]
    for name in ("reviewer", "Chat", "a:b"):
        r = w["web"].put(
            f"/api/agent-tokens/{w['tid']}/agents/{name}/wake",
            json={"url": fire_url(ROUTINES["chat"]), "token": TOKEN},
            headers=b.write_headers(),
        )
        assert r.status_code == 404, name
    assert b.on_loop(b.state.store.routine_wakes_of, w["tid"]) == []
    save(w, "chat")
    save(w, "builder")
    gone = w["web"].delete(f"/api/agent-tokens/{w['tid']}/agents/chat/wake", headers=b.write_headers())
    assert gone.status_code == 200 and gone.json() == {"set": False}
    assert [r["name"] for r in b.on_loop(b.state.store.routine_wakes_of, w["tid"])] == ["builder"]
