"""Antigravity CLI over HTTPS (DESIGN.md §49.20, #1246): its MCP client and its plugin's hook script against
an in-process broker.

The MCP requests are the ones agy 1.6.4 sent (``tests/fixtures/payloads/antigravity/https_mcp.jsonl``): client
``antigravity-client``, MCP 2026-07-28 (no ``initialize``), and the conversation in the ``_meta`` of each
``tools/call``. The hooks are the plugin's own script, run as agy runs it
(``tests/fakes/antigravity_agent.py``), with a recorded payload on stdin and the address and token in agy's
config.json; what it prints is what agy would read."""

from __future__ import annotations

import copy
import json
import re
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import InProcBroker
from fakes.antigravity_agent import FIX, PLUGIN, SID, SUB, AgyHome
from fakes.waiting import wait_for
from test_agents_http import make_token, sse_result

MCP = [json.loads(line) for line in (FIX / "https_mcp.jsonl").read_text().splitlines()]
CALL = next(r for r in MCP if r["method"] == "tools/call")
TOKEN = re.compile(r"yk:b(\d+)\.[0-9a-f]{8}")
CONVERSATION = "antigravity.google/conversation_id"
ROOT = "antigravity.google/root_conversation_id"
FAST = {"SWITCHBOARD_ANTIGRAVITY_WATCH_S": "0.05"}


class Agy:
    """One agy process's MCP client as it was recorded: stateless requests, its client name and the
    conversation of each call in ``_meta`` (a subagent's has its own conversation and its parent's root)."""

    def __init__(self, b: InProcBroker, token: str, sid: str | None = SID, root: str | None = SID) -> None:
        self.c = httpx.Client(base_url=b.base, timeout=30.0)
        self.token, self.sid, self.root = token, sid, root
        self.n = 10

    def call(self, tool: str, client: str | None = None, **arguments: Any) -> dict[str, Any]:
        self.n += 1
        body = copy.deepcopy(CALL["body"])
        body["id"] = self.n
        body["params"]["name"] = tool
        body["params"]["arguments"] = arguments
        meta = body["params"]["_meta"]
        for key, value in ((CONVERSATION, self.sid), (ROOT, self.root)):
            if value is None:
                meta.pop(key, None)
            else:
                meta[key] = value
        if client is not None:
            meta["io.modelcontextprotocol/clientInfo"]["name"] = client
        headers = {k: v for k, v in CALL["headers"].items() if k not in ("authorization", "mcp-name")}
        headers.update({"authorization": f"Bearer {self.token}", "mcp-name": tool})
        r = self.c.post("/mcp", json=body, headers=headers)
        assert r.status_code == 200, r.text
        return json.loads(sse_result(r)["result"]["content"][0]["text"])


def row(b: InProcBroker, name: str) -> dict[str, Any]:
    who = b.call("room.who", {"room": "#build"})
    return next(m for m in who["members"] if m["name"] == name)


def parked(b: InProcBroker) -> bool:
    return bool(b.on_loop(lambda: list(b.state.engine.sinks.open_sinks())))


class Held:
    """A Stop hook running in the background, as agy holds it while the session is idle."""

    def __init__(self, home: AgyHome, p: dict[str, Any], **env: str) -> None:
        self.out: str | None = None
        self.thread = threading.Thread(target=self._run, args=(home, p, env), daemon=True)
        self.thread.start()

    def _run(self, home: AgyHome, p: dict[str, Any], env: dict[str, str]) -> None:
        self.out = home.run(p, timeout=60, **env)

    def result(self) -> str:
        self.thread.join(30)
        assert not self.thread.is_alive(), "the held Stop hook did not answer"
        assert self.out is not None
        return self.out


@pytest.fixture
def joined(broker: InProcBroker, tmp_path: Path) -> tuple[InProcBroker, Agy, AgyHome]:
    broker.call("room.create", {"name": "#build"})
    token = make_token(broker)
    home = AgyHome(tmp_path / "agy", broker.base, token)
    g = Agy(broker, token)
    res = g.call("join", room="#build", screen_name="antigravity-1")
    assert res["ok"], res
    return broker, g, home


