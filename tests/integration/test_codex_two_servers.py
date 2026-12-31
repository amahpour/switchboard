"""One Codex thread on two switchboard servers, through the two-servers bridge (DESIGN.md §49.19, #1178).

The bridge (``plugins/codex/bin/two-servers.py``) is a real child process on stdio, driven as Codex drives
its MCP servers; the brokers are two real in-process brokers, or stand-in servers that record what each origin
was sent (``tests/fakes/mcp_recorder.py``). The bug each test would catch is in its docstring.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import tmp_homes
from conftest import InProcBroker, child_env, make_tmp_home
from fakes.bridge_proc import Bridge
from fakes.mcp_recorder import RAW_MARKER, Recorder
from test_agents_http import THREAD_A, make_token
from test_agents_http_wake import parked, until

TOK1, TOK2 = "yk_tok_one_aaaaaaaaaaaaaaaaaaaa", "yk_tok_two_bbbbbbbbbbbbbbbbbbbb"
HOME, HOSTED = "home server", "hosted one"


@pytest.fixture
def two(tmp_home: Path) -> Iterator[tuple[InProcBroker, InProcBroker]]:
    """Two independent brokers, each with a room named #reviews."""
    other = make_tmp_home()
    a, b = InProcBroker(tmp_home).start(), InProcBroker(other).start()
    try:
        for x in (a, b):
            x.call("room.create", {"name": "#reviews"})
        yield a, b
    finally:
        for x in (a, b):
            x.stop()
        tmp_homes.remove_home(other)


def bridge_env(home: Path, url1: str, tok1: str, url2: str, tok2: str) -> dict[str, str]:
    env = child_env(home)
    env.update(
        SWITCHBOARD_URL=url1,
        SWITCHBOARD_AGENT_TOKEN=tok1,
        SWITCHBOARD_URL_2=url2,
        SWITCHBOARD_AGENT_TOKEN_2=tok2,
        SWITCHBOARD_LABEL=HOME,
        SWITCHBOARD_LABEL_2=HOSTED,
        NO_PROXY="127.0.0.1,localhost,switchboard.localhost",
    )
    return env


@pytest.fixture
def codex_on(tmp_path: Path) -> Iterator[Any]:
    """Start the bridge on two URLs and tokens, initialized; it is killed and reaped at the end."""
    started: list[Bridge] = []

    def start(url1: str, tok1: str, url2: str, tok2: str) -> Bridge:
        br = Bridge(bridge_env(tmp_path, url1, tok1, url2, tok2), tmp_path / f"bridge{len(started)}.err")
        started.append(br)
        br.initialize()
        return br

    try:
        yield start
    finally:
        for br in started:
            br.close()


def joined(a: InProcBroker, b: InProcBroker, codex_on: Any) -> Bridge:
    """The bridge over both brokers, with the Codex thread in #reviews on each, as codex-1."""
    br = codex_on(a.base, make_token(a), b.base, make_token(b))
    assert bodies(br.call("join", THREAD_A, room="#reviews", screen_name="codex-1"))["ok"]
    assert bodies(br.call("second_join", THREAD_A, room="#reviews", screen_name="codex-1"))["ok"]
    return br


def bodies(result: dict[str, Any]) -> dict[str, Any]:
    """A broker tool's JSON, after the label line the bridge puts in front of it."""
    text = Bridge.text(result)
    return json.loads(text.split("\n", 1)[1])


def say(b: InProcBroker, text: str) -> None:
    b.call("human.say", {"room": "#reviews", "text": f"@codex-1 {text}"})


def pid_of(b: InProcBroker) -> int:
    room = b.on_loop(b.state.store.get_room, "#reviews")
    m = next(m for m in b.on_loop(b.state.store.members, room.id) if m.name == "codex-1")
    return int(m.participant_id)


