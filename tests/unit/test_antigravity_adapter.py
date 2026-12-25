"""Antigravity CLI over HTTPS (DESIGN.md §49.20, #1246): the adapter, the client name, the event mapping, the
hook table and the plugin's static shape, from the payloads agy 1.6.4 really sent
(``tests/fixtures/payloads/antigravity/``).

The engine tests run on a ``FakeClock`` and no broker: a held Stop hook is a park the engine opens, a wake is
what resolves it, and the session's next hook says what became of the follow-up. The process side (the script
itself against a stub and against a broker) is in ``tests/integration/test_antigravity_hook_script.py`` and
``tests/integration/test_agents_http_antigravity.py``."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeClock
from engine_agents import STOP_MAX_WAIT_S, listener, session
from engine_world import World

from switchboard.adapters import HTTPS_ANTIGRAVITY, build_adapters
from switchboard.adapters.base import HOOK_CONTEXT_EVENTS, client_wait_limit
from switchboard.adapters.https import (
    ANTIGRAVITY_NO_SESSION,
    ANTIGRAVITY_TIER,
    HttpsAntigravityAdapter,
)
from switchboard.broker import agent_http
from switchboard.broker import hook_replies as hr
from switchboard.broker.agents import HOOK_EVENTS, parse_hook_event
from switchboard.config import Config
from switchboard.models import Participant, Release

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures" / "payloads" / "antigravity"
CFG = Config(human_name="alice")
WAKE = Release(items=(), kind="wake", counted=True, reason="human")
PRIO = Release(items=(), kind="priority", counted=False, reason="human")
SID = "00000000-0000-4000-8000-0000000b1001"


def part(**kw: Any) -> Participant:
    base: dict[str, Any] = {f.name: None for f in dataclasses.fields(Participant)}
    base.update(
        id=7,
        harness="antigravity",
        session_key=f"antigravity@laptop:{SID}",
        session_id=SID,
        host="laptop",
        status="idle",
        approval_mode="prompting",
        boundary_seq=0,
        gen_tainted=False,
        rearms_in_gen=0,
        created_at=1.0,
    )
    base.update(kw)
    return Participant(**base)


@pytest.fixture
def w(tmp_path: Path, clock: FakeClock) -> World:
    return World(tmp_path, clock, Config(human_name="alice").with_delivery(quiet_s=0.0, max_hold_s=0.0))


def test_the_client_name_agy_sends_is_antigravity_and_nothing_like_it_is() -> None:
    """agy names its MCP client ``antigravity-client`` (recorded in https_mcp.jsonl, every request's
    ``_meta``). Fails if the broker refuses agy's tools as ``unsupported``, or a look-alike name is taken for
    it."""
    names = set()
    for line in (FIX / "https_mcp.jsonl").read_text().splitlines():
        params = json.loads(line)["body"].get("params") or {}
        info = (params.get("_meta") or {}).get("io.modelcontextprotocol/clientInfo")
        if info:
            names.add(info["name"])
    assert names == {"antigravity-client"}
    assert agent_http.harness_of("antigravity-client") == "antigravity"
    for other in ("antigravity", "Antigravity-client", "antigravity-client-2", "agy", "antigravity-", ""):
        assert agent_http.harness_of(other) is None, other
    assert "Antigravity" in agent_http.UNSUPPORTED


def test_an_antigravity_session_is_keyed_by_its_conversation_and_a_subagents_call_is_refused() -> None:
    """The session is the conversation the call names on the token's device. A call that names none (a
    subagent's call, whose root is another conversation, is left with none: ``agent_http`` drops its id) is
    refused with one plain sentence. Fails if agy gets another harness's rules or a subagent can join."""
    a = build_adapters(CFG)[HTTPS_ANTIGRAVITY]
    assert isinstance(a, HttpsAntigravityAdapter) and a.harness == "antigravity"
    assert a.session_key("laptop", SID) == f"antigravity@laptop:{SID}"
    for none in (None, ""):
        with pytest.raises(ValueError, match="names no session of its own") as err:
            a.session_key("laptop", none)
        assert str(err.value) == ANTIGRAVITY_NO_SESSION and "subagent" in ANTIGRAVITY_NO_SESSION
    tier, note = a.tier(part())
    assert tier == ANTIGRAVITY_TIER == "antigravity:https"
    assert note is not None and "1 hour" in note and "10 wakes" in note and "type in Antigravity" in note
    assert (
        a.reports_approval_mode is False
    )  # agy's hooks carry no permission mode, and none says a prompt is open


def test_the_wake_limit_is_said_where_a_person_and_an_agent_look() -> None:
    """agy takes 10 continues in a row (measured): the join text, the parked reason and the tier note say 10
    and that the person must type after. Fails if any of the three keeps Grok's 7 or says nothing."""
    a = HttpsAntigravityAdapter(CFG)
    p = part()
    sink = type("S", (), {"path": "stop_followup", "id": 9})()
    assert a.route(p, WAKE, sink, 0.0).kind == "sink"
    assert a.route(p, PRIO, None, 0.0).kind == "pull"
    r = a.route(p, WAKE, None, 0.0)
    assert r.kind == "none" and "10 wakes" in (r.reason or "") and "type in Antigravity" in (r.reason or "")
    join = a.join_guidance(p, "#build")
    assert "at most 10 times" in join and "1 hour" in join and "types in Antigravity" in join
    assert "7 times" not in join and "Grok" not in join


