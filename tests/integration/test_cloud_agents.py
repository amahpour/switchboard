"""Cloud agents (#1054, DESIGN.md §49.16): an MCP client that is none of the six harnesses, holding a cloud
agent's token, in a room, pull only.

The client here is a plain Streamable-HTTP MCP client: an ``initialize`` with a client name no harness uses,
then ``tools/call`` with no ``_meta`` and none of the harnesses' headers (no thread id, no session header, no
plugin version, no listener key). The broker side is the real thing: ``/mcp``, the token check, the tools,
the engine.
"""

from __future__ import annotations

import itertools
import json
from typing import Any

import httpx
import pytest
from conftest import InProcBroker
from fakes.fake_agent import FakeAgent

from switchboard.broker import agent_tokens, cloud_agents

CLIENT = "example-chat-connector"
PROTOCOL = "2025-06-18"
HEADERS = {"accept": "text/event-stream, application/json", "content-type": "application/json"}


def make_token(b: InProcBroker, device: str, *, cloud: bool, person: int | None = None) -> str:
    return b.on_loop(lambda: agent_tokens.make(b.state, person, device, "alice", cloud=cloud))["token"]


def admin_switch(b: InProcBroker, on: bool) -> int:
    return b.on_loop(cloud_agents.set_enabled, b.state, on, "alice")


def room_switch(web: httpx.Client, b: InProcBroker, room: str, on: bool) -> dict[str, Any]:
    """The room's setting as a person turns it: their own ``/room cloud on|off`` from the signed-in page."""
    slug = room.lstrip("#")
    r = web.post(
        f"/api/rooms/{slug}/command",
        json={"text": f"/room cloud {'on' if on else 'off'}"},
        headers=b.write_headers(),
    )
    return {"status": r.status_code, **r.json()}


def sse(r: httpx.Response) -> dict[str, Any]:
    if r.headers.get("content-type", "").startswith("application/json"):
        return r.json()
    data = [line[5:].strip() for line in r.text.splitlines() if line.startswith("data:")]
    assert data, r.text
    return json.loads(data[-1])


class Cloud:
    """A generic MCP client: one session, no hooks, no harness headers, the token as a bearer."""

    def __init__(self, b: InProcBroker, token: str, *, client: str = CLIENT) -> None:
        self.c = httpx.Client(base_url=b.base, timeout=60.0)
        self.token = token
        self.client = client
        self.sid: str | None = None
        self.ids = itertools.count(1)

    def headers(self) -> dict[str, str]:
        h = {**HEADERS, "authorization": f"Bearer {self.token}"}
        if self.sid is not None:
            h["mcp-session-id"] = self.sid
            h["mcp-protocol-version"] = PROTOCOL
        return h

    def start(self) -> "Cloud":
        body = {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": self.client, "version": "1.0"},
            },
        }
        r = self.c.post("/mcp", json=body, headers=self.headers())
        assert r.status_code == 200, r.text
        self.sid = r.headers["mcp-session-id"]
        done = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        assert self.c.post("/mcp", json=done, headers=self.headers()).status_code == 202
        return self

    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        body = {"jsonrpc": "2.0", "id": next(self.ids), "method": method, "params": params}
        r = self.c.post("/mcp", json=body, headers=self.headers())
        assert r.status_code == 200, (r.status_code, r.text)
        return sse(r)

    def result(self, tool: str, **arguments: Any) -> dict[str, Any]:
        """The raw MCP result of a tool call: ``isError`` and the text."""
        return self.rpc("tools/call", {"name": tool, "arguments": arguments})["result"]

    def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        res = self.result(tool, **arguments)
        return json.loads(res["content"][0]["text"])

    def tools(self) -> list[str]:
        return sorted(t["name"] for t in self.rpc("tools/list", {})["result"]["tools"])

    def close(self) -> None:
        self.c.close()


@pytest.fixture
def build(broker: InProcBroker) -> InProcBroker:
    broker.call("room.create", {"name": "#build"})
    broker.call("room.create", {"name": "#ops"})
    return broker


def members(b: InProcBroker, room: str) -> dict[str, tuple[str, str | None]]:
    r = b.on_loop(b.state.store.get_room, room)
    return {m.name: (m.harness, m.host) for m in b.on_loop(b.state.store.members, r.id)}