def test_an_antigravity_session_joins_by_its_conversation_and_a_subagents_call_is_refused(
    broker: InProcBroker,
) -> None:
    """agy's client name is served, the session is the conversation its call names, on the token's device,
    with agy's tier. A call with no conversation, or with a root that is another conversation's (a
    subagent's), names no session and is refused with one plain sentence; so is a client of another name (a
    call with a conversation and no root is the conversation's own). Two conversations are two members. Fails
    if a subagent can join or post as its parent, or agy is refused as unsupported."""
    broker.call("room.create", {"name": "#build"})
    token = make_token(broker)
    g = Agy(broker, token)
    res = g.call("join", room="#build", screen_name="antigravity-1")
    assert res["ok"] and res["tier"] == "antigravity:https", res
    m = row(broker, "antigravity-1")
    assert (m["harness"], m["host"], m["tier"]) == ("antigravity", "laptop", "antigravity:https"), m
    assert g.call("say", room="#build", text="hello")["ok"]
    two = Agy(broker, token, sid=SUB, root=SUB)
    assert two.call("join", room="#build", screen_name="antigravity-2")["ok"]
    assert row(broker, "antigravity-2")["harness"] == "antigravity"
    sub = Agy(broker, token, sid=SUB, root=SID)  # the conversation of a subagent of the first
    for call in (
        sub.call("join", room="#build", screen_name="antigravity-3"),
        sub.call("say", room="#build", text="as my parent"),
        Agy(broker, token, sid=None, root=None).call("join", room="#build", screen_name="antigravity-4"),
        Agy(broker, token, sid=None, root=SID).call("say", room="#build", text="no conversation"),
    ):
        assert call["ok"] is False and "names no session of its own" in call["error"], call
    # the root decides only when it is there: the conversation's own call without one is the conversation's
    assert Agy(broker, token, sid=SID, root=None).call("say", room="#build", text="no root")["ok"]
    # a root that is there and is not the conversation's own (even one that isn't text) is a subagent's
    odd = Agy(broker, token)
    odd.root = 7  # type: ignore[assignment]
    assert odd.call("say", room="#build", text="odd root")["ok"] is False
    who = [m["name"] for m in broker.call("room.who", {"room": "#build"})["members"]]
    assert sorted(n for n in who if n.startswith("antigravity")) == ["antigravity-1", "antigravity-2"]
    lines = [x["text"] for x in broker.call("room.history", {"room": "#build"})["messages"]]
    assert "hello" in lines and "as my parent" not in lines and "odd root" not in lines
    other = g.call("say", client="antigravity-client-2", room="#build", text="x")
    assert other["ok"] is False and "Antigravity" in other["error"], other


def test_status_follows_the_hooks_and_a_held_stop_wakes_the_session(joined: Any) -> None:
    """SessionStart and a Stop make it idle, a turn's first model call busy; an idle session's Stop hook is
    held, and a person's @mention answers it with ``decision: continue`` and the message, which the script
    prints; the continued turn's next model call confirms the wake, and the turn's Stop is held again. Fails
    if the script or the broker answers a Stop with anything else, or a held Stop is not filled."""
    b, g, home = joined
    assert home.run(home.payload("SessionStart.json")) == ""
    assert row(b, "antigravity-1")["status"] == "idle"
    assert home.run(home.payload("PreInvocation_prompt.json")) == ""
    assert row(b, "antigravity-1")["status"] == "busy"
    stop = Held(home, home.payload("Stop.json"))
    wait_for(lambda: parked(b) and row(b, "antigravity-1")["status"] == "idle", 10, what="the held Stop")
    msg = b.call("human.say", {"room": "#build", "text": "@antigravity-1 look at the build"})
    printed = json.loads(stop.result())
    assert set(printed) == {"decision", "reason"} and printed["decision"] == "continue", printed
    assert "look at the build" in printed["reason"] and f"id={msg['id']}" in printed["reason"], printed
    assert row(b, "antigravity-1")["status"] == "busy"
    bid = int(TOKEN.search(printed["reason"]).group(1))
    assert b.on_loop(b.state.store.get_batch, bid).state == "offered"
    assert (
        home.run(home.payload("PreInvocation_continuation.json")) == ""
    )  # the model call the continue started
    assert b.on_loop(b.state.store.get_batch, bid).state == "confirmed"
    assert g.call("say", room="#build", text="on it")["ok"]
    again = Held(home, home.payload("Stop_continuation.json"))
    wait_for(lambda: parked(b), 10, what="the continued turn's Stop to be held")
    b.call("human.say", {"room": "#build", "text": "@antigravity-1 and one more"})
    assert json.loads(again.result())["decision"] == "continue"