def test_an_antigravity_stop_is_held_only_when_the_script_asks_for_it() -> None:
    """The script asks for 3630 s (``wait_s``) and the broker holds it 5 s less; a Stop that asks for nothing
    (a plain report: past 10 wakes, or a queued prompt) is never held."""
    a = HttpsAntigravityAdapter(CFG)
    held = agent_http.hook_params("Stop", {"session_id": SID, "wait_s": 3630}, 100.0)
    assert a.park_s(part(), parse_hook_event("antigravity", "Stop", held)) == 3625.0
    plain = agent_http.hook_params("Stop", {"session_id": SID}, 100.0)
    assert a.park_s(part(), parse_hook_event("antigravity", "Stop", plain)) is None


def test_the_broker_reads_agys_events_by_name_and_by_invocation_number() -> None:
    """A PreInvocation is read by its ``invocation_num``: 0 begins a turn (UserPromptSubmit), an int above 0
    goes on with it (an event of its own); a missing, negative, odd or bool number is no event, and so is any
    name the plugin doesn't report (PostInvocation, PreToolUse). Fails if a turn's own prompt is read as a
    continuation, or a malformed report is taken."""
    read = agent_http._antigravity_event
    assert read("SessionStart", None) == "SessionStart"
    assert read("PostToolUse", None) == "PostToolUse"
    assert read("Stop", None) == "Stop"
    assert read("PreInvocation", 0) == "UserPromptSubmit"
    assert read("PreInvocation", 1) == read("PreInvocation", 9) == "PreInvocation"
    for odd in (None, -1, True, False, 1.0, "1", [1], {}):
        assert read("PreInvocation", odd) is None, odd
    for name in ("PostInvocation", "PreToolUse", "UserPromptSubmit", "SessionEnd", "stop", "", None, 3):
        assert read(name, 0) is None, name
    assert agent_http.ANTIGRAVITY_EVENTS == {"SessionStart", "PreInvocation", "PostToolUse", "Stop"}
    assert HOOK_EVENTS["antigravity"] == frozenset(
        {"SessionStart", "UserPromptSubmit", "PreInvocation", "PostToolUse", "Stop"}
    )


def test_the_hook_table_answers_agy_with_its_two_shapes_only() -> None:
    """Context is ``injectSteps`` at PreInvocation (a turn's first, read as UserPromptSubmit, and the rest),
    and never after a tool, which agy could only use to replace the tool's result; a Stop's answer is
    ``decision: continue``. Fails if any other event or shape is printable for agy."""
    ctx, cont = {"kind": "context", "text": "hello"}, {"kind": "continue", "text": "wake"}
    want = {"injectSteps": [{"systemMessage": {"systemMessage": "hello"}}]}
    for event in ("UserPromptSubmit", "PreInvocation"):
        assert hr.reply_for("antigravity", event, ctx) == want
    assert hr.reply_for("antigravity", "Stop", cont) == {"decision": "continue", "reason": "wake"}
    for event in ("PostToolUse", "PostToolUseFailure", "SessionStart", "Notification", "SessionEnd"):
        assert (
            hr.reply_for("antigravity", event, ctx) is None
            and hr.reply_for("antigravity", event, cont) is None
        )
    assert HOOK_CONTEXT_EVENTS["antigravity"] == frozenset({"UserPromptSubmit", "PreInvocation"})
    assert HOOK_CONTEXT_EVENTS["antigravity"] == frozenset(hr.CONTEXT_EVENTS["antigravity"])


def test_antigravity_s_wait_cap_and_context_size() -> None:
    """``[antigravity]`` in config.toml: a 60 s wait() by default (a Stop listener wakes it), never past 170 s
    (agy's default tool timeout is 180 s), and 8000 characters of hook context, which the table prints
    whole."""
    a = HttpsAntigravityAdapter(CFG)
    assert a.caps().wait_cap_s == 60 and a.caps().ctx_max_chars == 8000 == hr.CONTEXT_MAX["antigravity"]
    assert client_wait_limit("antigravity") == 170
    big = HttpsAntigravityAdapter(
        Config(human_name="alice", antigravity=dataclasses.replace(CFG.antigravity, wait_cap_s=5000))
    )
    assert big.caps().wait_cap_s == 170


def wake_a_held_stop(w: World) -> tuple[Any, Any, Any, dict[str, Any]]:
    """An idle session in its Stop hook, a person's message that wakes it, and the wake's answer, acknowledged
    as the hook's output going out."""
    p, m, park = listener(w, "antigravity-1", "antigravity", status="busy")
    msg = w.human("@antigravity-1 look at the build", mentions=("antigravity-1",))
    [wake] = w.resolved(park.sink_id)
    w.actions += w.engine.on_hook_ack(wake["batch_id"], wake["ack"])
    return p, m, msg, wake