def test_the_admin_switch_and_the_token_default_off_and_a_room_defaults_open(build: InProcBroker) -> None:
    """A new broker has cloud agents off, a room is open to them once the admin turns them on (#1077), and a
    token is a coding agent's unless made as a cloud agent's. Fails if the admin switch or the token defaults
    on, a room is created closed, or a missing setting reads as on."""
    assert not cloud_agents.enabled(build.state.store)
    room = build.on_loop(build.state.store.get_room, "#build")
    assert room.cloud_agents is True and not cloud_agents.room_open(build.state.store, room)
    assert not build.on_loop(agent_tokens.listing, build.state, None)["tokens"]
    with pytest.raises(agent_tokens.ServiceError) as e:
        make_token(build, "phone-chat", cloud=True)
    assert e.value.code == "forbidden" and "off" in e.value.message
    for value in ("1", "true", "ON", " on", "yes", ""):
        build.on_loop(build.state.store.setting_set, cloud_agents.KEY, value)
        assert not cloud_agents.enabled(build.state.store), value


def test_a_cloud_agent_is_refused_while_the_admin_switch_is_off_or_the_room_is_off(
    build: InProcBroker, web: httpx.Client
) -> None:
    """Admin off: the first real call is refused, as any unknown client's is today, in every room. Admin on: a
    new room admits it with nothing set (#1077) as a ``cloud`` member on its token's device. A room turned off
    reads exactly as a room that isn't there, and rooms() leaves it out; turned on again, it admits. Fails if
    a cloud token reaches a room with the admin's switch off, a new room is closed, or the refusal of a
    closed-off room differs from a missing one's."""
    admin_switch(build, True)
    token = make_token(build, "phone-chat", cloud=True)
    admin_switch(build, False)
    cloud = Cloud(build, token).start()
    try:
        got = cloud.call("join", room="#build", screen_name="chat-1")
        assert not got["ok"] and got["code"] == "unsupported" and "cloud agents are off" in got["error"]
        assert members(build, "#build") == {}

        admin_switch(build, True)
        for name in ("#build", "#ops"):
            assert room_switch(web, build, name, False)["status"] == 200
        shut = cloud.call("join", room="#build", screen_name="chat-1")
        missing = cloud.call("join", room="#nowhere", screen_name="chat-1")
        assert not shut["ok"] and shut["code"] == "not_found", shut
        assert shut["error"] == missing["error"].replace("#nowhere", "#build")
        listed = cloud.call("rooms")["text"]
        assert "#build" not in listed and "#ops" not in listed, listed

        assert room_switch(web, build, "#build", True)["status"] == 200
        joined = cloud.call("join", room="#build", screen_name="chat-1")
        assert joined["ok"] and joined["tier"] == "cloud", joined
        assert members(build, "#build") == {"chat-1": ("cloud", "phone-chat")}
        room = build.on_loop(build.state.store.get_room, "#build")
        (member,) = build.on_loop(build.state.store.members, room.id)
        # never "starting": no hook will ever say otherwise
        assert member.status == "idle" and member.tier == "cloud"
        listed = cloud.call("rooms")["text"]
        assert "#build" in listed and "#ops" not in listed
        # the other room is still shut to it, and says so as a missing room does
        assert cloud.call("join", room="#ops", screen_name="chat-1")["code"] == "not_found"
    finally:
        cloud.close()


def test_a_new_room_admits_a_cloud_agent_with_nothing_set(build: InProcBroker, web: httpx.Client) -> None:
    """With the admin's switch on, a room made now, and the two the fixture made, admit a cloud agent without
    anyone touching a room setting (#1077); with the switch off none does. Fails if a new room starts closed
    to cloud agents or the admin's switch stops gating every room."""
    admin_switch(build, True)
    token = make_token(build, "phone-chat", cloud=True)
    made = web.post("/api/rooms", json={"name": "#fresh"}, headers=build.write_headers())
    assert made.status_code in (200, 201), made.text
    cloud = Cloud(build, token).start()
    try:
        for name in ("#build", "#ops", "#fresh"):
            assert cloud.call("join", room=name, screen_name="chat-1")["ok"], name
        admin_switch(build, False)
        assert not cloud.call("say", room="#fresh", text="still here?")["ok"]
        assert members(build, "#fresh") == {}
    finally:
        cloud.close()