def test_a_busy_session_hears_a_priority_message_at_its_next_model_call_and_only_as_injected_steps(
    joined: Any,
) -> None:
    """A mention for a busy session reaches it at its next model call, the turn's first and a later one alike,
    as ``injectSteps`` with one system message; a tool's hook prints nothing, whatever a tool it was (agy
    could only replace the tool's result with it). Fails if the context is printed anywhere else or in another
    shape."""
    b, _g, home = joined
    home.run(home.payload("PreInvocation_prompt.json"))
    b.call("human.say", {"room": "#build", "text": "@antigravity-1 stop and check the tests"})
    assert home.run(home.payload("PostToolUse_read_file.json")) == ""
    assert home.run(home.payload("PostToolUse_mcp.json")) == ""
    printed = json.loads(home.run(home.payload("PreInvocation_after_tool.json")))
    assert set(printed) == {"injectSteps"}, printed
    [step] = printed["injectSteps"]
    assert set(step) == {"systemMessage"} and set(step["systemMessage"]) == {"systemMessage"}
    assert "stop and check the tests" in step["systemMessage"]["systemMessage"]
    assert row(b, "antigravity-1")["status"] == "busy"
    # and at the first model call of a turn, which the broker reads as the person's prompt
    home.run(home.payload("Stop.json", terminationReason="MAX_STEPS"))
    b.call("human.say", {"room": "#build", "text": "@antigravity-1 one more for the next turn"})
    printed = json.loads(home.run(home.payload("PreInvocation_prompt.json")))
    assert "one more for the next turn" in printed["injectSteps"][0]["systemMessage"]["systemMessage"]


def test_a_switchboard_tools_answer_confirms_what_it_read(joined: Any) -> None:
    """The script reports a switchboard tool's PostToolUse with only the batch tokens of its answer; those
    confirm the batch the session read (it is then in its context). Fails if the report confirms nothing."""
    b, g, home = joined
    home.run(home.payload("PreInvocation_prompt.json"))
    sent = b.call("human.say", {"room": "#build", "text": "@antigravity-1 read this"})
    read = g.call("read", room="#build")
    tokens = " ".join(TOKEN.findall(json.dumps(read))) or json.dumps(read)
    bids = [int(t) for t in re.findall(r"yk:b(\d+)\.", json.dumps(read))]
    assert bids, read
    assert b.on_loop(b.state.store.get_batch, bids[0]).state == "offered", tokens
    own = home.payload("PostToolUse_mcp.json", result=json.dumps(read))
    own["toolCall"]["args"]["ToolName"] = "read"
    assert home.run(own) == ""
    assert b.on_loop(b.state.store.get_batch, bids[0]).state == "confirmed"
    assert sent["id"] and row(b, "antigravity-1")["status"] == "busy"


def test_a_prompt_before_the_follow_ups_hook_sends_the_wake_back_and_the_model_call_gets_it(
    joined: Any,
) -> None:
    """A Stop hook's continue keeps counting ``invocationNum``, so a turn that starts at 0 while a follow-up
    is out is its person's own prompt: the follow-up did not run. Its batch expires (``human_prompt``) and the
    same message reaches the new turn's first model call as ``injectSteps``. Fails if the message is marked
    delivered, or lost."""
    b, _g, home = joined
    home.run(home.payload("PreInvocation_prompt.json"))
    stop = Held(home, home.payload("Stop.json"))
    wait_for(lambda: parked(b), 10, what="the held Stop")
    b.call("human.say", {"room": "#build", "text": "@antigravity-1 did you see this"})
    printed = json.loads(stop.result())
    bid = int(TOKEN.search(printed["reason"]).group(1))
    out = json.loads(home.run(home.payload("PreInvocation_prompt.json")))  # the person's own prompt
    assert "did you see this" in out["injectSteps"][0]["systemMessage"]["systemMessage"]
    old = b.on_loop(b.state.store.get_batch, bid)
    assert (old.state, old.expire_reason) == ("expired", "human_prompt")


