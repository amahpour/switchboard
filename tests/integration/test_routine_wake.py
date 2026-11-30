"""A cloud agent's wake through a Claude routine (#1060, DESIGN.md §49.17), over the real broker, with a
stand-in for Anthropic's fire endpoint on the loopback (``tests/fakes/fire_endpoint.py``). The real endpoint
is never called.

The clock is a ``FakeClock`` and the waker is ticked by hand (its own loop is held off by a long ``TICK_S``),
so a run's quiet time is advanced, never slept. The waker is told to resolve ``api.anthropic.com`` to the
loopback, to trust the stand-in's certificate and to connect to its port, and that the loopback may be
reached: the request is otherwise the one the broker makes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import FakeClock, InProcBroker
from fakes.fire_endpoint import ROUTINE, TOKEN, URL, FireEndpoint
from pg_suite import stored_text
from test_cloud_agents import Cloud, admin_switch, make_token, room_switch
from test_passkeys import hosted_broker, stop
from test_people import join_as_bob, set_up

from switchboard import routine_wake as pure
from switchboard.broker import agent_tokens, routine_wake
from switchboard.delivery import rules


class World:
    def __init__(self, b: InProcBroker, clock: FakeClock, web: httpx.Client, fire: FireEndpoint) -> None:
        self.b, self.clock, self.web, self.fire = b, clock, web, fire
        self.token = make_token(b, "phone-chat", cloud=True)
        self.tid = int(
            b.on_loop(lambda: b.state.store.agent_token_by_hash(agent_tokens.token_hash(self.token))).id
        )
        self.cloud = Cloud(b, self.token).start()

    def save(self, url: str = URL, token: str = TOKEN, agent: str = "helper") -> httpx.Response:
        return self.web.put(
            f"/api/agent-tokens/{self.tid}/agents/{agent}/wake",
            json={"url": url, "token": token},
            headers=self.b.write_headers(),
        )

    def tick(self) -> None:
        assert self.b.loop is not None
        asyncio.run_coroutine_threadsafe(self.b.state.waker.tick(), self.b.loop).result(30)

    def say(self, text: str) -> int:
        return int(self.b.call("human.say", {"room": "#build", "text": text})["id"])

    def wake(self, agent: str = "helper") -> dict[str, Any]:
        tokens = self.web.get("/api/agent-tokens").json()["tokens"]
        agents = next(t for t in tokens if t["id"] == self.tid)["agents"]
        return next(a for a in agents if a["name"] == agent)["wake"]


@pytest.fixture
def fire() -> Iterator[FireEndpoint]:
    f = FireEndpoint()
    try:
        yield f
    finally:
        f.stop()


@pytest.fixture
def world(tmp_home: Path, monkeypatch: pytest.MonkeyPatch, fire: FireEndpoint) -> Iterator[World]:
    """A desktop broker on a FakeClock with cloud agents on, #build letting them in, and a cloud agent
    ``helper`` (its own token) a member of it; the waker pointed at the stand-in."""
    monkeypatch.setattr(routine_wake, "TICK_S", 3600.0)  # only the test ticks it
    clock = FakeClock()
    b = InProcBroker(tmp_home, clock=clock).start()
    web = b.web_client()
    try:
        b.call("room.create", {"name": "#build"})
        admin_switch(b, True)
        assert room_switch(web, b, "#build", True)["status"] == 200

        def point() -> None:
            w = b.state.waker
            w.resolve, w.context, w.port, w.allow_private = fire.resolve, fire.context, fire.port, True

        b.on_loop(point)
        w = World(b, clock, web, fire)
        assert w.cloud.call("join", room="#build", screen_name="helper")["ok"]
        yield w
        w.cloud.close()
    finally:
        web.close()
        b.stop()


def test_a_mention_fires_the_routine_once_with_switchboards_text_and_never_the_message(world: World) -> None:
    """An @mention of the agent fires its routine: one POST to the routine's path, with the token as a bearer,
    the API version and JSON, and a body that names the room, the name and the message id and nothing of what
    the message said. Fails if the headers are wrong, the message's text is sent, or it fires twice."""
    w = world
    assert w.save().status_code == 200
    w.tick()
    assert w.fire.fires() == []  # nothing addressed to it yet
    mid = w.say("@helper the secret plan is swordfish, take it from here")
    w.tick()
    w.tick()
    fires = w.fire.fires()
    assert len(fires) == 1
    f = fires[0]
    assert f["path"] == f"/v1/claude_code/routines/{ROUTINE}/fire"
    h = f["headers"]
    assert h["authorization"] == f"Bearer {TOKEN}"
    assert h["anthropic-version"] == "2026-10-21" and h["content-type"] == "application/json"
    assert f["body"] == {"text": pure.fire_text("#build", "helper", mid)}
    assert "swordfish" not in str(f)
    wake = w.wake()
    assert wake["last"]["ok"] is True and wake["last"]["result"] == "started a run" and wake["broken"] is None
    # a fire posts nothing in the room
    hist = w.b.call("room.history", {"room": "#build"})
    assert [m["text"] for m in hist["messages"] if "routine" in m["text"].lower()] == []