def test_a_cloud_agent_joins_says_and_reads(build: InProcBroker, web: httpx.Client) -> None:
    """End to end: it joins, says (stored as an agent's text, never a person's), reads what a person posted,
    and a read with nothing new says so in one plain line. Fails if a cloud agent's text is a person's, or
    its empty read is the long batch header a chat reads again."""
    admin_switch(build, True)
    room_switch(web, build, "#build", True)
    cloud = Cloud(build, make_token(build, "phone-chat", cloud=True)).start()
    try:
        assert cloud.call("join", room="#build", screen_name="chat-1")["ok"]
        said = cloud.call("say", room="#build", text="the plan: ship the parser first, then the docs")
        assert said["ok"], said
        room = build.on_loop(build.state.store.get_room, "#build")
        mine = [m for m in build.on_loop(build.state.store.history, room.id, None, 50) if m.kind == "chat"]
        assert [(m.sender_kind, m.sender_name, m.sender_harness) for m in mine] == [
            ("agent", "chat-1", "cloud")
        ]

        build.call("human.say", {"room": "#build", "text": "@chat-1 thanks, picking it up"})
        read = cloud.call("read", room="#build")
        assert read["ok"] and "picking it up" in read["text"], read
        quiet = cloud.call("read", room="#build")
        assert quiet["ok"] and quiet["count"] == 0, quiet
        assert quiet["text"] == "[switchboard] Nothing new in #build since your last read.", quiet
    finally:
        cloud.close()


def test_a_cloud_agent_has_no_wait_a_coding_agent_keeps_it(build: InProcBroker, web: httpx.Client) -> None:
    """A cloud token's ``tools/list`` has no ``wait``, and a ``wait`` it calls anyway is a tool error saying
    it hears with ``read()``; a coding agent's token lists ``wait``. Fails if a cloud chat could still hold a
    call open (a model turn for nothing, #1061) or the coding agents lost theirs."""
    admin_switch(build, True)
    room_switch(web, build, "#build", True)
    cloud = Cloud(build, make_token(build, "phone-chat", cloud=True)).start()
    coding = Cloud(build, make_token(build, "laptop", cloud=False)).start()
    try:
        assert "wait" not in cloud.tools() and "read" in cloud.tools()
        assert "wait" in coding.tools()
        assert cloud.call("join", room="#build", screen_name="chat-1")["ok"]
        res = cloud.result("wait", room="#build", timeout_s=5)
        assert "hears with read()" in json.dumps(res), res
        assert "no wait()" in res["content"][0]["text"]
    finally:
        cloud.close()
        coding.close()


async def test_a_coding_agents_empty_read_keeps_its_header(build: InProcBroker) -> None:
    """The one-line empty read is a cloud agent's only: a coding agent's read with nothing new is still the
    batch header it always was. Fails if the cloud line leaks to every harness."""
    async with FakeAgent(build.home, "kc") as coding:
        await coding.join("#build", "claude-1")
        await coding.read("#build")
        quiet = await coding.read("#build")
        assert quiet["count"] == 0, quiet
        assert "Nothing new in" not in quiet["text"], quiet


def test_its_identity_is_its_token_not_its_mcp_session(build: InProcBroker, web: httpx.Client) -> None:
    """A second MCP session of the same token is the same agent (a reconnect), and a client name of a harness
    changes nothing: a cloud token is a cloud agent whatever it says. Fails if a reconnect makes a second
    member or a cloud token can pass for Claude Code."""
    admin_switch(build, True)
    room_switch(web, build, "#build", True)
    token = make_token(build, "phone-chat", cloud=True)
    first = Cloud(build, token).start()
    again = Cloud(build, token, client="claude-code").start()
    try:
        assert first.call("join", room="#build", screen_name="chat-1")["ok"]
        back = again.call("join", room="#build", screen_name="chat-1")
        assert back["ok"] and back["tier"] == "cloud", back
        assert members(build, "#build") == {"chat-1": ("cloud", "phone-chat")}
        assert again.call("say", room="#build", text="still me")["ok"]
    finally:
        first.close()
        again.close()


def test_a_coding_agents_token_is_no_cloud_agent(build: InProcBroker, web: httpx.Client) -> None:
    """With both switches on, a coding agent's token held by an unknown client is still refused, and told what
    a cloud agent needs. Fails if any agent token becomes a cloud agent by sending an unknown client name."""
    admin_switch(build, True)
    room_switch(web, build, "#build", True)
    plain = Cloud(build, make_token(build, "laptop", cloud=False)).start()
    try:
        got = plain.call("join", room="#build", screen_name="chat-1")
        assert not got["ok"] and got["code"] == "unsupported" and "cloud agent's token" in got["error"], got
        assert members(build, "#build") == {}
    finally:
        plain.close()