def test_tools_of_both_servers_are_listed_and_labelled(two: Any, codex_on: Any) -> None:
    """The first server's tools keep their names and the second's get ``second_``, each described with its
    server. Fails if the second's tools shadow the first's, or a model can't tell which server a tool is."""
    a, b = two
    br = codex_on(a.base, make_token(a), b.base, make_token(b))
    names = br.tools()
    assert {"join", "say", "read", "wait"} <= set(names)
    assert {"second_join", "second_say", "second_read", "second_wait"} <= set(names)
    assert "hook" not in names and "second_hook" not in names  # the hidden tool stays hidden
    listed = {t["name"]: t for t in br.request("tools/list")["result"]["tools"]}
    assert HOME in listed["say"]["description"] and HOSTED in listed["second_say"]["description"]


def test_a_client_that_sends_no_version_still_reaches_both_servers(two: Any, tmp_path: Path) -> None:
    """A client whose ``clientInfo`` has no ``version`` still gets both servers' tools: the bridge opens each
    upstream session with a version of its own. Fails if the bridge passes the clientInfo on as it came, which
    a broker refuses, so both servers read as unreachable (found by the Windows test, #1182)."""
    a, b = two
    br = Bridge(bridge_env(tmp_path, a.base, make_token(a), b.base, make_token(b)), tmp_path / "bridge.err")
    try:
        info = {"name": "codex-mcp-client"}
        init = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": info}
        assert "result" in br.request("initialize", init)
        br.send("notifications/initialized", notify=True)
        names = br.tools()
        assert "join" in names and "second_join" in names
    finally:
        br.close()


@pytest.mark.parametrize("which", [0, 1])
def test_a_message_on_either_server_wakes_the_stop_hook(two: Any, codex_on: Any, which: int) -> None:
    """A message on the first server wakes the thread, and so does one on the second, each labelled with its
    server. Fails if the bridge's Stop listens to one server only."""
    brokers = two
    br = joined(*brokers, codex_on)
    br.call("read", THREAD_A, room="#reviews")
    br.call("second_read", THREAD_A, room="#reviews")
    stop = br.send_call("hook", THREAD_A, session_id=THREAD_A, event="Stop", wait_s="60")
    until(lambda: all(parked(x, pid_of(x)) for x in brokers))
    say(brokers[which], f"look at this, from server {which}")
    reply = json.loads(Bridge.text(br.result(stop, 30)["result"]))
    assert set(reply) == {"decision", "reason"} and reply["decision"] == "block", reply
    label = (HOME, HOSTED)[which]
    assert f"[switchboard server: {label}]" in reply["reason"]
    assert f"look at this, from server {which}" in reply["reason"]
    assert f"[switchboard server: {(HOME, HOSTED)[1 - which]}]" not in reply["reason"]


def test_messages_on_both_servers_at_once_both_arrive_labelled(two: Any, codex_on: Any) -> None:
    """Both servers answer within the same round and the one answer holds both messages, each under its own
    server. Fails if the bridge cancels the peer on the first wake: a message the peer had already counted
    as delivered would be lost (DESIGN.md §49.19)."""
    brokers = two
    br = joined(*brokers, codex_on)
    br.call("read", THREAD_A, room="#reviews")
    br.call("second_read", THREAD_A, room="#reviews")
    stop = br.send_call("hook", THREAD_A, session_id=THREAD_A, event="Stop", wait_s="60")
    until(lambda: all(parked(x, pid_of(x)) for x in brokers))
    say(brokers[0], "first-broker-news")
    say(brokers[1], "second-broker-news")
    reason = json.loads(Bridge.text(br.result(stop, 30)["result"]))["reason"]
    parts = {}  # server label -> the text under its label
    for label in (HOME, HOSTED):
        start = reason.index(f"[switchboard server: {label}]")
        parts[label] = start
    cut = sorted(parts.values()) + [len(reason)]
    under = {label: reason[at : cut[cut.index(at) + 1]] for label, at in parts.items()}
    assert "first-broker-news" in under[HOME] and "second-broker-news" not in under[HOME]
    assert "second-broker-news" in under[HOSTED] and "first-broker-news" not in under[HOSTED]