def test_a_broadcast_or_unaddressed_message_does_not_fire(world: World) -> None:
    """``@here``, ``@everyone`` and a message naming nobody wait for the agent but are not addressed to it.
    Fails if a broadcast starts a cloud run."""
    w = world
    w.save()
    w.say("@here who is around?")
    w.say("@everyone status please")
    w.say("just talking")
    w.tick()
    assert w.fire.fires() == []


def test_what_arrives_during_a_run_waits_for_its_pass_then_fires_once_more(world: World) -> None:
    """A second mention while the run is in flight fires nothing; the run calls pass() and the next tick fires
    once, for the message still waiting. A run that read everything and passed fires nothing more. Fails on
    two runs at once, a run that never ends, or a fire with nothing waiting."""
    w = world
    w.save()
    w.say("@helper first")
    w.tick()
    assert len(w.fire.fires()) == 1
    w.clock.advance(30)
    second = w.say("@helper second")
    w.tick()
    assert len(w.fire.fires()) == 1  # in flight
    assert w.cloud.call("pass", room="#build")["ok"] is True
    w.tick()
    fires = w.fire.fires()
    assert len(fires) == 2 and fires[1]["body"]["text"] == pure.fire_text("#build", "helper", second)
    w.cloud.call("read", room="#build")
    assert w.cloud.call("pass", room="#build")["ok"] is True
    w.tick()
    assert len(w.fire.fires()) == 2


def test_a_run_that_goes_quiet_ends_and_what_waits_fires_again(world: World) -> None:
    """No call from the agent for 20 minutes ends the run; a message that arrived during it fires once more.
    Fails if a run that died holds the wake for good."""
    w = world
    w.save()
    w.say("@helper first")
    w.tick()
    w.clock.advance(60)
    second = w.say("@helper second")
    w.clock.advance(rules.ROUTINE_QUIET_S - 61)
    w.tick()
    assert len(w.fire.fires()) == 1
    w.clock.advance(2)
    w.tick()
    fires = w.fire.fires()
    assert len(fires) == 2 and fires[1]["body"]["text"] == pure.fire_text("#build", "helper", second)


def test_a_message_a_fire_was_sent_for_is_not_fired_for_again(world: World) -> None:
    """A run that ended without reading its message is not woken again for that same message: only a newer
    one fires. Fails if an agent that never reads makes a fire every 20 minutes."""
    w = world
    w.save()
    w.say("@helper first")
    w.tick()
    w.clock.advance(rules.ROUTINE_QUIET_S + 1)
    w.tick()
    assert len(w.fire.fires()) == 1