def test_turning_either_switch_off_ends_it(build: InProcBroker, web: httpx.Client) -> None:
    """The room's switch off ends its cloud member there with a leave line; the admin's off ends every one,
    and its next call is refused. Fails if a cloud agent outlives either no."""
    admin_switch(build, True)
    room_switch(web, build, "#build", True)
    room_switch(web, build, "#ops", True)
    cloud = Cloud(build, make_token(build, "phone-chat", cloud=True)).start()
    try:
        assert cloud.call("join", room="#build", screen_name="chat-1")["ok"]
        assert cloud.call("join", room="#ops", screen_name="chat-1")["ok"]
        assert room_switch(web, build, "#build", False)["status"] == 200
        assert members(build, "#build") == {}
        assert members(build, "#ops") == {"chat-1": ("cloud", "phone-chat")}
        room = build.on_loop(build.state.store.get_room, "#build")
        lines = [
            m.text for m in build.on_loop(build.state.store.history, room.id, None, 50) if m.kind == "leave"
        ]
        assert lines == ["left (cloud agents were turned off)"]
        assert not cloud.call("say", room="#build", text="hello?")["ok"]

        assert admin_switch(build, False) == 1
        assert members(build, "#ops") == {}
        got = cloud.call("read", room="#ops")
        assert not got["ok"] and "cloud agents are off" in got["error"], got
        # and the room's own switch can't be turned on again while the admin's is off
        refused = room_switch(web, build, "#build", True)
        assert refused["status"] == 403 and "cloud agents are off" in refused["message"], refused
    finally:
        cloud.close()


def test_every_call_checks_the_room_again(build: InProcBroker, web: httpx.Client) -> None:
    """A membership left over after its room said no (its switch changed under it, with nothing ended) still
    reaches nothing: each call of a cloud agent checks the room's switch again. Fails if being let in once
    outlives the room's no."""
    admin_switch(build, True)
    room_switch(web, build, "#build", True)
    cloud = Cloud(build, make_token(build, "phone-chat", cloud=True)).start()
    try:
        assert cloud.call("join", room="#build", screen_name="chat-1")["ok"]
        room = build.on_loop(build.state.store.get_room, "#build")
        assert build.on_loop(build.state.store.set_room_cloud_agents, room.id, False)
        assert members(build, "#build") == {"chat-1": ("cloud", "phone-chat")}  # nothing ended it
        for tool, args in (("say", {"text": "still here?"}), ("read", {})):
            got = cloud.call(tool, room="#build", **args)
            assert not got["ok"] and "not a member" in got["error"], (tool, got)
    finally:
        cloud.close()


def test_a_cloud_agent_the_person_names_coordinator_runs_a_coordinator_action(
    build: InProcBroker, web: httpx.Client
) -> None:
    """A person names a cloud agent coordinator (#1079); its ``command`` call, with its ``screen_name``, runs
    a ticked action, is refused before it is named and again after it is un-named. Fails if a cloud agent
    can't be named, or keeps ``command`` once un-named."""
    admin_switch(build, True)
    room_switch(web, build, "#build", True)
    cloud = Cloud(build, make_token(build, "phone-chat", cloud=True)).start()
    try:
        assert cloud.call("join", room="#build", screen_name="chat-1")["ok"]
        room = build.on_loop(build.state.store.get_room, "#build")

        def quiet() -> bool:
            return build.on_loop(build.state.store.get_room, "#build").quiet

        def run(text: str) -> dict[str, Any]:
            return cloud.call("command", room="#build", text=text, screen_name="chat-1")

        got = run("/room quiet on")
        assert not got["ok"] and "not the coordinator" in got["error"], got
        assert not quiet()

        body = {"text": "/coordinator chat-1 quiet"}
        r = web.post("/api/rooms/build/command", json=body, headers=build.write_headers())
        assert r.status_code == 200, r.text
        assert build.on_loop(build.state.store.coordinator, room.id).name == "chat-1"
        got = run("/room quiet on")
        assert got["ok"], got
        assert quiet()

        r = web.post(
            "/api/rooms/build/command", json={"text": "/coordinator off"}, headers=build.write_headers()
        )
        assert r.status_code == 200, r.text
        got = run("/room quiet off")
        assert not got["ok"] and "not the coordinator" in got["error"], got
        assert quiet()
    finally:
        cloud.close()


def test_a_cloud_agent_that_is_coordinator_still_can_not_turn_cloud_agents_on_or_off(
    build: InProcBroker, web: httpx.Client
) -> None:
    """Coordinator or not, a cloud agent's ``command`` runs only what the table of §50.2 allows: not
    ``/room cloud``, ``/coordinator`` or a command outside it, and the room's switch and its own place stay.
    Fails if naming it coordinator gave it a setting a person alone holds."""
    admin_switch(build, True)
    room_switch(web, build, "#build", True)
    cloud = Cloud(build, make_token(build, "phone-chat", cloud=True)).start()
    try:
        assert cloud.call("join", room="#build", screen_name="chat-1")["ok"]
        body = {"text": "/coordinator chat-1 quiet,boards,pins,calls,budget"}
        assert (
            web.post("/api/rooms/build/command", json=body, headers=build.write_headers()).status_code == 200
        )
        for text in (
            "/room cloud off",
            "/room cloud on",
            "/coordinator chat-1 quiet",
            "/coordinator off",
            "/close",
        ):
            got = cloud.call("command", room="#build", text=text, screen_name="chat-1")
            assert not got["ok"], (text, got)
        room = build.on_loop(build.state.store.get_room, "#build")
        assert room.cloud_agents
        assert build.on_loop(build.state.store.coordinator, room.id).name == "chat-1"
        assert members(build, "#build") == {"chat-1": ("cloud", "phone-chat")}
    finally:
        cloud.close()