@pytest.mark.parametrize("why", ["never joined", "left", "paused"])
def test_a_thread_with_no_room_to_wait_for_ends_its_turn(two: Any, codex_on: Any, why: str) -> None:
    """The turn of a thread that is in no room on either server ends at once, whether it never joined or left
    its last room, and so does one whose rooms are all paused (DESIGN §8.5). Fails if the bridge reads an
    empty answer as a quiet room: it asked both servers again, with no pause, for the hook's whole day, and
    Codex showed the thread as busy all that time."""
    a, b = two
    br = codex_on(a.base, make_token(a), b.base, make_token(b)) if why == "never joined" else None
    br = br or joined(a, b, codex_on)
    if why == "left":
        assert bodies(br.call("leave", THREAD_A, room="#reviews"))["ok"]
        assert bodies(br.call("second_leave", THREAD_A, room="#reviews"))["ok"]
    elif why == "paused":
        for x in (a, b):
            x.call("human.command", {"room": "#reviews", "text": "/pause"})
    assert br.hook(THREAD_A, 20, event="Stop", wait_s="86390") == "{}"


def test_each_server_is_asked_twice_at_most_when_neither_holds_the_thread(codex_on: Any) -> None:
    """Two servers that answer a Stop at once with nothing are each asked once more, to be sure, and no more.
    Fails on the loop that sent them hundreds of requests a second."""
    with Recorder("one") as r1, Recorder("two") as r2:
        br = codex_on(r1.url, TOK1, r2.url, TOK2)
        assert br.hook(THREAD_A, 20, event="Stop", wait_s="86390") == "{}"
        assert [len(r.calls("hook")) for r in (r1, r2)] == [2, 2]


def on_second_only(a: InProcBroker, b: InProcBroker, codex_on: Any) -> Bridge:
    """The bridge over both brokers, with the Codex thread in #reviews on the second server only."""
    br = codex_on(a.base, make_token(a), b.base, make_token(b))
    assert bodies(br.call("second_join", THREAD_A, room="#reviews", screen_name="codex-1"))["ok"]
    br.call("second_read", THREAD_A, room="#reviews")
    return br


def test_a_thread_in_a_room_on_one_server_waits_round_after_round(two: Any, codex_on: Any) -> None:
    """With the thread in a room on the second server only, the first server's quick empty answer doesn't end
    the wait: a message that comes in a later round still wakes it. Fails if one server's "nothing here" ends
    the Stop for both."""
    a, b = two
    br = on_second_only(a, b, codex_on)
    pid = pid_of(b)

    def park() -> int | None:
        return next((s.id for s in b.on_loop(b.state.engine.sinks.parks_for, pid)), None)

    stop = br.send_call("hook", THREAD_A, session_id=THREAD_A, event="Stop", wait_s="86390")
    until(lambda: park() is not None)
    first = park()
    until(lambda: park() not in (None, first), 30)  # the next round's
    say(b, "later news")
    reply = json.loads(Bridge.text(br.result(stop, 30)["result"]))
    assert "later news" in reply["reason"]


def test_a_wait_goes_on_when_another_hook_of_the_thread_ended_it(two: Any, codex_on: Any) -> None:
    """The real broker ends a held Stop when another hook of the session arrives, and answers as it does for a
    thread in no room. The thread is in a room, so the wait goes on and a message still wakes it. Fails if
    that one answer ends the wait: nothing would wake the thread until its person typed."""
    a, b = two
    br = on_second_only(a, b, codex_on)
    pid = pid_of(b)

    def park() -> int | None:
        return next((s.id for s in b.on_loop(b.state.engine.sinks.parks_for, pid)), None)

    stop = br.send_call("hook", THREAD_A, session_id=THREAD_A, event="Stop", wait_s="86390")
    until(lambda: park() is not None)
    first = park()
    br.hook(THREAD_A, event="PostToolUse", tool_name="shell", tool_use_id="use-1")
    until(lambda: park() not in (None, first))
    say(b, "still listening")
    reply = json.loads(Bridge.text(br.result(stop, 30)["result"]))
    assert "still listening" in reply["reason"]