def test_a_redirect_is_not_followed_and_breaks_the_wake_until_it_is_saved_again(world: World) -> None:
    """A 3xx is never followed (its Location is never requested) and stops the wake, which says why on the
    token's row; it fires again only after it is saved again. Fails if a redirect is followed, retried, or a
    broken wake fires on its own."""
    w = world
    w.save()
    w.fire.status = 302
    w.say("@helper go")
    w.tick()
    assert [r["path"] for r in w.fire.requests] == [f"/v1/claude_code/routines/{ROUTINE}/fire"]
    wake = w.wake()
    assert wake["broken"] == pure.BROKEN["redirect"]
    w.fire.status = 200
    w.clock.advance(7200)
    w.tick()
    assert len(w.fire.fires()) == 1
    assert w.save().status_code == 200
    assert w.wake()["broken"] is None
    w.tick()
    assert len(w.fire.fires()) == 2  # the message that waited fires once it is saved again


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_a_refusal_breaks_the_wake_in_plain_words(world: World, status: int) -> None:
    """A 400, 401, 403 or 404 stops the wake with its own sentence; the answer's own text (which here holds
    the token) is never shown. Fails if a refusal is retried or its text reaches the page."""
    w = world
    w.save()
    w.fire.status = status
    w.say("@helper go")
    w.tick()
    w.clock.advance(3600)
    w.tick()
    assert len(w.fire.fires()) == 1
    wake = w.wake()
    assert wake["broken"] == pure.BROKEN[str(status)]
    assert TOKEN not in str(w.web.get("/api/agent-tokens").json())


def test_a_429_waits_for_its_retry_after_and_a_503_backs_off(world: World) -> None:
    """A 429 is tried again only after its Retry-After; a 503 after a minute, then two. Fails if either is
    retried at once."""
    w = world
    w.save()
    w.fire.answers = [429, 503, 503, 200]
    w.fire.retry_after = "300"
    mid = w.say("@helper go")
    w.tick()
    w.clock.advance(299)
    w.tick()
    assert len(w.fire.fires()) == 1
    w.clock.advance(1)
    w.tick()
    assert len(w.fire.fires()) == 2  # the 503
    w.clock.advance(59)
    w.tick()
    assert len(w.fire.fires()) == 2
    w.clock.advance(1)
    w.tick()
    assert len(w.fire.fires()) == 3  # the second 503
    w.clock.advance(119)
    w.tick()
    assert len(w.fire.fires()) == 3
    w.clock.advance(1)
    w.tick()
    fires = w.fire.fires()
    assert len(fires) == 4 and all(
        f["body"]["text"] == pure.fire_text("#build", "helper", mid) for f in fires
    )
    assert w.wake()["last"]["ok"] is True


