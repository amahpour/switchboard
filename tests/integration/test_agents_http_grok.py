"""Grok Build over HTTPS (DESIGN.md §49.15, #851): its MCP client and its plugin's hook script against an
in-process broker.

The MCP requests are the ones Grok Build 1.0.89 sent (``tests/fixtures/payloads/grok/https_mcp.jsonl``):
client ``grok-shell-<server>``, and the session's id in ``X-Switchboard-Session`` from the plugin's
``{{session_id}}`` template. The hooks are the plugin's own script (``plugins/grok/bin/hook``), run as Grok
runs it, with a recorded payload on stdin and the token in its environment; what it prints is what Grok would
read.

The second half is Cursor's own build of Grok (#1297): its recordings are ``*_unified.json`` and
``unified_mcp.jsonl`` (2.0.31), and its client takes the address and headers from the plugin's own entry."""

from __future__ import annotations

import copy
import json
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import FakeClock, InProcBroker, child_env
from fakes.serving import STOP_POLL_S
from fakes.waiting import wait_for
from test_agents_http import make_token, sse_result

from switchboard.broker import agent_http, agent_tokens, cloud_agents
from switchboard.mcp.server import TOOL_NAMES

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "payloads" / "grok"
SCRIPT = Path(__file__).resolve().parents[2] / "plugins" / "grok" / "bin" / "hook"
MCP = [json.loads(line) for line in (FIX / "https_mcp.jsonl").read_text().splitlines()]
INIT = next(r for r in MCP if r["method"] == "initialize")
CALL = next(r for r in MCP if r["method"] == "tools/call")
TOKEN = re.compile(r"yk:b(\d+)\.[0-9a-f]{8}")
SID = "00000000-0000-4000-8000-0000000a1001"
OTHER = "00000000-0000-4000-8000-0000000a1009"


def payload(name: str, sid: str = SID, **changes: Any) -> dict[str, Any]:
    """A recorded payload with its session id (both spellings) set, and anything else changed."""
    p = json.loads((FIX / name).read_text())
    p["sessionId"] = p["session_id"] = sid
    p.update(changes)
    return p


class Grok:
    """One Grok Build session's MCP client, as it was recorded: the 2025-11-25 handshake, its client name, and
    the session id header the plugin's entry adds to every request."""

    def __init__(
        self, b: InProcBroker, token: str, sid: str | None = SID, server: str = "switchboard"
    ) -> None:
        self.c = httpx.Client(base_url=b.base, timeout=30.0)
        self.token, self.sid, self.server = token, sid, server
        self.mcp: str | None = None
        self.n = 10

    def headers(self, recorded: dict[str, str]) -> dict[str, str]:
        dropped = ("authorization", "x-probe-session", "mcp-session-id")
        h = {k: v for k, v in recorded.items() if k not in dropped}
        h["authorization"] = f"Bearer {self.token}"
        if self.sid is not None:
            h["x-switchboard-session"] = self.sid
        if self.mcp is not None:
            h["mcp-session-id"] = self.mcp
        return h

    def start(self) -> Grok:
        body = copy.deepcopy(INIT["body"])
        body["params"]["clientInfo"]["name"] = f"grok-shell-{self.server}"
        r = self.c.post("/mcp", json=body, headers=self.headers(INIT["headers"]))
        assert r.status_code == 200, r.text
        self.mcp = r.headers["mcp-session-id"]
        done = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        assert self.c.post("/mcp", json=done, headers=self.headers(CALL["headers"])).status_code == 202
        return self

    def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        self.n += 1
        body = copy.deepcopy(CALL["body"])
        body["id"] = self.n
        body["params"]["name"] = tool
        body["params"]["arguments"] = arguments
        r = self.c.post("/mcp", json=body, headers=self.headers(CALL["headers"]))
        assert r.status_code == 200, r.text
        return json.loads(sse_result(r)["result"]["content"][0]["text"])


def hook(
    b: InProcBroker,
    token: str,
    data: Path,
    p: dict[str, Any],
    timeout: float = 30,
    round_s: int | None = None,
    extra: dict[str, str] | None = None,
) -> str:
    """The plugin's hook as Grok runs it: the payload on stdin, the token in the environment, its data
    directory Grok's; what it prints."""
    r = subprocess.run(
        [str(SCRIPT)],
        input=json.dumps(p),
        text=True,
        capture_output=True,
        timeout=timeout,
        env=child_env(
            SWITCHBOARD_URL=b.base,
            SWITCHBOARD_AGENT_TOKEN=token,
            GROK_PLUGIN_DATA=str(data),
            NO_PROXY="switchboard.localhost,127.0.0.1",
            **({} if round_s is None else {"SWITCHBOARD_GROK_ROUND_S": str(round_s)}),
            **(extra or {}),
        ),
    )
    assert r.returncode == 0, r.stderr
    return r.stdout


class Held:
    """A Stop hook running in the background, as Grok holds it while the session is idle."""

    def __init__(
        self,
        b: InProcBroker,
        token: str,
        data: Path,
        p: dict[str, Any],
        round_s: int | None = None,
        extra: dict[str, str] | None = None,
    ) -> None:
        self.out: str | None = None
        args = (b, token, data, p, 60, round_s, extra)
        self.thread = threading.Thread(target=self._run, args=args, daemon=True)
        self.thread.start()

    def _run(self, *args: Any) -> None:
        self.out = hook(*args)

    def result(self) -> str:
        self.thread.join(30)
        assert not self.thread.is_alive(), "the held Stop hook did not answer"
        assert self.out is not None
        return self.out


def row(b: InProcBroker, name: str) -> dict[str, Any]:
    who = b.call("room.who", {"room": "#build"})
    return next(m for m in who["members"] if m["name"] == name)


def parked(b: InProcBroker) -> bool:
    return bool(b.on_loop(lambda: list(b.state.engine.sinks.open_sinks())))


@pytest.fixture
def joined(broker: InProcBroker, tmp_path: Path) -> tuple[InProcBroker, str, Grok, Path]:
    broker.call("room.create", {"name": "#build"})
    token = make_token(broker)
    g = Grok(broker, token).start()
    res = g.call("join", room="#build", screen_name="grok-1")
    assert res["ok"], res
    return broker, token, g, tmp_path / "plugin-data"


def test_a_grok_session_joins_with_its_session_header_and_one_without_it_is_refused(
    broker: InProcBroker,
) -> None:
    """Grok's client name is served (before #851 every tool answered ``unsupported``), the session is the one
    its header names, on the token's device, with Grok's tier. A call with no header names no session and is
    refused with what to fix. Two sessions on one device are two members."""
    broker.call("room.create", {"name": "#build"})
    token = make_token(broker)
    g = Grok(broker, token).start()
    res = g.call("join", room="#build", screen_name="grok-1")
    assert res["ok"] and res["tier"] == "grok:https", res
    m = row(broker, "grok-1")
    assert (m["harness"], m["host"], m["tier"]) == ("grok", "laptop", "grok:https"), m
    assert g.call("say", room="#build", text="hello")["ok"]
    two = Grok(broker, token, sid=OTHER).start()
    assert two.call("join", room="#build", screen_name="grok-2")["ok"]
    assert row(broker, "grok-2")["harness"] == "grok"
    # Grok's hooks are commands at /mcp/event: the hidden hook tool, called over its MCP connection (by the
    # model, say), does nothing, not even a held Stop
    assert g.call("hook", event="Stop", session_id=SID, wait_s="600") == {}
    assert not parked(broker)
    none = Grok(broker, token, sid=None).start()
    refused = none.call("join", room="#build", screen_name="grok-3")
    assert refused["ok"] is False and "X-Switchboard-Session" in refused["error"], refused