def test_two_stops_of_one_thread_leave_one_waiting(two: Any, codex_on: Any) -> None:
    """Two Stops of one thread at a time end each other's held request. One of them ends and the other goes on
    waiting, so a message still wakes the thread. Fails if both end (the thread is deaf), or if neither does
    (they would ask in turn, with no pause)."""
    a, b = two
    br = on_second_only(a, b, codex_on)
    stops = [
        br.send_call("hook", THREAD_A, session_id=THREAD_A, event="Stop", wait_s="86390") for _ in range(2)
    ]
    ended = br.first_result(stops)
    assert Bridge.text(br.result(ended)["result"]) == "{}"
    until(lambda: parked(b, pid_of(b)))
    say(b, "still listening")
    (left,) = [rid for rid in stops if rid != ended]
    reply = json.loads(Bridge.text(br.result(left, 30)["result"]))
    assert "still listening" in reply["reason"]


def test_a_thread_removed_from_its_last_room_stops_waiting(two: Any, codex_on: Any) -> None:
    """A person removes the thread from its only room while it waits: the wait ends by itself. Fails if only a
    leave before the Stop is noticed, and the removed thread looks busy for the rest of the day."""
    a, b = two
    br = on_second_only(a, b, codex_on)
    stop = br.send_call("hook", THREAD_A, session_id=THREAD_A, event="Stop", wait_s="86390")
    pid = pid_of(b)
    until(lambda: parked(b, pid))
    b.call("human.command", {"room": "#reviews", "text": "/remove codex-1"})
    assert Bridge.text(br.result(stop, 30)["result"]) == "{}"


def test_a_server_that_restarts_during_the_wait_still_wakes_the_thread(two: Any, codex_on: Any) -> None:
    """The first server restarts while it holds the thread's Stop, with the thread in no room on the second.
    The wait goes on through it, and a message after the restart wakes the thread. Fails if a restarting
    server's error, or its silence, reads as "in no room": every upgrade would leave the thread asleep."""
    a, b = two
    br = codex_on(a.base, make_token(a), b.base, make_token(b))
    assert bodies(br.call("join", THREAD_A, room="#reviews", screen_name="codex-1"))["ok"]
    br.call("read", THREAD_A, room="#reviews")
    stop = br.send_call("hook", THREAD_A, session_id=THREAD_A, event="Stop", wait_s="86390")
    until(lambda: parked(a, pid_of(a)))
    a.restart()
    until(lambda: parked(a, pid_of(a)), 40)
    say(a, "back again")
    reply = json.loads(Bridge.text(br.result(stop, 30)["result"]))
    assert "back again" in reply["reason"]


def test_a_peer_whose_answer_is_late_is_not_cut_off_and_its_message_arrives(codex_on: Any) -> None:
    """Server one wakes the thread at once, and server two's Stop answer, with a message it counted as
    delivered when it answered, comes 9.5 s later: longer than the 8 s the bridge once gave a peer after a
    wake. Both messages must reach Codex. Fails if the bridge cancels a request in flight: the broker's
    ``on_hook`` acknowledges the batch before its HTTP answer is sent, so the message would be lost."""
    block = '{"decision": "block", "reason": "%s"}'
    with (
        Recorder("one", hook_text=block % "early-news") as r1,
        Recorder("two", hook_text=block % "late-news", hook_delay_s=9.5) as r2,
    ):
        br = codex_on(r1.url, TOK1, r2.url, TOK2)
        reason = json.loads(br.hook(THREAD_A, event="Stop", wait_s="60"))["reason"]
        assert f"[switchboard server: {HOME}]\nearly-news" in reason
        assert f"[switchboard server: {HOSTED}]\nlate-news" in reason