def test_a_timeout_is_never_retried_and_counts_as_a_fire(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stand-in holds the request past the deadline: the fire is not sent again (it may have started a
    run), the row says it went with no answer, and it is in flight. Fails if a timeout is retried."""
    w = world
    monkeypatch.setattr(routine_wake, "TIMEOUT_S", 1.0)
    w.save()
    w.fire.hold = True
    w.say("@helper go")
    w.tick()
    w.fire.release.set()
    w.fire.hold = False
    w.clock.advance(300)
    w.tick()
    assert len(w.fire.fires()) == 1
    assert w.wake()["last"]["result"] == pure.RESULTS["unknown"]


def test_never_more_than_ten_fires_an_hour(world: World) -> None:
    """Ten fires in an hour, however fast the runs end; the next waits for the hour. Fails if an agent's
    routine can be fired more than 10 times an hour."""
    w = world
    w.save()
    for n in range(12):
        w.say(f"@helper task {n}")
        w.tick()
        w.cloud.call("read", room="#build")
        w.cloud.call("pass", room="#build")
        w.clock.advance(10)
    assert len(w.fire.fires()) == rules.ROUTINE_MAX_PER_HOUR
    w.clock.advance(3600)
    w.say("@helper later")
    w.tick()
    assert len(w.fire.fires()) == rules.ROUTINE_MAX_PER_HOUR + 1


def test_both_switches_must_be_on(world: World) -> None:
    """With the room's switch or the admin's off, nothing fires (and the member is gone). Fails if a wake
    outlives a no."""
    w = world
    w.save()
    room_switch(w.web, w.b, "#build", False)
    w.say("@helper go")
    w.tick()
    admin_switch(w.b, False)
    w.tick()
    assert w.fire.fires() == []


def test_the_token_is_never_shown_logged_or_stored_in_a_message_and_revoking_removes_it(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """After a save the page shows that it is set and its routine id, never the token or the URL as typed;
    nothing the broker logs, posts or stores as an event or a message holds it. Revoking the token removes the
    wake. Fails if the secret leaks anywhere a person or an agent can read, or outlives its token."""
    w = world
    caplog.set_level(logging.DEBUG)
    r = w.save()
    assert r.status_code == 200 and r.json() == {
        "set": True,
        "routine": ROUTINE,
        "broken": None,
        "last": None,
    }
    w.fire.status = 401
    w.say("@helper go")
    w.tick()
    seen = [
        w.web.get("/api/agent-tokens").text,
        w.web.get("/api/me").text,
        str(w.b.call("room.history", {"room": "#build"})),
        w.web.get("/api/rooms/build/members").text,
        w.web.get("/api/rooms/build/members/helper").text,
        str(w.cloud.call("read", room="#build")),
        caplog.text,
    ]
    for text in seen:
        assert TOKEN not in text and URL not in text
    db = stored_text(w.b.state.paths.db)
    assert db.count(TOKEN) == 1  # its own row, and nowhere else (no event, no message)
    revoked = w.web.post(f"/api/agent-tokens/{w.tid}/revoke", json={}, headers=w.b.write_headers())
    assert revoked.status_code == 200
    assert w.b.on_loop(w.b.state.store.routine_wake_get, w.tid, "helper") is None
    assert TOKEN not in stored_text(w.b.state.paths.db)


def test_members_say_it_wakes_through_a_routine(world: World) -> None:
    """Members shows a cloud agent with a wake as one, with its last fire's time and result. Fails if a woken
    agent still reads as pull only with nothing more, or a fire is not shown."""
    w = world

    def helper() -> dict[str, Any]:
        got = w.web.get("/api/rooms/build/members").json()
        rows = got["members"] if isinstance(got, dict) else got
        return next(m for m in rows if m["name"] == "helper")

    assert helper()["routine"] is None
    w.save()
    w.say("@helper go")
    w.tick()
    routine = helper()["routine"]
    assert routine["ok"] is True and routine["at"] == w.clock.now() and routine["broken"] is False
    assert routine["result"] == pure.RESULTS["ok"]
    detail = w.web.get("/api/rooms/build/members/helper").json()
    assert detail["member"]["routine"] == routine


@pytest.mark.parametrize(
    "body",
    [
        {"url": URL},
        {"token": TOKEN},
        {"url": URL, "token": TOKEN, "extra": 1},
        {"url": URL.replace("https://", "http://"), "token": TOKEN},
        {"url": URL + "?x=1", "token": TOKEN},
        {"url": URL.replace("api.anthropic.com", "api.anthropic.com:8443"), "token": TOKEN},
        {"url": URL, "token": "has a space in it"},
        {"url": URL, "token": "x" * 513},
    ],
)
def test_a_bad_save_is_refused(world: World, body: dict[str, Any]) -> None:
    """A body without both fields, with another field, a URL that is not exactly a fire URL, or a token that
    does not pass is a 400 and saves nothing. Fails if a near miss is stored."""
    w = world
    r = w.web.put(f"/api/agent-tokens/{w.tid}/agents/helper/wake", json=body, headers=w.b.write_headers())
    assert r.status_code == 400
    assert w.b.on_loop(w.b.state.store.routine_wake_get, w.tid, "helper") is None


def test_a_coding_agents_token_takes_no_wake_and_remove_clears_it(world: World) -> None:
    """Only a cloud agent's token takes a wake: a coding agent's answers 404. Remove clears a saved one.
    Fails if a coding agent's token could be given a routine, or Remove leaves the secret."""
    w = world
    coding = w.web.post("/api/agent-tokens", json={"device": "laptop"}, headers=w.b.write_headers()).json()
    r = w.web.put(
        f"/api/agent-tokens/{coding['id']}/agents/helper/wake",
        json={"url": URL, "token": TOKEN},
        headers=w.b.write_headers(),
    )
    assert r.status_code == 404
    listed = next(t for t in w.web.get("/api/agent-tokens").json()["tokens"] if t["id"] == coding["id"])
    assert "wake" not in listed and "agents" not in listed
    w.save()
    gone = w.web.delete(f"/api/agent-tokens/{w.tid}/agents/helper/wake", headers=w.b.write_headers())
    assert gone.status_code == 200 and gone.json() == {"set": False}
    assert TOKEN not in stored_text(w.b.state.paths.db)


def test_only_the_tokens_own_person_sets_or_removes_its_wake() -> None:
    """On a hosted broker bob cannot save or remove a wake on alice's cloud token: 404, as for a token that
    isn't there. Fails if another person can point someone's agent at a routine."""
    clock = FakeClock()
    b = hosted_broker(clock)
    alice = set_up(b)
    bob = join_as_bob(b, alice)
    try:
        admin_switch(b, True)
        r = alice.post("/api/agent-tokens", {"device": "alice-chat", "cloud": True})
        assert r.status_code == 200, r.text
        tid, token = r.json()["id"], r.json()["token"]
        b.call("room.create", {"name": "#build"})
        assert alice.post("/api/rooms/build/command", {"text": "/room cloud on"}).status_code == 200
        chat = Cloud(b, token)
        chat.c = httpx.Client(base_url=b.base, timeout=30.0, headers={"host": "sb.example.com"})
        assert chat.start().call("join", room="#build", screen_name="helper")["ok"]
        chat.close()
        body = {"url": URL, "token": TOKEN}
        path = f"/api/agent-tokens/{tid}/agents/helper/wake"
        got = bob.c.request("PUT", path, json=body, headers=bob.headers(True))
        assert got.status_code == 404
        assert b.on_loop(b.state.store.routine_wake_get, tid, "helper") is None
        mine = alice.c.request("PUT", path, json=body, headers=alice.headers(True))
        assert mine.status_code == 200, mine.text
        gone = bob.c.request("DELETE", path, headers=bob.headers(True))
        assert gone.status_code == 404
        assert b.on_loop(b.state.store.routine_wake_get, tid, "helper") is not None
    finally:
        bob.close()
        alice.close()
        stop(b)


def agent_mentions_helper(w: World) -> int:
    """Another agent's @mention of helper (prio 1): what parks a pull-only member until something reaches
    it."""

    def run() -> int:
        store = w.b.state.store
        room = store.get_room("#build")
        assert room is not None
        p = store.upsert_participant("test", "test:scout", host="")
        store.create_membership(room.id, p.id, "scout")
        m = store.find_member(room.id, "scout")
        assert m is not None
        msg = store.insert_message(
            room.id,
            sender_name="scout",
            sender_kind="agent",
            via="mcp",
            text="@helper can you take the parser?",
            sender_membership_id=m.membership_id,
            sender_harness="test",
            mentions=["helper"],
        )
        w.b.state.runner.execute(w.b.state.engine.on_message(msg.id))
        return int(msg.id)

    return int(w.b.on_loop(run))


@pytest.mark.parametrize("with_wake", [False, True])
def test_a_cloud_agent_is_never_parked_with_or_without_a_wake(world: World, with_wake: bool) -> None:
    """A cloud agent with an agent's @mention waiting is pull only by design (§8.5, §49.16): its member is not
    parked and the watchdog posts no "needs a poke" notice, whether or not it has a routine wake (#1083).
    Fails if a cloud agent is parked again, or the notice comes back."""
    w = world
    if with_wake:
        w.save()
    agent_mentions_helper(w)

    def tick_engine() -> None:
        st = w.b.state
        st.runner.execute(st.engine.tick())

    w.b.on_loop(tick_engine)
    w.clock.advance(w.b.state.cfg.delivery.watchdog_s + 1)
    w.b.on_loop(tick_engine)
    texts = [m["text"] for m in w.b.call("room.history", {"room": "#build"})["messages"]]
    assert not [t for t in texts if "poke" in t or "parked" in t], texts
    got = w.web.get("/api/rooms/build/members").json()
    rows = got["members"] if isinstance(got, dict) else got
    helper = next(m for m in rows if m["name"] == "helper")
    assert helper["parked"] is False and helper["queued"] == 1
    want = "1 unread: its routine wakes it" if with_wake else "1 unread: it reads when you ask it to"
    assert helper["unread_note"] == want