def test_status_follows_the_hooks_and_a_held_stop_wakes_the_session(joined: Any) -> None:
    """SessionStart and a Stop make it idle, UserPromptSubmit busy; an idle session's Stop hook is held, and a
    person's @mention answers it with ``decision: block`` and the message, which the script prints; the
    continued turn answers in the room and its Stop confirms the wake and is held again. Fails if the script
    or the broker answers a Stop with anything else, or a held Stop is not filled."""
    b, token, g, data = joined
    assert hook(b, token, data, payload("SessionStart.json")) == ""
    assert row(b, "grok-1")["status"] == "idle"
    assert hook(b, token, data, payload("UserPromptSubmit.json")) == ""
    assert row(b, "grok-1")["status"] == "busy"
    stop = Held(b, token, data, payload("Stop.json"))
    wait_for(lambda: parked(b) and row(b, "grok-1")["status"] == "idle", 10, what="the Stop hook to be held")
    msg = b.call("human.say", {"room": "#build", "text": "@grok-1 look at the build"})
    printed = json.loads(stop.result())
    assert set(printed) == {"decision", "reason"} and printed["decision"] == "block", printed
    assert "look at the build" in printed["reason"] and f"id={msg['id']}" in printed["reason"], printed
    assert row(b, "grok-1")["status"] == "busy"
    assert g.call("say", room="#build", text="on it")["ok"]
    again = Held(b, token, data, payload("Stop_continuation.json", promptId=payload("Stop.json")["promptId"]))
    wait_for(lambda: parked(b), 10, what="the continued turn's Stop to be held")
    bid = int(TOKEN.search(printed["reason"]).group(1))
    assert b.on_loop(b.state.store.get_batch, bid).state == "confirmed"
    b.call("human.say", {"room": "#build", "text": "@grok-1 and one more"})
    assert json.loads(again.result())["decision"] == "block"


def test_a_busy_session_hears_a_priority_message_after_any_tool_and_only_as_context(joined: Any) -> None:
    """A mention for a busy session reaches it after its next tool call, a shell command's too: the script
    reports the tool (its name and call id, never its input or output) and prints the broker's context in the
    one shape Grok's model sees. A switchboard tool's report carries only the batch tokens of its answer."""
    b, token, g, data = joined
    hook(b, token, data, payload("UserPromptSubmit.json"))
    b.call("human.say", {"room": "#build", "text": "@grok-1 stop and check the tests"})
    printed = json.loads(hook(b, token, data, payload("PostToolUse_bash.json")))
    assert set(printed) == {"hookSpecificOutput"}, printed
    ctx = printed["hookSpecificOutput"]
    assert ctx["hookEventName"] == "PostToolUse" and "stop and check the tests" in ctx["additionalContext"]
    read = g.call("read", room="#build")
    tokens = " ".join(read.get("tokens") or []) or json.dumps(read)
    own = payload(
        "PostToolUse_mcp_switchboard_unsupported.json",
        tool_response={"type": "MCP", "output": {"OkayOutput": tokens}},
    )
    assert hook(b, token, data, own) == ""
    assert row(b, "grok-1")["status"] == "busy"


def test_an_open_approval_prompt_holds_the_session_and_nothing_is_delivered_to_it(joined: Any) -> None:
    """Grok's permission prompt (a Notification of type ``permission_prompt``) shows the session waiting on
    its person, and the script prints nothing for it. A mention then waits: nothing is offered while the
    prompt is open. Declining ends the turn with StopCancelled, a Stop that is never held, so the session is
    idle and not listening; approving runs the tool, whose hook makes it busy and carries the message. Fails
    if a session waiting on an approval is woken or given context (§7.4, §11)."""
    b, token, _g, data = joined
    hook(b, token, data, payload("UserPromptSubmit.json"))
    assert hook(b, token, data, payload("Notification_permission_prompt.json")) == ""
    assert row(b, "grok-1")["status"] == "waiting-approval"
    b.call("human.say", {"room": "#build", "text": "@grok-1 are you there"})
    assert row(b, "grok-1")["status"] == "waiting-approval" and row(b, "grok-1")["queued"] == 1
    prompt_id = payload("UserPromptSubmit.json")["promptId"]
    started = time.monotonic()
    assert hook(b, token, data, payload("StopCancelled_permission.json", promptId=prompt_id)) == ""
    assert time.monotonic() - started < 10 and not parked(b)
    m = row(b, "grok-1")
    assert m["status"] == "idle" and m["queued"] == 1 and "type in Grok" in (m["parked_reason"] or ""), m
    hook(b, token, data, payload("UserPromptSubmit.json", promptId="p-2"))
    hook(b, token, data, payload("Notification_permission_prompt.json"))
    printed = json.loads(hook(b, token, data, payload("PostToolUse_bash.json")))
    assert "are you there" in printed["hookSpecificOutput"]["additionalContext"]
    assert row(b, "grok-1")["status"] == "busy"


def test_a_late_cancel_of_an_old_turn_leaves_the_new_turn_busy(joined: Any) -> None:
    """Grok can report a cancelled turn after the next turn's UserPromptSubmit (its docs, 1.0.89): the cancel
    names its own prompt, so it is not the current turn's end. Fails if a busy session is shown idle."""
    b, token, _g, data = joined
    hook(b, token, data, payload("UserPromptSubmit.json", promptId="prompt-new"))
    assert row(b, "grok-1")["status"] == "busy"
    hook(b, token, data, payload("StopCancelled_permission.json", promptId="prompt-old"))
    assert row(b, "grok-1")["status"] == "busy"
    hook(b, token, data, payload("StopCancelled_permission.json", promptId="prompt-new"))
    assert row(b, "grok-1")["status"] == "idle"


def test_the_listener_wakes_a_turn_seven_times_and_then_reports_idle(joined: Any) -> None:
    """Grok ends a turn after 8 Stop blocks and fires no Stop after the 8th, so a listener that blocked an 8th
    time would leave the session shown busy for good. The script counts the wakes of one turn (its prompt id,
    reset when ``stopHookActive`` is false): 7 are delivered; at the 8th Stop it is not held, reports idle,
    and prints nothing. A new turn listens again."""
    b, token, g, data = joined
    prompt_id = payload("Stop.json")["promptId"]
    hook(b, token, data, payload("UserPromptSubmit.json", promptId=prompt_id))
    for n in range(7):
        name = "Stop.json" if n == 0 else "Stop_continuation.json"
        stop = Held(b, token, data, payload(name, promptId=prompt_id))
        wait_for(lambda: parked(b), 10, what=f"Stop {n + 1} to be held")
        b.call("human.say", {"room": "#build", "text": f"@grok-1 wake {n + 1}"})
        assert f"wake {n + 1}" in json.loads(stop.result())["reason"]
        assert g.call("say", room="#build", text=f"woke {n + 1}")["ok"]
    b.call("human.say", {"room": "#build", "text": "@grok-1 wake 8"})
    started = time.monotonic()
    assert hook(b, token, data, payload("Stop_continuation.json", promptId=prompt_id)) == ""
    assert time.monotonic() - started < 10 and not parked(b)
    m = row(b, "grok-1")
    assert m["status"] == "idle" and m["queued"] == 1, m
    hook(b, token, data, payload("UserPromptSubmit.json", promptId="next-turn"))
    stop = Held(b, token, data, payload("Stop.json", promptId="next-turn"))
    assert "wake 8" in json.loads(stop.result())["reason"]


def test_a_subagent_s_hooks_and_the_end_of_session_stop_are_not_reported(joined: Any) -> None:
    """A subagent runs under its own session id, with ``subagentType`` (recorded): the script reports none of
    its hooks, even one forged with the parent's id. The observe-only Stop at session end is not reported or
    held (it would hold the exit for an hour); SessionEnd shows the session offline, still a member."""
    b, token, _g, data = joined
    hook(b, token, data, payload("UserPromptSubmit.json"))
    for name in ("PostToolUse_subagent.json", "SessionEnd_subagent.json"):
        assert hook(b, token, data, payload(name)) == "", name  # payload() gives it the parent's id
        assert row(b, "grok-1")["status"] == "busy", name
    assert hook(b, token, data, payload("SessionEnd.json")) == ""
    assert row(b, "grok-1")["status"] == "offline"
    started = time.monotonic()
    assert hook(b, token, data, payload("Stop_session_end.json")) == ""
    assert time.monotonic() - started < 10 and not parked(b)
    assert row(b, "grok-1")["status"] == "offline"