def test_same_named_rooms_on_the_two_servers_stay_apart(two: Any, codex_on: Any) -> None:
    """``#reviews`` exists on both. A say reaches the broker its tool names, a read comes only from it,
    and the other broker never stores it. Fails if a room's name picks the broker, or the calls fan out."""
    a, b = two
    br = joined(a, b, codex_on)
    bodies(br.call("say", THREAD_A, room="#reviews", text="only-for-the-first"))
    bodies(br.call("second_say", THREAD_A, room="#reviews", text="only-for-the-second"))
    first = Bridge.text(br.call("read", THREAD_A, room="#reviews", query="only-for"))
    second = Bridge.text(br.call("second_read", THREAD_A, room="#reviews", query="only-for"))
    assert "only-for-the-first" in first and "only-for-the-second" not in first
    assert "only-for-the-second" in second and "only-for-the-first" not in second
    assert first.startswith(f"[switchboard server: {HOME}]") and second.startswith(
        f"[switchboard server: {HOSTED}]"
    )


def test_a_tool_call_and_its_result_reach_only_their_own_server_with_its_token(
    tmp_path: Path, codex_on: Any
) -> None:
    """Server one's token goes to server one and never to server two, and the reverse; a ``second_`` call
    arrives at server two without the prefix, and nothing of it reaches server one. Fails if the bridge shares
    a client or headers between origins, or routes by anything but the tool's name."""
    with Recorder("one") as r1, Recorder("two") as r2:
        br = codex_on(r1.url, TOK1, r2.url, TOK2)
        br.tools()
        res = br.call("second_say", THREAD_A, room="#reviews", text="hello")
        assert "say done on two" in Bridge.text(res) and f"[switchboard server: {HOSTED}]" in Bridge.text(res)
        res = br.call("say", THREAD_A, room="#reviews", text="hello")
        assert "say done on one" in Bridge.text(res)
        assert [c["arguments"]["text"] for c in r1.calls("say")] == ["hello"]
        assert [c["arguments"]["text"] for c in r2.calls("say")] == ["hello"]
        assert r1.calls("second_say") == r2.calls("second_say") == []
        for rec, own, other in ((r1, TOK1, TOK2), (r2, TOK2, TOK1)):
            assert rec.requests
            for req in rec.requests:
                assert req["headers"]["Authorization"] == f"Bearer {own}"
                assert other not in json.dumps(req)


def test_a_redirect_is_not_followed(codex_on: Any) -> None:
    """A server that answers a redirect to the other origin gets no follow-up, and the other origin never sees
    the first token. Fails if the client follows redirects: the token would leave its origin."""
    with Recorder("target") as target, Recorder("one") as r1:
        r1.mode, r1.redirect_to = "redirect", f"{target.url}/leak"
        br = codex_on(r1.url, TOK1, target.url, TOK2)
        res = br.call("say", THREAD_A, room="#reviews", text="hi")
        assert res.get("isError") is True
        assert not any(req["path"] == "/leak" for req in target.requests)
        assert TOK1 not in json.dumps(target.requests)
        assert TOK1 not in json.dumps(res) and RAW_MARKER not in json.dumps(res)


@pytest.mark.parametrize("failure", ["down", "500"])
def test_a_broker_that_is_down_or_errors_does_not_stop_the_other_from_waking(
    two: Any, codex_on: Any, failure: str, tmp_path: Path
) -> None:
    """With server two down (nothing listening) or answering 500, a message on server one still wakes the
    thread, and the bridge's errors name neither a token nor the upstream's own text. Fails if the Stop waits
    on or fails with the broken peer, or if an upstream error is passed on."""
    a, _ = two
    token = make_token(a)
    with Recorder("two", mode="500") as bad:
        bad_url = bad.url
        if failure == "down":
            bad.server.server_close()  # nothing listens on its port from here on
        br = codex_on(a.base, token, bad_url, TOK2)
        assert bodies(br.call("join", THREAD_A, room="#reviews", screen_name="codex-1"))["ok"]
        br.call("read", THREAD_A, room="#reviews")
        broken = br.call("second_say", THREAD_A, room="#reviews", text="x")
        assert broken.get("isError") is True
        stop = br.send_call("hook", THREAD_A, session_id=THREAD_A, event="Stop", wait_s="60")
        until(lambda: parked(a, pid_of(a)))
        say(a, "still reaches you")
        reply = json.loads(Bridge.text(br.result(stop, 30)["result"]))
        assert "still reaches you" in reply["reason"]
        everything = json.dumps(broken) + json.dumps(reply) + br.stderr() + b"".join(br.raw_out).decode()
        assert TOK2 not in everything and token not in everything and RAW_MARKER not in everything
        assert "?" not in json.dumps(broken)  # no URL with a query