def test_a_wake_whose_answer_was_lost_is_given_to_the_same_stop_again(joined: Any) -> None:
    """The broker answers the held Stop, but a proxy loses the answer: agy makes no model call, and the script
    asks again with the same Stop. The message, one to nobody in particular, comes back. Fails if the second
    ask confirms the first answer, and nobody ever reads it."""
    b, _g, home = joined
    home.run(home.payload("PreInvocation_prompt.json"))
    lost = Held(home, home.payload("Stop.json"))
    wait_for(lambda: parked(b), 10, what="the held Stop")
    b.call("human.say", {"room": "#build", "text": "the build is red"})
    first = json.loads(lost.result())["reason"]  # agy never gets it
    again = Held(home, home.payload("Stop.json"))
    second = json.loads(again.result())["reason"]
    assert "the build is red" in first and "the build is red" in second
    home.run(home.payload("PreInvocation_continuation.json"))
    states = [
        b.on_loop(b.state.store.get_batch, int(TOKEN.search(t).group(1))).state for t in (first, second)
    ]
    assert states == ["expired", "confirmed"]


def test_a_session_in_no_room_is_answered_at_once_and_a_subagents_hooks_are_not_its_own(
    broker: InProcBroker, tmp_path: Path
) -> None:
    """A hook of a conversation that is in no room is answered with nothing at once (a Stop is not held for an
    hour for no one), and a subagent's hooks, run under the parent's root, report nothing. Fails if a Stop is
    held for a session nobody can wake."""
    broker.call("room.create", {"name": "#build"})
    home = AgyHome(tmp_path / "agy", broker.base, make_token(broker))
    assert home.run(home.payload("SessionStart.json")) == ""
    assert home.run(home.payload("PreInvocation_prompt.json")) == ""
    assert home.run(home.payload("Stop.json")) == ""
    assert not parked(broker)  # the run's own timeout (30 s) is the bound: a held Stop would not return
    assert home.run(home.payload("Stop_subagent.json")) == ""
    assert not parked(broker)


def test_a_stop_past_ten_wakes_is_idle_and_says_so(joined: Any) -> None:
    """agy takes 10 continues in a row: 10 Stops are held and woken, and the next one (executionNum 10) is
    reported plain, not held, so the session is idle and not listening, which Members says in words naming the
    limit and what to do. A new turn listens again. Fails if the script holds a Stop whose continue agy would
    ignore, or the broker says nothing about it."""
    b, g, home = joined
    home.run(home.payload("PreInvocation_prompt.json"))
    for n in range(10):
        name = "Stop.json" if n == 0 else "Stop_continuation.json"
        stop = Held(home, home.payload(name, executionNum=n))
        wait_for(lambda: parked(b), 10, what=f"Stop {n + 1} to be held")
        b.call("human.say", {"room": "#build", "text": f"@antigravity-1 wake {n + 1}"})
        assert f"wake {n + 1}" in json.loads(stop.result())["reason"]
        home.run(home.payload("PreInvocation_continuation.json"))
        assert g.call("say", room="#build", text=f"woke {n + 1}")["ok"]
    b.call("human.say", {"room": "#build", "text": "@antigravity-1 wake 11"})
    assert home.run(home.payload("Stop_continuation.json", executionNum=10)) == ""
    assert not parked(b)
    m = row(b, "antigravity-1")
    assert m["status"] == "idle" and m["queued"] == 1, m
    assert "10 wakes" in (m["parked_reason"] or "") and "type in Antigravity" in (m["parked_reason"] or ""), m
    home.run(home.payload("PreInvocation_prompt.json"))
    nxt = Held(home, home.payload("Stop.json"))
    assert "wake 11" in json.loads(nxt.result())["reason"]