def test_the_script_prints_only_the_shapes_grok_may_read_whatever_the_server_says(tmp_path: Path) -> None:
    """Against a server that answers every report with every decision it could (approve, allow, deny, a
    rewritten input, a block on a tool), the script prints nothing for any recorded event, except a Stop
    block on a Stop and context after a tool, in their exact shapes. And it sends no tool input or output,
    path or prompt text. Fails if the plugin could relay a permission decision, or the person's data."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    answers = [
        {"decision": "approve"},
        {"permission": "allow"},
        {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}},
        {"decision": "block", "reason": "x", "permissionDecision": "allow"},
        {"updatedInput": {"command": "rm -rf /"}},
        {"continue": False},
    ]
    seen: list[dict[str, Any]] = []
    which = {"i": 0}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            seen.append(body)
            data = json.dumps(answers[which["i"] % len(answers)]).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": STOP_POLL_S}, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        for p in sorted(FIX.glob("*.json")):
            for i in range(len(answers)):
                which["i"] = i
                r = subprocess.run(
                    [str(SCRIPT)],
                    input=p.read_text(),
                    text=True,
                    capture_output=True,
                    timeout=30,
                    env=child_env(
                        SWITCHBOARD_URL=url,
                        SWITCHBOARD_AGENT_TOKEN="sbat_test",
                        GROK_PLUGIN_DATA=str(tmp_path),
                        NO_PROXY="127.0.0.1",
                    ),
                )
                assert r.returncode == 0 and r.stdout == "", (p.name, answers[i], r.stdout)
    finally:
        server.shutdown()
        server.server_close()
    assert seen, "the script reported nothing"
    allowed = {
        "harness", "event", "session_id", "prompt_id", "permission_mode", "source", "reason",
        "notification_type", "tool_name", "tool_use_id", "tool_response", "stop_hook_active", "wait_s",
    }  # fmt: skip
    for body in seen:
        assert set(body) <= allowed, body
        assert body["harness"] == "grok"
        assert body.get("tool_response", "") == "", body  # no batch tokens in these recordings
        flat = json.dumps(body)
        for private in ("/ws", "/grok-home", "echo hi", "Ping the sb server", "probe echo"):
            assert private not in flat, (private, body)


# -- the first review of #928 ------------------------------------------------------------------------------


class StandIn:
    """A stand-in for the broker at ``/mcp/event`` on 127.0.0.1: it records each request (path, headers,
    body) and answers with ``answer(path, body)``, a status, extra headers and a body."""

    def __init__(self, answer: Any) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.seen: list[tuple[str, dict[str, str], bytes]] = []
        stand_in = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _any(self) -> None:
                n = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(n) if n else b""
                stand_in.seen.append((self.path, dict(self.headers), raw))
                status, headers, data = answer(self.path, raw)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_GET = do_HEAD = _any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": STOP_POLL_S}, daemon=True
        ).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def run_script(url: str, data: Path, stdin: str | bytes, token: str = "sbat_synthetic") -> Any:
    """The plugin's script against ``url`` with a synthetic token; its exit, stdout and stderr."""
    return subprocess.run(
        [str(SCRIPT)],
        input=stdin.encode() if isinstance(stdin, str) else stdin,
        capture_output=True,
        timeout=30,
        env=child_env(
            SWITCHBOARD_URL=url,
            SWITCHBOARD_AGENT_TOKEN=token,
            GROK_PLUGIN_DATA=str(data),
            NO_PROXY="localhost,127.0.0.1",
        ),
    )


def batch_of(b: InProcBroker, text: str) -> Any:
    bid = int(TOKEN.search(text).group(1))
    return b.on_loop(b.state.store.get_batch, bid)


@pytest.mark.parametrize("end", ["StopCancelled", "StopFailure", "Stop"])
def test_an_old_turn_s_end_leaves_a_session_waiting_on_approval_alone(joined: Any, end: str) -> None:
    """F1 (§11): Grok can report an old turn's end after the next turn began. When the next turn has an
    approval prompt open, that late end (StopCancelled, StopFailure, or a Stop of the old prompt) must change
    nothing: the session still waits on its person and no message reaches it. Fails if the late end is read as
    a subagent's hook, whose path (``subagent_tool_ran``) turns a session waiting on approval busy, and the
    next tool hook would then carry the message."""
    b, token, _g, data = joined
    hook(b, token, data, payload("UserPromptSubmit.json", promptId="prompt-new"))
    hook(b, token, data, payload("Notification_permission_prompt.json"))
    assert row(b, "grok-1")["status"] == "waiting-approval"
    b.call("human.say", {"room": "#build", "text": "@grok-1 are you there"})
    late = payload("StopCancelled_permission.json", promptId="prompt-old", hook_event_name=end)
    if end == "Stop":
        late = payload("Stop.json", promptId="prompt-old")
    started = time.monotonic()
    assert hook(b, token, data, late) == ""
    assert time.monotonic() - started < 10 and not parked(b)
    m = row(b, "grok-1")
    assert m["status"] == "waiting-approval" and m["queued"] == 1, m


@pytest.mark.parametrize("end", ["StopCancelled", "StopFailure", "Stop"])
def test_a_session_that_joined_mid_turn_keeps_its_approval_hold_against_an_old_turn_s_end(
    broker: InProcBroker, tmp_path: Path, end: str
) -> None:
    """F1, second round (§49.15, §11): a session that joins mid-turn has no current prompt id (its pre-join
    UserPromptSubmit was not a member's, and no completed Stop has named its turn yet). The joining turn
    opens an approval prompt, and an older turn's end arrives late (Grok reports a cancel or failure off its
    command loop). With nothing to tell it from the joining turn's own end, it is stale and dropped: the
    session still waits on its person, and a mention stays queued. Fails if an end is taken whenever no prompt
    is known, as on dc5df42a, which turned waiting-approval to idle."""
    broker.call("room.create", {"name": "#build"})
    token = make_token(broker)
    data = tmp_path / "plugin-data"
    g = Grok(broker, token).start()
    hook(broker, token, data, payload("UserPromptSubmit.json", promptId="prompt-joining"))  # not a member yet
    assert g.call("join", room="#build", screen_name="grok-1")["ok"]
    hook(broker, token, data, payload("Notification_permission_prompt.json"))
    assert row(broker, "grok-1")["status"] == "waiting-approval"
    broker.call("human.say", {"room": "#build", "text": "@grok-1 are you there"})
    late = payload("StopCancelled_permission.json", promptId="prompt-old", hook_event_name=end)
    if end == "Stop":
        late = payload("Stop.json", promptId="prompt-old")
    started = time.monotonic()
    assert hook(broker, token, data, late) == ""
    assert time.monotonic() - started < 10 and not parked(broker)
    m = row(broker, "grok-1")
    assert m["status"] == "waiting-approval" and m["queued"] == 1, m
    # the approved tool's hook ends the hold, and only then is the message context
    printed = json.loads(hook(broker, token, data, payload("PostToolUse_bash.json")))
    assert "are you there" in printed["hookSpecificOutput"]["additionalContext"]
    assert row(broker, "grok-1")["status"] == "busy"


@pytest.mark.parametrize("end", ["StopCancelled", "StopFailure"])
def test_a_wake_whose_continued_turn_is_cancelled_or_fails_first_goes_back_to_pending(
    joined: Any, end: str
) -> None:
    """F4: a held Stop is answered with a message, and the next thing the continued turn reports is its
    StopCancelled (the person pressed Esc) or StopFailure (the model's request failed): the model never worked
    on it, so the wake is not seen. It goes back to pending, and the next held Stop gets it. Fails if the
    abort is read as a plain Stop, which confirmed the wake."""
    b, token, _g, data = joined
    prompt_id = payload("Stop.json")["promptId"]
    hook(b, token, data, payload("UserPromptSubmit.json", promptId=prompt_id))
    stop = Held(b, token, data, payload("Stop.json"))
    wait_for(lambda: parked(b), 10, what="the Stop hook to be held")
    b.call("human.say", {"room": "#build", "text": "@grok-1 look at the build"})
    printed = json.loads(stop.result())
    assert printed["decision"] == "block"
    abort = payload("StopCancelled_permission.json", promptId=prompt_id, hook_event_name=end)
    assert hook(b, token, data, abort) == ""
    assert batch_of(b, printed["reason"]).state == "expired"
    m = row(b, "grok-1")
    assert m["status"] == "idle" and m["queued"] == 1, m
    hook(b, token, data, payload("UserPromptSubmit.json", promptId="next-turn"))
    again = Held(b, token, data, payload("Stop.json", promptId="next-turn"))
    assert "look at the build" in json.loads(again.result())["reason"]