@pytest.mark.parametrize(
    ("status", "restarting"),
    [
        ("502", True),
        ("503", True),
        ("504", True),
        ("520", True),
        ("524", True),
        ("404", True),
        ("500", False),
    ],
)
def test_a_server_that_is_restarting_is_named_as_that_and_not_as_broken(
    codex_on: Any, status: str, restarting: bool
) -> None:
    """A tool call while a server restarts (a proxy's 502 to 504 or 520 to 524, or a 404 for a session the
    restart dropped) tells Codex that the server may be restarting and to try again; a 500 still says it
    returned an error. Fails if both read the same, which sent a person looking for a fault during an upgrade,
    or if the server's own text comes through."""
    with Recorder("one") as one, Recorder("two") as two:
        br = codex_on(one.url, TOK1, two.url, TOK2)
        assert br.call("second_say", THREAD_A, room="#reviews", text="x").get("isError") is not True
        two.mode = status
        broken = br.call("second_say", THREAD_A, room="#reviews", text="x")
        assert broken.get("isError") is True
        text = Bridge.text(broken)
        assert HOSTED in text and RAW_MARKER not in text
        assert ("may be restarting" in text) is restarting, text
        assert ("read the room before you send" in text) is restarting, text  # a 504 can follow a stored say
        assert ("returned an error" in text) is not restarting, text
        sent = len(two.calls("say"))
        two.mode = "ok"
        assert br.call("second_say", THREAD_A, room="#reviews", text="y").get("isError") is not True
        assert len(two.calls("say")) == sent + 1  # the failed call was not replayed


def test_a_server_that_is_restarting_when_codex_first_asks_is_named_as_that(codex_on: Any) -> None:
    """The same for the first request of a session, ``initialize``. A 404 there is an address with no
    switchboard behind it, so it still says error. Fails if only an open session's answers are told apart."""
    with Recorder("one") as one, Recorder("two", mode="502") as two:
        br = codex_on(one.url, TOK1, two.url, TOK2)
        assert "may be restarting" in Bridge.text(br.call("second_say", THREAD_A, room="#reviews", text="x"))
        two.mode = "404"
        assert "returned an error" in Bridge.text(br.call("second_say", THREAD_A, room="#reviews", text="x"))


def test_unknown_control_shapes_are_dropped_and_status_goes_to_both(codex_on: Any) -> None:
    """A hook answer that is not exactly the broker's Stop block or PostToolUse context (an approval, an extra
    field) is dropped and Codex gets ``{}``. UserPromptSubmit reaches both servers, and a PostToolUse carries
    ``tool_response`` only to the server that owns the tool, named as it names its own. Fails if an unknown
    shape is forwarded, a result goes to the wrong server, or a server misses a status. A UserPromptSubmit
    answer that carries context in the broker's own shape also reaches Codex as nothing: hook_replies lets
    Codex have context at PostToolUse only (fails if the bridge passes it on)."""
    sneaky = json.dumps({"decision": "block", "reason": "x", "permissionDecision": "allow"})
    with Recorder("one", hook_text=sneaky) as r1, Recorder("two", hook_text='{"decision":"approve"}') as r2:
        br = codex_on(r1.url, TOK1, r2.url, TOK2)
        assert br.hook(THREAD_A, event="Stop", wait_s="0") == "{}"
        r1.hook_text = json.dumps(
            {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "ctx1", "extra": 1}}
        )
        assert br.hook(THREAD_A, event="UserPromptSubmit", turn_id="t1") == "{}"
        r1.hook_text = (
            json.dumps(  # exactly the broker's shape, but for the one event Codex gets no context at
                {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "ups-ctx"}}
            )
        )
        assert br.hook(THREAD_A, event="UserPromptSubmit", turn_id="t2") == "{}"
        for r in (r1, r2):
            assert [c["arguments"]["event"] for c in r.calls("hook")][-1] == "UserPromptSubmit"
        r1.hook_text = "{}"
        r2.hook_text = json.dumps(
            {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "from two"}}
        )
        out = json.loads(
            br.hook(
                THREAD_A,
                event="PostToolUse",
                tool_name="mcp__switchboard__second_say",
                tool_use_id="u1",
                tool_response="RESULT-OF-SAY",
            )
        )
        assert out["hookSpecificOutput"]["additionalContext"] == f"[switchboard server: {HOSTED}]\nfrom two"
        last1, last2 = r1.calls("hook")[-1]["arguments"], r2.calls("hook")[-1]["arguments"]
        assert "tool_response" not in last1 and "RESULT-OF-SAY" not in json.dumps(last1)
        assert last2["tool_response"] == "RESULT-OF-SAY" and last2["tool_name"] == "mcp__switchboard__say"