@pytest.mark.parametrize("next_hook", ["PreInvocation", "PostToolUse"])
def test_a_follow_up_is_confirmed_by_the_turn_it_continued(w: World, next_hook: str) -> None:
    """A Stop hook's continue keeps counting ``invocationNum``, so the continued turn's next model call
    (PreInvocation) or tool (PostToolUse) says the model has the follow-up. Fails if the model call that a
    continue starts is not evidence, so the message stays offered."""
    p, m, msg, wake = wake_a_held_stop(w)
    assert w.states(m)[msg.id] == "offered"
    w.hook(p, next_hook, ok=True) if next_hook == "PostToolUse" else w.hook(p, next_hook)
    assert w.store.get_batch(wake["batch_id"]).state == "confirmed"
    assert w.states(m)[msg.id] == "in_context"
    assert w.p(p).status == "busy"


def test_a_stop_before_any_model_call_takes_the_follow_up_again(w: World) -> None:
    """agy makes a model call for every continue it gets, so a Stop with none before it is the same Stop
    asking again: the answer was lost on the way. The follow-up goes back to pending and this Stop is handed
    it. Fails if the retry confirms it: the model never saw the message, and a message to nobody in particular
    has no reminder to save it."""
    p, _m, park = listener(w, "antigravity-1", "antigravity", status="busy")
    w.human("the build is red")
    [wake] = w.resolved(park.sink_id)
    w.actions += w.engine.on_hook_ack(wake["batch_id"], wake["ack"])
    out = w.hook(p, "Stop", max_wait_s=900)
    batch = w.store.get_batch(wake["batch_id"])
    assert (batch.state, batch.expire_reason) == ("expired", "listen_retry")
    assert out is not None and out.kind == "park"
    [again] = w.resolved(out.sink_id)
    assert "the build is red" in again["text"] and again["batch_id"] != wake["batch_id"]


def test_a_prompt_before_the_follow_ups_next_hook_sends_it_back_to_pending(w: World) -> None:
    """A continue keeps counting ``invocationNum``, so a turn that starts at 0 while a follow-up is out is its
    person's own prompt, or a background report: the follow-up did not run. Its batch expires as
    ``human_prompt`` (as Grok's does) and the message goes back to pending; the session is busy now, so the
    same model call is handed it as context. Fails if a message the model never saw is marked delivered."""
    p, m, msg, wake = wake_a_held_stop(w)
    out = w.hook(p, "UserPromptSubmit")
    batch = w.store.get_batch(wake["batch_id"])
    assert (batch.state, batch.expire_reason) == ("expired", "human_prompt")
    assert out is not None and out.kind == "context" and "look at the build" in out.text
    assert out.batch_id != wake["batch_id"] and w.p(p).status == "busy"


def test_a_follow_up_not_yet_acknowledged_is_not_confirmed_by_a_model_call(w: World) -> None:
    """Until the answer went out, a PreInvocation of the same turn confirms nothing. Fails if a hook that was
    already running confirms a wake the broker has not handed over."""
    p, m, park = listener(w, "antigravity-1", "antigravity", status="busy")
    msg = w.human("@antigravity-1 hi", mentions=("antigravity-1",))
    [wake] = w.resolved(park.sink_id)
    w.hook(p, "PreInvocation")
    assert w.store.get_batch(wake["batch_id"]).state != "confirmed"
    assert w.states(m)[msg.id] == "offered"  # offered, not confirmed


def test_pre_invocation_makes_the_session_busy_and_carries_priority_context(w: World) -> None:
    """A session between turns is idle; each model call of a turn says it is busy, and a priority message that
    came meanwhile is handed to that model call as context (once). Fails if a PreInvocation leaves the session
    idle, or a busy session hears nothing until its next read."""
    p, m = session(w, "antigravity-1", "antigravity", status="idle")
    w.hook(p, "UserPromptSubmit")
    assert w.p(p).status == "busy"
    w.human("@antigravity-1 stop and check the tests", mentions=("antigravity-1",))
    out = w.hook(p, "PreInvocation")
    assert w.p(p).status == "busy"
    assert out is not None and out.kind == "context" and "stop and check the tests" in out.text
    assert w.hook(p, "PreInvocation") is None  # said once
    w.hook(p, "Stop", max_wait_s=STOP_MAX_WAIT_S)
    assert w.p(p).status == "idle"


def test_a_tool_hook_never_carries_context_for_antigravity(w: World) -> None:
    """A tool hook can only replace the tool's result in agy, so no PostToolUse is handed context. Fails if
    the engine offers context at a hook the table can't print."""
    p, _m = session(w, "antigravity-1", "antigravity", status="busy")
    w.human("@antigravity-1 now", mentions=("antigravity-1",))
    assert w.hook(p, "PostToolUse", ok=True) is None
    assert w.hook(p, "PreInvocation") is not None