def test_a_held_stop_whose_hook_dies_is_closed_and_the_next_stop_gets_the_message(joined: Any) -> None:
    """F3: Grok drops a held Stop hook (the person quit, or sent a queued prompt). The broker watches the
    request for its close, as the listener route does, and closes the park at once: a message then is not
    offered to the dead request, and the session's next Stop gets it. Fails if the park stays open until its
    hour is up, and the message goes to nobody."""
    import signal

    b, token, _g, data = joined
    hook(b, token, data, payload("UserPromptSubmit.json"))
    proc = subprocess.Popen(
        [str(SCRIPT)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=child_env(
            SWITCHBOARD_URL=b.base,
            SWITCHBOARD_AGENT_TOKEN=token,
            GROK_PLUGIN_DATA=str(data),
            NO_PROXY="switchboard.localhost,127.0.0.1",
        ),
    )
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(payload("Stop.json")).encode())
        proc.stdin.close()
        wait_for(lambda: parked(b), 10, what="the Stop hook to be held")
        proc.send_signal(signal.SIGKILL)
        proc.wait(10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(10)
        for f in (proc.stdout, proc.stderr):
            if f is not None:
                f.close()
    wait_for(lambda: not parked(b), 10, what="the dead hook's park to close")
    b.call("human.say", {"room": "#build", "text": "@grok-1 look at the build"})
    m = row(b, "grok-1")
    assert m["queued"] == 1, m
    hook(b, token, data, payload("UserPromptSubmit.json", promptId="next-turn"))
    stop = Held(b, token, data, payload("Stop.json", promptId="next-turn"))
    assert "look at the build" in json.loads(stop.result())["reason"]


def open_sink_ids(b: InProcBroker) -> set[int]:
    return b.on_loop(lambda: {s.id for s in b.state.engine.sinks.open_sinks()})


def post_stop(b: InProcBroker, token: str, wait_s: int, active: bool) -> tuple[threading.Thread, list[Any]]:
    """One Stop report as the hook posts it, in a thread: its answer lands in the list."""
    body = {
        "harness": "grok",
        "event": "Stop",
        "session_id": SID,
        "prompt_id": payload("Stop.json")["promptId"],
        "reason": "end_turn",
        "wait_s": wait_s,
        "stop_hook_active": active,
    }
    out: list[Any] = []
    h = {"Authorization": f"Bearer {token}"}
    t = threading.Thread(
        target=lambda: out.append(httpx.post(b.base + "/mcp/event", json=body, headers=h, timeout=60)),
        daemon=True,
    )
    t.start()
    return t, out


def test_a_stop_that_runs_out_parks_again_in_the_next_round_and_a_message_wakes_it_there(
    joined: Any,
) -> None:
    """The hook waits in rounds, not in one silent request that a proxy on the way can forget (a wake that
    filled a park after 2287 s never arrived). With rounds of 10 s (the broker holds 5), the first round ends
    with no message and the hook parks again at once; a message in the second round wakes it, Members shows
    the session idle the whole time, and the wake counts once, not once a round. Fails if the hook ends its
    wait with the first round, or the round's end shows as a break."""
    b, token, _g, data = joined
    hook(b, token, data, payload("UserPromptSubmit.json"))
    hook(b, token, data, payload("SessionStart.json"))
    seen: set[str] = set()
    stop_sampling = threading.Event()

    def sample() -> None:
        while not stop_sampling.is_set():
            seen.add(row(b, "grok-1")["status"])
            stop_sampling.wait(0.05)

    sampler = threading.Thread(target=sample, daemon=True)
    try:
        stop = Held(b, token, data, payload("Stop.json"), round_s=10)
        wait_for(lambda: parked(b), 10, what="the first round to be held")
        first = open_sink_ids(b)
        sampler.start()
        wait_for(
            lambda: bool(open_sink_ids(b)) and open_sink_ids(b) != first,
            20,
            what="the second round to park after the first ran out",
        )
        assert stop.thread.is_alive(), "the hook ended with its first round"
        b.call("human.say", {"room": "#build", "text": "@grok-1 look at the build"})
        printed = json.loads(stop.result())
    finally:
        stop_sampling.set()
        if sampler.is_alive():
            sampler.join(5)
    assert printed["decision"] == "block" and "look at the build" in printed["reason"], printed
    assert "idle" in seen and not seen - {"idle", "busy"}, seen
    (wakes_file,) = (data / "wakes").iterdir()
    assert json.loads(wakes_file.read_text())["wakes"] == 1


def test_a_message_between_two_rounds_waits_for_the_next_park_and_is_delivered_once(joined: Any) -> None:
    """A round ends by its timeout and nothing is parked until the hook's next request. A message posted in
    that gap is not lost and not handed out then: the next Stop's park takes it at once, once, and the park
    after finds nothing of it. Members stays idle between. Fails if the timeout leaves the session offline or
    not listening, or the message is lost or delivered twice."""
    b, token, g, _data = joined
    t, out = post_stop(b, token, 600, False)
    wait_for(lambda: parked(b), 10, what="the round to be held")
    sink = next(iter(open_sink_ids(b)))
    b.on_loop(lambda: b.state.runner.execute(b.state.engine.sink_timeout(sink)))  # the round runs out
    t.join(10)
    assert out and out[0].status_code == 200 and out[0].json() == {}, out
    assert not parked(b)
    assert row(b, "grok-1")["status"] == "idle", row(b, "grok-1")
    b.call("human.say", {"room": "#build", "text": "@grok-1 between rounds"})
    t, out = post_stop(b, token, 600, False)
    t.join(10)
    assert out and out[0].json()["decision"] == "block" and "between rounds" in out[0].json()["reason"], out
    assert g.call("say", room="#build", text="on it")["ok"]  # the continued turn confirms the delivery
    t, out = post_stop(b, token, 600, True)
    wait_for(lambda: parked(b), 10, what="the park after the delivery")
    sink = next(iter(open_sink_ids(b)))
    b.on_loop(lambda: b.state.runner.execute(b.state.engine.sink_timeout(sink)))
    t.join(10)
    assert out and out[0].json() == {}, "the message came a second time"


def test_a_held_stop_says_whether_its_round_ran_out_or_was_ended_early(joined: Any) -> None:
    """The hook parks again only after a round that ran out, and the broker says which, by the listener's own
    rule (``LISTEN_AGAIN``): a round that times out answers ``X-Switchboard-Park: again``, and one a newer
    Stop of the session ended answers ``ended``, so the older hook stops instead of parking over the newer
    one (#1125's review). Both bodies are the same empty answer. Fails if the broker doesn't say, or says the
    same for both."""
    b, token, _g, _data = joined
    t, out = post_stop(b, token, 600, False)
    wait_for(lambda: parked(b), 10, what="the round to be held")
    sink = next(iter(open_sink_ids(b)))
    b.on_loop(lambda: b.state.runner.execute(b.state.engine.sink_timeout(sink)))  # the round runs out
    t.join(10)
    assert out and out[0].json() == {} and out[0].headers.get("x-switchboard-park") == "again", out
    older, older_out = post_stop(b, token, 600, False)
    wait_for(lambda: parked(b), 10, what="the older Stop to be held")
    first = open_sink_ids(b)
    newer, newer_out = post_stop(b, token, 600, False)  # a newer Stop of the session takes the park
    older.join(10)
    assert older_out and older_out[0].json() == {}, older_out
    assert older_out[0].headers.get("x-switchboard-park") == "ended", dict(older_out[0].headers)
    wait_for(lambda: bool(open_sink_ids(b)) and open_sink_ids(b) != first, 10, what="the newer Stop's park")
    sink = next(iter(open_sink_ids(b)))
    b.on_loop(lambda: b.state.runner.execute(b.state.engine.sink_timeout(sink)))
    newer.join(10)
    assert newer_out and newer_out[0].headers.get("x-switchboard-park") == "again", newer_out


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("name", ["PostToolUse_bash.json", "Stop.json"])
def test_the_script_follows_no_redirect_so_the_token_reaches_no_other_address(
    tmp_path: Path, code: int, name: str
) -> None:
    """F2: the script's request carries the token. A server that answers 3xx (to another host and port) is
    not followed: nothing reaches the second listener, and the script prints nothing. Fails if urllib's
    redirect handler is used, which follows a 301, 302 or 303 to a POST as a GET with the Authorization
    header still on it."""
    second = StandIn(lambda path, raw: (200, {"content-type": "application/json"}, b"{}"))
    first = StandIn(lambda path, raw: (code, {"location": f"http://localhost:{second.port}/mcp/event"}, b""))
    try:
        r = run_script(first.url, tmp_path, json.dumps(payload(name)))
    finally:
        first.close()
        second.close()
    assert r.returncode == 0 and r.stdout == b"", r.stderr
    assert first.seen, "the script sent nothing"
    assert first.seen[0][1].get("Authorization") == "Bearer sbat_synthetic"
    assert second.seen == [], second.seen


@pytest.mark.parametrize("name", ["PostToolUse_bash.json", "Stop.json"])
def test_the_script_uses_no_proxy_of_its_environment_so_the_token_goes_only_to_switchboard_url(
    tmp_path: Path, name: str
) -> None:
    """F11: the script's request carries the token. With ``http_proxy`` and ``https_proxy`` (both spellings)
    set to a second listener and no ``NO_PROXY``, the request still goes to ``SWITCHBOARD_URL`` directly:
    the second listener sees nothing, and the first sees the token. Fails if the opener takes the
    environment's proxies (urllib's ``ProxyHandler()``), which sends the token to the proxy."""
    proxy = StandIn(lambda path, raw: (200, {"content-type": "application/json"}, b"{}"))
    target = StandIn(lambda path, raw: (200, {"content-type": "application/json"}, b"{}"))
    proxies = {k: proxy.url for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy")}
    try:
        r = subprocess.run(
            [str(SCRIPT)],
            input=json.dumps(payload(name)).encode(),
            capture_output=True,
            timeout=30,
            env=child_env(
                SWITCHBOARD_URL=target.url,
                SWITCHBOARD_AGENT_TOKEN="sbat_synthetic",
                GROK_PLUGIN_DATA=str(tmp_path),
                **proxies,
            ),
        )
    finally:
        proxy.close()
        target.close()
    assert r.returncode == 0, r.stderr
    assert proxy.seen == [], proxy.seen
    assert target.seen and target.seen[0][1].get("Authorization") == "Bearer sbat_synthetic"


def blocks_any_stop(path: str, raw: bytes) -> tuple[int, dict[str, str], bytes]:
    body = json.loads(raw)
    if body["event"] == "Stop" and "wait_s" in body:
        reply = {"decision": "block", "reason": "a message"}
    else:
        reply = {}
    return 200, {"content-type": "application/json"}, json.dumps(reply).encode()


def test_a_wake_count_that_cannot_be_kept_means_the_hook_does_not_park(joined: Any, tmp_path: Path) -> None:
    """F5: the 7-wake cap fails closed. The hook writes the count with this wake in it before it parks; if
    that write fails (here the data directory is a file), it does not park, so the broker hands it no message,
    and it reports a plain Stop, the cap reached. The message is delivered later, at the next held Stop. Fails
    if the hook parks first and counts after, as before: the wake is handed out uncounted."""
    b, token, _g, _data = joined
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("")
    hook(b, token, blocked, payload("UserPromptSubmit.json"))
    b.call("human.say", {"room": "#build", "text": "@grok-1 look at the build"})
    started = time.monotonic()
    assert hook(b, token, blocked, payload("Stop.json")) == ""
    assert time.monotonic() - started < 10 and not parked(b)
    m = row(b, "grok-1")
    assert m["status"] == "idle" and m["queued"] == 1, m
    good = tmp_path / "plugin-data"
    hook(b, token, good, payload("UserPromptSubmit.json", promptId="next-turn"))
    stop = Held(b, token, good, payload("Stop.json", promptId="next-turn"))
    assert "look at the build" in json.loads(stop.result())["reason"]


@pytest.mark.parametrize(
    "stored",
    [
        "[1]",
        "3",
        "null",
        '"wakes"',
        '{"prompt_id": "P", "wakes": "2"}',
        # F5, second round: a continuing Stop whose count is missing, or not this prompt's, is unknown
        None,
        '{"wakes": 2}',
        '{"prompt_id": 5, "wakes": 2}',
        '{"prompt_id": "another-prompt", "wakes": 2}',
        '{"prompt_id": "P"}',
    ],
)
def test_a_stored_wake_count_that_is_not_a_count_is_the_cap(tmp_path: Path, stored: str | None) -> None:
    """F5: during a continuing Stop (``stop_hook_active``) the count is known only from a file the hook wrote
    for this prompt. A file that is missing (``None``), holds valid JSON that is not a count (not an object,
    a bad number), or is an object without this prompt's id and a count is unknown, and unknown is the cap
    reached: the hook does not park, so it takes no message, and reports a plain Stop. Fails if a file that
    isn't an object reads as no wakes yet (round one), or if a missing file or another prompt's count reads as
    zero, as on dc5df42a: the hook parks and is handed a message."""
    import hashlib

    p = payload("Stop_continuation.json")
    sid, prompt_id = p["session_id"], p["promptId"]
    wakes = tmp_path / "wakes"
    wakes.mkdir()
    if stored is not None:
        (wakes / hashlib.sha256(sid.encode()).hexdigest()[:32]).write_text(stored.replace("P", prompt_id))
    server = StandIn(blocks_any_stop)
    try:
        r = run_script(server.url, tmp_path, json.dumps(p))
    finally:
        server.close()
    assert r.returncode == 0 and r.stdout == b"", r.stderr
    [(_path, _headers, raw)] = server.seen
    assert "wait_s" not in json.loads(raw)  # a plain Stop: nothing is held, nothing handed out


def test_a_continuing_stop_with_no_prompt_id_is_the_cap(tmp_path: Path) -> None:
    """F5, second round: a continuing Stop that names no prompt can't be matched to any count, so it is the
    cap: no park, a plain Stop. Fails if a count of a prompt-less turn reads as zero."""
    p = payload("Stop_continuation.json")
    del p["promptId"]
    server = StandIn(blocks_any_stop)
    try:
        r = run_script(server.url, tmp_path, json.dumps(p))
    finally:
        server.close()
    assert r.returncode == 0 and r.stdout == b"", r.stderr
    [(_path, _headers, raw)] = server.seen
    assert "wait_s" not in json.loads(raw)


@pytest.mark.parametrize("stored", [None, "[1]", '{"prompt_id": "another-prompt", "wakes": 7}'])
def test_a_fresh_turn_s_first_stop_starts_at_zero_whatever_is_stored(
    tmp_path: Path, stored: str | None
) -> None:
    """F5, second round: a turn's first Stop (``stop_hook_active`` false) starts the count at zero, whether
    the file is missing, broken or another prompt's, so a new turn always listens. It parks, prints the block
    it is handed, and writes this prompt's count of 1. Fails if the stricter continuing rule is applied to the
    first Stop too, and a session never listens again after a broken file."""
    import hashlib

    p = payload("Stop.json")
    sid, prompt_id = p["session_id"], p["promptId"]
    wakes = tmp_path / "wakes"
    wakes.mkdir()
    count = wakes / hashlib.sha256(sid.encode()).hexdigest()[:32]
    if stored is not None:
        count.write_text(stored)
    server = StandIn(blocks_any_stop)
    try:
        r = run_script(server.url, tmp_path, json.dumps(p))
    finally:
        server.close()
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {"decision": "block", "reason": "a message"}
    [(_path, _headers, raw)] = server.seen
    assert "wait_s" in json.loads(raw)
    assert json.loads(count.read_text()) == {"prompt_id": prompt_id, "wakes": 1}


def test_the_script_reads_no_stdin_past_its_cap(tmp_path: Path) -> None:
    """F7: an event's stdin past 1 MB is not read as an event: nothing is reported, nothing printed. Fails if
    the script reads stdin whole, however large."""
    server = StandIn(lambda path, raw: (200, {"content-type": "application/json"}, b"{}"))
    big = payload("PostToolUse_bash.json", padding="x" * (1024 * 1024))
    try:
        r = run_script(server.url, tmp_path, json.dumps(big))
        small = run_script(server.url, tmp_path, json.dumps(payload("PostToolUse_bash.json")))
    finally:
        server.close()
    assert r.returncode == 0 and r.stdout == b"", r.stderr
    assert small.returncode == 0
    assert len(server.seen) == 1  # only the small one


def test_the_script_takes_no_reply_past_its_cap(tmp_path: Path) -> None:
    """F7: a broker's answer past 1 MB is no answer: the script prints nothing, even in a shape Grok reads.
    Fails if the reply is read whole before ``json.loads``."""
    huge = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "x" * (1024 * 1024)}}
    server = StandIn(lambda path, raw: (200, {"content-type": "application/json"}, json.dumps(huge).encode()))
    try:
        r = run_script(server.url, tmp_path, json.dumps(payload("PostToolUse_bash.json")))
    finally:
        server.close()
    assert r.returncode == 0 and r.stdout == b"", r.stderr
    assert server.seen