def test_a_typed_prompt_ends_the_held_stop_and_the_broker_stops_waiting_on_it(joined: Any) -> None:
    """While the Stop hook is held, its person types: agy writes the prompt to history.jsonl and queues it
    behind the hook, which steps aside within a look, printing nothing. The broker sees the request close and
    ends the park, so a mention that arrives next is not handed to a hook nobody reads: it waits (the session
    is not listening). Fails if the park outlives the hook or the message is given to it."""
    b, _g, home = joined
    home.run(home.payload("PreInvocation_prompt.json"))
    proc = home.popen(home.payload("Stop.json"), **FAST)
    wait_for(lambda: parked(b), 10, what="the held Stop")
    home.type_prompt("hold on, do this instead")
    out, err = proc.communicate(timeout=20)
    assert (proc.returncode, out) == (0, ""), err
    wait_for(lambda: not parked(b), 10, what="the broker to end the park")
    msg = b.call("human.say", {"room": "#build", "text": "@antigravity-1 are you there"})
    assert msg["id"] and row(b, "antigravity-1")["queued"] == 1


def test_a_held_stop_is_ended_by_a_message_left_in_undelivered(joined: Any) -> None:
    """A message left for the conversation (Alt+M, a subagent's report) ends the hook, so agy sends it as the
    hook ends. Fails if the hook keeps the turn held with a message waiting."""
    b, _g, home = joined
    home.run(home.payload("PreInvocation_prompt.json"))
    proc = home.popen(home.payload("Stop.json"), **FAST)
    wait_for(lambda: parked(b), 10, what="the held Stop")
    home.leave_message()
    out, err = proc.communicate(timeout=20)
    assert (proc.returncode, out) == (0, ""), err
    wait_for(lambda: not parked(b), 10, what="the broker to end the park")


def test_the_hook_tool_the_model_could_call_does_nothing_for_antigravity(joined: Any) -> None:
    """agy's hooks are commands at /mcp/event: the hidden ``hook`` tool, called over its MCP connection (by
    the model, say), does nothing, not even a held Stop. Fails if a tool call can make or hold a hook
    report."""
    b, g, _home = joined
    assert g.call("hook", event="Stop", session_id=SID, wait_s="600") == {}
    assert not parked(b)


def test_the_event_route_takes_only_what_the_script_reports(joined: Any) -> None:
    """The route refuses anything the plugin never sends: another event name, a model call with no usable
    counter, the route the model's tools use, and another harness's name. Fails if a malformed report is
    taken."""
    b, g, home = joined
    c = httpx.Client(base_url=b.base, timeout=30.0)
    headers = {"authorization": f"Bearer {g.token}", "content-type": "application/json"}
    base = {"harness": "antigravity", "event": "Stop", "session_id": SID}

    def post(path: str, **changes: Any) -> int:
        return c.post(path, json={**base, **changes}, headers=headers).status_code

    assert post("/mcp/event", event="SessionStart") == 200
    for bad in (
        {"event": "PostInvocation"},
        {"event": "PreToolUse"},
        {"event": "PermissionRequest"},
        {"event": "SessionEnd"},
        {"event": "UserPromptSubmit"},
        {"event": "PreInvocation"},
        {"event": "PreInvocation", "invocation_num": -1},
        {"event": "PreInvocation", "invocation_num": True},
        {"event": "PreInvocation", "invocation_num": "0"},
        {"session_id": ""},
        {"harness": "agy"},
    ):
        assert post("/mcp/event", **bad) == 400, bad
    assert post("/mcp/event", event="PreInvocation", invocation_num=3) == 200
    assert post("/mcp/status", event="Stop") != 200  # not OpenCode's route
    assert post("/mcp/pretool", event="PreToolUse", tool_use_id="u", tool_name="say") == 400
    assert post("/mcp/listen") != 200
    assert row(b, "antigravity-1")["harness"] == "antigravity"


def test_the_plugin_version_the_script_sends_is_shown(joined: Any) -> None:
    """The script sends its manifest's version on every report, since agy's MCP entry is a static file with no
    version in it (§49.13). Fails if the member would carry no plugin version."""
    from test_plugin_version_harnesses import NOW, inspector

    b, _g, home = joined
    home.run(home.payload("SessionStart.json"))
    member = inspector(b, "antigravity-1")
    assert (member["plugin_state"], member["plugin_version"]) == ("current", NOW)
    assert json.loads((PLUGIN / "plugin.json").read_text())["version"] == NOW