def test_a_cloud_agent_gets_no_hook_listener_key_or_hosted_call(
    build: InProcBroker, web: httpx.Client
) -> None:
    """The hidden hook tool, every hook route, the listener and a hosted call's registration refuse a cloud
    agent's token as no token at all, and a listener key it sends on /mcp is never claimed. Fails if a cloud
    token reaches any route a hook would decide on."""
    admin_switch(build, True)
    room_switch(web, build, "#build", True)
    token = make_token(build, "phone-chat", cloud=True)
    cloud = Cloud(build, token).start()
    try:
        assert cloud.call("join", room="#build", screen_name="chat-1")["ok"]
        assert "hook" not in cloud.tools()
        hooked = cloud.result("hook", event="Stop", session_id="s-1")
        assert hooked["isError"] and "no hooks" in hooked["content"][0]["text"], hooked
        auth = {"authorization": f"Bearer {token}", "content-type": "application/json"}
        for path, body, extra in (
            ("/mcp/listen", {}, {"x-switchboard-session": "s-1"}),
            ("/mcp/session", {"event": "SessionStart", "session_id": "s-1"}, {}),
            ("/mcp/event", {"event": "Stop", "session_id": "s-1"}, {}),
            ("/mcp/pretool", {"event": "PreToolUse", "session_id": "s-1"}, {}),
            ("/mcp/status", {"event": "session.idle", "session_id": "s-1"}, {}),
            ("/mcp/meeting/host", {}, {}),
        ):
            r = cloud.c.post(path, json=body, headers={**auth, **extra})
            assert r.status_code == 401, (path, r.status_code, r.text)
            plain_token = {"x-switchboard-token": token, "content-type": "application/json", **extra}
            assert cloud.c.post(path, json=body, headers=plain_token).status_code == 401, path
        # a listener key's hash on /mcp is not claimed for a cloud token
        h = {**cloud.headers(), "x-switchboard-listener": "0" * 64}
        cloud.c.post("/mcp", json={"jsonrpc": "2.0", "id": 99, "method": "tools/list"}, headers=h)
        assert build.on_loop(build.state.store.listener_key, "0" * 64) is None
        assert members(build, "#build") == {"chat-1": ("cloud", "phone-chat")}
    finally:
        cloud.close()


@pytest.fixture
def hosted() -> Any:
    from test_passkeys import hosted_broker, stop

    b = hosted_broker()
    try:
        yield b
    finally:
        stop(b)


def test_a_cloud_agent_cant_reach_a_private_room_its_person_isnt_in(hosted: InProcBroker) -> None:
    """A cloud agent is its person's agent (§44.3): a private room of others stays no such room to it, even
    with both switches on there, while its own person's opted-in room takes it. Fails if the room's switch
    lets a cloud agent past the private-room rule."""
    from test_passkeys import HOST
    from test_people import ADMIN_PW, join_as_bob, set_up

    admin = set_up(hosted)
    join_as_bob(hosted, admin)
    assert admin.post("/api/signin/check", {"password": ADMIN_PW}).status_code == 200
    assert admin.post("/api/rooms", {"name": "#secret", "private": True}).status_code == 200
    admin_switch(hosted, True)
    assert admin.post("/api/rooms/secret/command", {"text": "/room cloud on"}).status_code == 200
    bob_id = hosted.on_loop(hosted.state.store.person_named, "bob").id
    clients = []
    for person, device in ((bob_id, "bob-chat"), (None, "admin-chat")):
        c = Cloud(hosted, make_token(hosted, device, cloud=True, person=person))
        c.c = httpx.Client(base_url=f"http://127.0.0.1:{hosted.port}", timeout=30.0, headers={"host": HOST})
        clients.append(c.start())
    bobs, mine = clients
    try:
        got = bobs.call("join", room="#secret", screen_name="chat-b")
        assert not got["ok"] and got["code"] == "not_found", got
        assert mine.call("join", room="#secret", screen_name="chat-a")["ok"]
    finally:
        for c in clients:
            c.close()