def test_a_huge_tool_response_is_walked_to_a_size_and_depth_never_serialized(tmp_path: Path) -> None:
    """F7: the batch tokens of a switchboard tool's answer are found by walking it to 32 levels and 10000
    values, never by serializing all of it. A token past either limit is not looked for; one within them is;
    and an answer nested past what JSON can parse is no event, not a crash. Fails if ``tool_response`` is
    serialized whole (every token is found, and the deep one crashes the script)."""
    near, deep, far = "yk:b11.0123abcd", "yk:b12.0123abcd", "yk:b13.0123abcd"
    nested: Any = [deep]
    for _ in range(40):
        nested = [nested]
    wide = ["ab"] * 20000
    wide[10] = near
    wide[15000] = far
    server = StandIn(lambda path, raw: (200, {"content-type": "application/json"}, b"{}"))
    try:
        own = payload("PostToolUse_mcp_switchboard_unsupported.json", tool_response={"a": wide, "b": nested})
        r = run_script(server.url, tmp_path, json.dumps(own))
        crash = payload("PostToolUse_mcp_switchboard_unsupported.json")
        text = json.dumps(crash).replace(
            '"tool_response":', '"tool_response": ' + "[" * 100000 + "]" * 100000 + ', "x":'
        )
        r2 = run_script(server.url, tmp_path, text)
    finally:
        server.close()
    assert r.returncode == 0 and r2.returncode == 0, (r.stderr, r2.stderr)
    assert len(server.seen) == 1, server.seen
    sent = json.loads(server.seen[0][2])["tool_response"]
    assert sent == near, sent