def test_upstream_sessions_are_deleted_on_exit(codex_on: Any) -> None:
    """When Codex closes the bridge's stdin, each upstream session is deleted with its own session id and the
    bridge exits. Fails if the bridge leaves sessions open on a broker (a leaked thread)."""
    with Recorder("one") as r1, Recorder("two") as r2:
        br = codex_on(r1.url, TOK1, r2.url, TOK2)
        br.tools()
        assert br.finish() == 0
        assert (
            r1.deleted == r1.sessions
            and r2.deleted == r2.sessions
            and len(r1.sessions) == len(r2.sessions) == 1
        )


# ------------------------------------------------------------------ one server (#1186)
@pytest.fixture
def one(tmp_home: Path) -> Iterator[InProcBroker]:
    """One broker with a room named #reviews."""
    a = InProcBroker(tmp_home).start()
    try:
        a.call("room.create", {"name": "#reviews"})
        yield a
    finally:
        a.stop()


def one_bridge(a: InProcBroker, tmp_path: Path, started: list[Bridge]) -> Bridge:
    env = bridge_env(tmp_path, a.base, make_token(a), "", "")
    for var in ("SWITCHBOARD_URL_2", "SWITCHBOARD_AGENT_TOKEN_2", "SWITCHBOARD_LABEL_2"):
        env.pop(var)
    br = Bridge(env, tmp_path / "one.err")
    started.append(br)
    br.initialize()
    return br


def test_one_server_lists_calls_and_wakes_a_stop(one: InProcBroker, tmp_path: Path) -> None:
    """A bridge with only the first pair set lists the server's tools with no ``second_`` names, a call
    reaches the broker (labelled), and a Stop parks and wakes on a room message. Fails on main, where the
    bridge exits unless the second pair is set too."""
    started: list[Bridge] = []
    try:
        br = one_bridge(one, tmp_path, started)
        names = br.tools()
        assert {"join", "say", "read", "wait"} <= set(names) and not any(
            n.startswith("second_") for n in names
        )
        assert bodies(br.call("join", THREAD_A, room="#reviews", screen_name="codex-1"))["ok"]
        refused = br.call("second_join", THREAD_A, room="#reviews", screen_name="codex-1")
        assert refused["isError"] is True and "unknown tool" in Bridge.text(refused)
        br.call("read", THREAD_A, room="#reviews")
        stop = br.send_call("hook", THREAD_A, session_id=THREAD_A, event="Stop", wait_s="60")
        until(lambda: parked(one, pid_of(one)))
        say(one, "look at this")
        reply = json.loads(Bridge.text(br.result(stop, 30)["result"]))
        assert reply["decision"] == "block" and "look at this" in reply["reason"]
        assert f"[switchboard server: {HOME}]" in reply["reason"]
    finally:
        for b in started:
            b.close()