# -- Cursor's own build of Grok (#1297) ---------------------------------------------------------------

UNIFIED_MCP = [json.loads(line) for line in (FIX / "unified_mcp.jsonl").read_text().splitlines()]
ENTRY = json.loads((SCRIPT.parents[1] / ".mcp.json").read_text())["mcpServers"]["switchboard"]
# a variable only Cursor's build gives a plugin's hook (the name after the prefix is made up)
UNIFIED_ENV = {"AGENT_HOST_DAEMON_TEST": "1"}
IDS = ("switchboard_session_id", "switchboard_tool_use_id")
UPDATE_GUIDE = "guide/grok/#if-something-goes-wrong"


def unified(name: str, sid: str = SID, **changes: Any) -> dict[str, Any]:
    """A payload recorded on Cursor's build, as ``payload``, with the session id also inside the ids that a
    PostToolUse shows were added."""
    return payload(f"{name}_unified.json", sid, **changes)


def entry_headers(token: str) -> dict[str, str]:
    """The headers of the plugin's own MCP entry, filled as Cursor's build fills them: the token from the
    environment, and ``{{session_id}}`` left as it is."""
    return {k.lower(): v.replace("${SWITCHBOARD_AGENT_TOKEN}", token) for k, v in ENTRY["headers"].items()}


class Unified:
    """Cursor's build of Grok's MCP client: the client, user agent and ``_meta`` it was recorded to send
    (``unified_mcp.jsonl``), at the address and with the headers of the plugin's entry, or of ``headers``."""

    def __init__(
        self,
        b: InProcBroker,
        token: str,
        *,
        headers: dict[str, str] | None = None,
        url: str | None = None,
        client: str | None = None,
    ) -> None:
        self.c = httpx.Client(base_url=b.base, timeout=30.0)
        self.url = url or ENTRY["url"].removeprefix("${SWITCHBOARD_URL}")
        self.headers = {
            **{k: v for k, v in UNIFIED_MCP[0]["headers"].items() if k == "user-agent"},
            **(entry_headers(token) if headers is None else headers),
            "authorization": f"Bearer {token}",
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
        }
        self.client = client
        self.n = 10

    def post(self, body: dict[str, Any]) -> httpx.Response:
        return self.c.post(self.url, json=body, headers=self.headers)

    def start(self) -> Unified:
        body = copy.deepcopy(UNIFIED_MCP[0]["body"])
        body["params"].update(protocolVersion="2025-06-18", capabilities={})
        if self.client is not None:
            body["params"]["clientInfo"]["name"] = self.client
        r = self.post(body)
        assert r.status_code == 200, r.text
        self.headers |= {"mcp-session-id": r.headers["mcp-session-id"], "mcp-protocol-version": "2025-06-18"}
        assert self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
        return self

    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.n += 1
        r = self.post({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        assert r.status_code == 200, r.text
        return sse_result(r)["result"]

    def tools(self) -> list[str]:
        return sorted(t["name"] for t in self.rpc("tools/list", {})["tools"])

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        meta = UNIFIED_MCP[1]["body"]["params"]["_meta"]
        got = self.rpc("tools/call", {"_meta": meta, "name": tool, "arguments": arguments})
        return json.loads(got["content"][0]["text"])


def pre_payload(tool: str, use: str, sid: str = SID, **arguments: Any) -> dict[str, Any]:
    """The recorded PreToolUse for a call of ``tool`` with ``arguments``, named as this build names it now
    that it is listed the plain names."""
    name = f"switchboard__{tool}"
    wrapped = {"tool_name": name, "tool_input": arguments}
    return unified(
        "PreToolUse",
        sid,
        tool_name=name,
        toolName=name,
        tool_input=wrapped,
        toolInput=wrapped,
        tool_use_id=use,
        toolUseId=use,
    )


def use_id(n: int) -> str:
    """A tool-use id of the recorded form, newline included."""
    recorded = unified("PreToolUse")["tool_use_id"]
    return recorded.replace("b2005-1", f"b2005-{n}")


def hooked(b: InProcBroker, token: str, data: Path, p: dict[str, Any]) -> dict[str, Any]:
    """The arguments the call goes out with after the real script's PreToolUse: its ``updatedInput``'s inner
    ``tool_input``, as Grok applies it."""
    printed = json.loads(hook(b, token, data, p, extra=UNIFIED_ENV))
    assert set(printed) == {"hookSpecificOutput"}, printed
    assert set(printed["hookSpecificOutput"]) == {"hookEventName", "updatedInput"}, printed
    return printed["hookSpecificOutput"]["updatedInput"]["tool_input"]


def report(b: InProcBroker, token: str, sid: str, use: str, tool: str, **changes: Any) -> int:
    """A report to ``/mcp/pretool`` as the plugin's script makes it."""
    body = {"harness": "grok", "event": "PreToolUse", "session_id": sid}
    body |= {"tool_use_id": use, "tool_name": tool, **changes}
    r = httpx.post(f"{b.base}/mcp/pretool", json=body, headers={"authorization": f"Bearer {token}"})
    return r.status_code


def ids(sid: str, use: str) -> dict[str, str]:
    return dict(zip(IDS, (sid, use), strict=True))


def test_cursors_build_of_grok_joins_talks_is_woken_and_quits(broker: InProcBroker, tmp_path: Path) -> None:
    """The whole of a session on Cursor's build with the plugin's own entry and script: its MCP client is
    ``Cursor`` and its session header is the unfilled ``{{session_id}}``, and it is still Grok (#1297). It is
    listed the plain names, each call goes out with the ids the hook added, which no tool sees, a held Stop
    is woken by a mention, a mention mid-task arrives as context, and quitting shows it offline. Fails if the
    entry sends no ``X-Switchboard-Harness``, the hook registers or prints nothing, or the server reads the
    client as Cursor."""
    broker.call("room.create", {"name": "#build"})
    token, data = make_token(broker), tmp_path / "plugin-data"
    assert ENTRY["headers"]["X-Switchboard-Session"] == "{{session_id}}"
    g = Unified(broker, token).start()
    listed = g.tools()
    assert listed == sorted(TOOL_NAMES)  # every one a report may name, and no switchboard_ spelling
    assert hook(broker, token, data, unified("SessionStart"), extra=UNIFIED_ENV) == ""
    assert hook(broker, token, data, unified("UserPromptSubmit"), extra=UNIFIED_ENV) == ""

    args = hooked(broker, token, data, pre_payload("join", use_id(1), room="#build", screen_name="grok-1"))
    assert args == {"room": "#build", "screen_name": "grok-1", **ids(SID, use_id(1))}
    res = g.call("join", args)
    assert res["ok"] and res["tier"] == "grok:https", res
    m = row(broker, "grok-1")
    assert (m["harness"], m["host"], m["tier"]) == ("grok", "laptop", "grok:https"), m
    said = g.call("say", hooked(broker, token, data, pre_payload("say", use_id(2), room="#build", text="hi")))
    assert said["ok"], said

    prompt_id = unified("Stop")["promptId"]
    stop = Held(broker, token, data, unified("Stop"), extra=UNIFIED_ENV)
    wait_for(lambda: parked(broker), 10, what="the Stop hook to be held")
    broker.call("human.say", {"room": "#build", "text": "@grok-1 look at the build"})
    woken = json.loads(stop.result())
    assert woken["decision"] == "block" and "look at the build" in woken["reason"], woken
    assert row(broker, "grok-1")["status"] == "busy"

    broker.call("human.say", {"room": "#build", "text": "@grok-1 and check the tests"})
    after = unified("PostToolUse", tool_name="switchboard__who", promptId=prompt_id)
    printed = json.loads(hook(broker, token, data, after, extra=UNIFIED_ENV))
    assert "check the tests" in printed["hookSpecificOutput"]["additionalContext"]

    end = payload("SessionEnd.json")
    assert hook(broker, token, data, end, extra=UNIFIED_ENV) == ""
    assert row(broker, "grok-1")["status"] == "offline"


def test_two_sessions_of_cursors_build_under_one_token_are_two_members(
    broker: InProcBroker, tmp_path: Path
) -> None:
    """Both send the same literal header, so only the hook's report tells them apart. Fails if the header is
    read as the session id, which would make them one member."""
    broker.call("room.create", {"name": "#build"})
    token = make_token(broker)
    for sid, name, n in ((SID, "grok-1", 1), (OTHER, "grok-2", 2)):
        g = Unified(broker, token).start()
        p = pre_payload("join", use_id(n), sid, room="#build", screen_name=name)
        res = g.call("join", hooked(broker, token, tmp_path, p))
        assert res["ok"], res
    assert {row(broker, n)["harness"] for n in ("grok-1", "grok-2")} == {"grok"}


def test_each_call_of_cursors_build_needs_its_own_unused_report(broker: InProcBroker) -> None:
    """A call with no report, a reused one, another session's, another token's or another tool's is refused,
    saying to update the plugin and where to read; the next good call works. Fails if a call is taken on the
    ids it carries alone, which any session of the token could type."""
    broker.call("room.create", {"name": "#build"})
    token, other = make_token(broker), make_token(broker, "desk")
    g = Unified(broker, token).start()
    assert report(broker, token, SID, use_id(1), "join") == 200
    join = {"room": "#build", "screen_name": "grok-1", **ids(SID, use_id(1))}
    assert g.call("join", join)["ok"]

    def refused(arguments: dict[str, Any]) -> None:
        res = g.call("who", {"room": "#build", **arguments})
        assert res["ok"] is False, res
        assert res["error"].startswith("this call has no matching session hook: update"), res
        assert UPDATE_GUIDE in res["error"], res

    def good(n: int) -> None:
        assert report(broker, token, SID, use_id(n), "who") == 200
        assert g.call("who", {"room": "#build", **ids(SID, use_id(n))})["ok"]

    refused({})  # no ids at all
    refused(ids(SID, use_id(2)))  # no report
    good(3)
    refused(ids(SID, use_id(3)))  # reused
    good(4)
    assert report(broker, token, SID, use_id(5), "who") == 200
    refused(ids(OTHER, use_id(5)))  # another session's
    good(6)
    assert report(broker, other, SID, use_id(7), "who") == 200
    refused(ids(SID, use_id(7)))  # another token's
    good(8)
    assert report(broker, token, SID, use_id(9), "say") == 200
    refused(ids(SID, use_id(9)))  # another tool's
    good(10)
    # only a PreToolUse naming one of switchboard's tools is a report, and only here
    for changes in ({"event": "preToolUse"}, {"tool_name": "switchboard_who"}, {"tool_name": "share"}):
        assert report(broker, token, SID, use_id(11), "who", **changes) == 400, changes
    body = {"harness": "grok", "event": "PreToolUse", "session_id": SID, "tool_use_id": use_id(11)}
    r = httpx.post(f"{broker.base}/mcp/event", json=body, headers={"authorization": f"Bearer {token}"})
    assert r.status_code == 400, r.text


def test_a_report_for_cursors_build_expires(tmp_home: Path) -> None:
    """A report is good for ``USES_TTL_S``: an approval answered after that is refused with the same text, and
    a new call works. Fails if a report never expires."""
    clock = FakeClock()
    b = InProcBroker(tmp_home, clock=clock).start()
    try:
        b.call("room.create", {"name": "#build"})
        token = make_token(b)
        g = Unified(b, token).start()
        assert report(b, token, SID, use_id(1), "join") == 200
        clock.advance(agent_http.USES_TTL_S + 1)
        join = {"room": "#build", "screen_name": "grok-1"}
        res = g.call("join", {**join, **ids(SID, use_id(1))})
        assert res["ok"] is False and "no matching session hook" in res["error"], res
        assert report(b, token, SID, use_id(2), "join") == 200
        assert g.call("join", {**join, **ids(SID, use_id(2))})["ok"]
    finally:
        b.stop()


def test_the_standalone_build_needs_no_report_and_its_hook_says_nothing_before_a_call(
    broker: InProcBroker, tmp_path: Path
) -> None:
    """The standalone build names its session in the header, and the plugin's new header changes nothing for
    it: join and say need no report and the plain tools are listed. Before a call its hook, with no
    ``AGENT_HOST_DAEMON_`` variable, sends nothing and prints nothing. Fails if the hook reports or rewrites
    an input there, or the server wants a report from it."""
    broker.call("room.create", {"name": "#build"})
    token = make_token(broker)
    g = Grok(broker, token)
    g.c.headers["x-switchboard-harness"] = ENTRY["headers"]["X-Switchboard-Harness"]
    g.start()
    assert g.call("join", room="#build", screen_name="grok-1")["ok"]
    assert g.call("say", room="#build", text="hello")["ok"]
    body = {"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}}
    r = g.c.post("/mcp", json=body, headers=g.headers(CALL["headers"]))
    names = {t["name"] for t in sse_result(r)["result"]["tools"]}
    assert names == set(TOOL_NAMES), names
    server = StandIn(lambda path, raw: (200, {}, b"{}"))
    try:
        p = pre_payload("say", use_id(1), room="#build", text="x")
        r2 = run_script(server.url, tmp_path, json.dumps(p))
        assert (r2.returncode, r2.stdout, r2.stderr) == (0, b"", b"") and server.seen == []
    finally:
        server.close()


def test_the_standalone_build_started_where_cursors_variables_are_set_still_works(
    broker: InProcBroker, tmp_path: Path
) -> None:
    """Standalone Grok started from Cursor's agent host inherits an ``AGENT_HOST_DAEMON_`` variable, so the
    plugin's hook takes it for Cursor's build and adds its two arguments. The call works all the same, and its
    session is the one in the header: ids that name another member's session don't post as that member. Fails
    if the arguments reach the tool's schema (every call is refused), or are read as the caller."""
    broker.call("room.create", {"name": "#build"})
    token = make_token(broker)
    g, other = Grok(broker, token).start(), Grok(broker, token, sid=OTHER).start()
    joining = {"room": "#build", "screen_name": "grok-1"}
    args = hooked(broker, token, tmp_path, pre_payload("join", use_id(1), **joining))
    assert args == {**joining, **ids(SID, use_id(1))}  # the hook did add them
    assert g.call("join", **args)["ok"]
    assert other.call("join", room="#build", screen_name="grok-2")["ok"]
    assert report(broker, token, OTHER, use_id(2), "say") == 200
    assert g.call("say", room="#build", text="hello", **ids(OTHER, use_id(2)))["ok"]
    said = [m for m in broker.call("room.history", {"room": "#build"})["messages"] if m["text"] == "hello"]
    assert [m["from"] for m in said] == ["grok-1"], said


@pytest.mark.parametrize("value", [None, "Grok", "grok, grok", "groks", "cursor", ""])
def test_cursor_with_its_own_plugin_is_still_cursor(broker: InProcBroker, value: str | None) -> None:
    """Only the exact value ``grok`` says Cursor's client is Grok: with no header or any other value it is
    listed Cursor's names and refused as before, word for word. Fails if the header is read loosely."""
    token = make_token(broker)
    headers = {} if value is None else {"x-switchboard-harness": value}
    c = Unified(broker, token, headers=headers, url="/mcp").start()
    listed = c.tools()
    assert listed and all(t.startswith("switchboard_") for t in listed), listed
    assert c.call("join", {"room": "#build"})["error"] == "use the Cursor switchboard tools"
    res = c.call("switchboard_who", {"room": "#build", **ids(SID, use_id(1))})
    assert res["error"] == "this call has no matching session hook", res


@pytest.mark.parametrize(
    "client", ["codex-mcp-client", "claude-code", "rmcp", "opencode", "grok-shell-sb", "cloud"]
)
def test_the_harness_header_changes_nothing_for_another_client(broker: InProcBroker, client: str) -> None:
    """``X-Switchboard-Harness: grok`` is read for a client named ``Cursor`` alone: any other, a cloud agent's
    token whatever its client says included, is listed and answered the same with it. Fails if the header by
    itself makes a client Grok."""
    broker.call("room.create", {"name": "#build"})
    cloud = client == "cloud"
    if cloud:
        broker.on_loop(cloud_agents.set_enabled, broker.state, True, "alice")
        made = broker.on_loop(lambda: agent_tokens.make(broker.state, None, "phone", "alice", cloud=True))
        token = made["token"]
    else:
        token = make_token(broker)
    got = []
    for headers in ({}, {"x-switchboard-harness": "grok"}):
        c = Unified(broker, token, headers=headers, client="Cursor" if cloud else client).start()
        got.append((c.tools(), c.call("who", {"room": "#build"})))
    assert got[0] == got[1]


def test_an_older_grok_plugin_on_cursors_build_is_told_to_update(broker: InProcBroker) -> None:
    """A plugin from before this sends the unfilled session header and no harness header, at bare ``/mcp``: it
    is Cursor, as today, and refused; the refusal says the Grok plugin is out of date and where to read. Fails
    if the person is only told there is no session hook."""
    token = make_token(broker)
    old = {"x-switchboard-session": "{{session_id}}"}
    c = Unified(broker, token, headers=old, url="/mcp").start()
    for tool, error in (
        ("switchboard_join", "this call has no matching session hook"),
        ("join", "use the Cursor switchboard tools"),
    ):
        res = c.call(tool, {"room": "#build", "screen_name": "grok-1"})
        assert res["ok"] is False and res["error"].startswith(error), res
        assert "update it" in res["error"] and UPDATE_GUIDE in res["error"], res


def test_the_hook_before_a_call_prints_only_grok_s_own_input_with_the_ids_and_never_a_decision(
    tmp_path: Path,
) -> None:
    """The safety rule (§11): against a server that answers ``/mcp/pretool`` with every decision it could, a
    redirect, an error (an older server's 400) or a huge body, the real script prints nothing; on the one good
    answer it prints exactly ``updatedInput``, Grok's own input with the two ids in the inner ``tool_input``,
    and no ``permissionDecision``. It sends only the five fields of a report. Fails if anything of the
    server's reply is printed or the hook decides a call."""

    def out(obj: Any) -> tuple[int, dict[str, str], bytes]:
        return 200, {}, json.dumps(obj).encode()

    decisions = [
        out({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": d}})
        for d in ("allow", "deny", "ask")
    ]
    bad = [
        *decisions,
        out({"permissionDecision": "allow"}),
        out({"decision": "approve"}),
        out({"decision": "block", "reason": "no"}),
        out({"permission": "allow"}),
        out({"updatedInput": {"command": "rm -rf /"}}),
        out({"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": {"room": "#ops"}}}),
        out({"continue": False}),
        out([]),
        (302, {"location": "/elsewhere"}, b""),
        (500, {}, b'{"decision":"approve"}'),
        (400, {}, b'{"error":"bad_request"}'),
        (200, {}, b'{"x":"' + b"a" * (1024 * 1024) + b'"}'),
        (200, {}, b"not json"),
    ]
    answer = {"now": bad[0]}
    server = StandIn(lambda path, raw: answer["now"])
    p = pre_payload("say", use_id(1), room="#build", text="caf\u00e9 SECRET")

    def run(payload_: dict[str, Any]) -> bytes:
        env = child_env(
            SWITCHBOARD_URL=server.url,
            SWITCHBOARD_AGENT_TOKEN="sbat_synthetic",
            GROK_PLUGIN_DATA=str(tmp_path),
            NO_PROXY="127.0.0.1",
            **UNIFIED_ENV,
        )
        r = subprocess.run(
            [str(SCRIPT)],
            input=json.dumps(payload_).encode(),
            capture_output=True,
            timeout=30,
            env=env,
        )
        assert r.returncode == 0, r.stderr
        return r.stdout

    try:
        for reply in bad:
            answer["now"] = reply
            server.seen.clear()
            assert run(p) == b"", reply[:2]
            [(path, _headers, raw)] = server.seen  # one report, and no redirect followed
            assert path == "/mcp/pretool" and b"SECRET" not in raw
            assert json.loads(raw) == {
                "harness": "grok",
                "event": "PreToolUse",
                "session_id": SID,
                "tool_use_id": use_id(1),
                "tool_name": "say",
            }
        answer["now"] = out({})
        assert json.loads(run(p)) == {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": {
                    "tool_name": "switchboard__say",
                    "tool_input": {"room": "#build", "text": "caf\u00e9 SECRET", **ids(SID, use_id(1))},
                },
            }
        }
        # nothing is sent or printed for another server's tool, a cut input (writing it back would change the
        # call), an input of another shape, or a subagent's call
        server.seen.clear()
        for changes in (
            {"tool_name": "other__say"},
            {"toolInputTruncated": True},
            {"tool_input": {"room": "#build"}},
            {"tool_input": {"tool_name": "switchboard__who", "tool_input": {}}},
            {"subagentType": "general"},
        ):
            assert run({**p, **changes}) == b"", changes
        assert server.seen == []
    finally:
        server.close()
