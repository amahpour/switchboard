"""Antigravity's hook script (``plugins/antigravity/lib/hook.py``, DESIGN.md §49.20, #1246) as a child
process, run as agy runs it (through ``sh``, in the plugin's folder, the recorded payload on stdin), against a
stub that records what it is sent and answers what the test says. The broker itself is in
``test_agents_http_antigravity.py``.

What is checked here is the script's side of the line: what it reports for each recorded hook and what never
leaves the machine, where the address and the token come from, what it may print, how it waits and when it
steps aside. Nothing sleeps to mean "by now": a test waits for the stub to see the held request, or for the
process to end."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fakes.antigravity_agent import FIX, PLUGIN, SERVER, SID, SUB, AgyHome, Stub
from fakes.waiting import wait_for

MARK = "SECRETMARK"
TOKEN = "sbat_" + "a" * 43
ALLOWED = {
    "harness",
    "event",
    "session_id",
    "invocation_num",
    "execution_num",
    "reason",
    "model",
    "tool_name",
    "tool_response",
    "wait_s",
}
CONTEXT = {"injectSteps": [{"systemMessage": {"systemMessage": "[switchboard] hello"}}]}
CONTINUE = {"decision": "continue", "reason": "[switchboard] a message"}
FAST = {"SWITCHBOARD_ANTIGRAVITY_WATCH_S": "0.05"}
BEGAN_MS = 1_000_000  # the time a turn "began" in the turn file of the tests that need one
LATER_MS = 2_000_000


@pytest.fixture
def stub() -> Any:
    s = Stub()
    yield s
    s.close()


@pytest.fixture
def agy(tmp_path: Path, stub: Stub) -> AgyHome:
    return AgyHome(tmp_path / f"{MARK}-home", stub.url, TOKEN)


def alive(pid: int) -> bool:
    """Whether a process is still running (a zombie nobody has reaped is not)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def write_turn(agy: AgyHome, t: Any = BEGAN_MS, sid: str = SID) -> None:
    path = agy.turn_file(sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"t": t}))


def stop_body(stub: Stub) -> dict[str, Any]:
    wait_for(lambda: stub.count() >= 1, 20, what="the Stop report")
    body = stub.bodies()[-1]
    assert body["event"] == "Stop"
    return body


def private(p: dict[str, Any], home: AgyHome) -> dict[str, Any]:
    """The payload with a marker string in everything that is the person's: the prompt, the paths, the tool's
    arguments, its answer and its error. The marker is in the home's folder name too, so every path has it."""
    p = dict(p)
    for key in ("lastUserInput", "cwd", "transcriptPath", "error"):
        if key in p:
            p[key] = f"{MARK}-{key}"
    p["workspacePaths"] = [f"/{MARK}/ws"]
    p["transcriptPath"] = f"{home.brain(p['conversationId'])}/{MARK}-transcript.jsonl"
    call = p.get("toolCall")
    if isinstance(call, dict):
        args = call.get("args") or {}
        if call.get("name") == "call_mcp_tool":
            call["args"] = {**args, "Arguments": {"text": f"{MARK}-argument"}}
        else:
            call["args"] = {k: f"{MARK}-{k}" for k in args}
        p["result"] = f"{MARK}-result yk:b7.0a1b2c3d {MARK}-more"
    return p


FIXTURES = sorted(p.name for p in FIX.glob("*.json"))
SENT = {
    "SessionStart.json": {"event": "SessionStart"},
    "PreInvocation_prompt.json": {"event": "PreInvocation", "invocation_num": 0},
    "PreInvocation_after_tool.json": {"event": "PreInvocation", "invocation_num": 1},
    "PreInvocation_continuation.json": {"event": "PreInvocation", "invocation_num": 1},
    "PostToolUse_mcp.json": {"event": "PostToolUse", "tool_name": "rooms", "tool_response": "yk:b7.0a1b2c3d"},
    "Stop.json": {"event": "Stop", "reason": "NO_TOOL_CALL", "execution_num": 0, "wait_s": 900},
    "Stop_continuation.json": {"event": "Stop", "reason": "NO_TOOL_CALL", "execution_num": 1, "wait_s": 900},
    "Stop_background.json": {"event": "Stop", "reason": "NO_TOOL_CALL", "execution_num": 0, "wait_s": 900},
}
SILENT = {
    "PostToolUse_read_file.json": "one of agy's own tools",
    "PostToolUse_subagent.json": "a subagent's tool",
    "SessionStart_subagent.json": "a subagent's start",
    "Stop_subagent.json": "a subagent's end",
    "PreToolUse_mcp.json": "a hook the plugin does not register",
    "PostInvocation.json": "a hook the plugin does not register",
}


def test_the_table_covers_every_recorded_hook() -> None:
    """Every recorded payload is either reported or not, and the table says which: a new fixture must be
    decided on. Fails if a fixture is in neither list."""
    assert set(FIXTURES) == set(SENT) | set(SILENT)


@pytest.mark.parametrize("name", sorted(SENT))
def test_each_recorded_hook_is_reported_as_the_broker_expects_and_nothing_private_goes_with_it(
    agy: AgyHome, stub: Stub, name: str
) -> None:
    """The report of each hook agy sent: the event (agy's own name), the conversation's id, the counters, the
    end's reason and the model; for a switchboard tool its name and only the batch tokens of its answer, found
    in a ``result`` that is otherwise marker text. The payload carries markers in the prompt, the paths, the
    tool's arguments, its answer and its error: none of them is in any request. Fails if the script sends a
    key outside its list, a value of the person's, or the wrong counter."""
    stub.replies = [({}, "ended")]
    p = private(agy.payload(name), agy)
    assert agy.run(p) == ""
    [body] = stub.bodies()
    want = {"harness": "antigravity", "session_id": SID, "model": "gemini-helium-low", **SENT[name]}
    assert body == want, body
    assert set(body) <= ALLOWED
    for request in stub.requests:
        assert MARK not in request["raw"] and MARK not in json.dumps(request["headers"]), request
        assert request["path"] == "/mcp/event"
    assert stub.requests[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    version = json.loads((PLUGIN / "plugin.json").read_text())["version"]
    assert stub.requests[0]["headers"]["X-Switchboard-Plugin-Version"] == version


@pytest.mark.parametrize("name", sorted(SILENT))
def test_a_hook_that_is_not_the_sessions_or_not_switchboards_is_not_reported(
    agy: AgyHome, stub: Stub, name: str
) -> None:
    """A subagent's hook (its ``conversationId`` is not its ``rootConversationId``), one of agy's own tools,
    and the two hooks the plugin does not register (PreToolUse could decide a permission, §11) report nothing,
    and print nothing, even when the broker would answer. Fails if any of them reaches the broker."""
    stub.replies = [(CONTEXT, None), (CONTINUE, None)]
    assert agy.run(agy.payload(name)) == ""
    assert stub.count() == 0


def test_a_hook_with_no_conversation_or_a_root_that_is_not_its_own_is_not_reported(
    agy: AgyHome, stub: Stub
) -> None:
    """Fails closed: a hook whose ids are missing, empty, not text, or different is a subagent's as far as the
    script can tell, and is not reported."""
    for ids in (
        {"conversationId": SID},  # no root
        {"rootConversationId": SID},  # no conversation
        {"conversationId": "", "rootConversationId": ""},
        {"conversationId": 5, "rootConversationId": 5},
        {"conversationId": SID, "rootConversationId": SUB},
        {"conversationId": SID, "rootConversationId": None},
        {"conversationId": "x" * 129, "rootConversationId": "x" * 129},
    ):
        p = agy.payload("SessionStart.json")
        for k in ("conversationId", "rootConversationId"):
            p.pop(k, None)
        p.update(ids)
        assert agy.run(p) == ""
    assert stub.count() == 0


def test_a_reported_tool_is_switchboards_by_either_of_agys_names_for_it(agy: AgyHome, stub: Stub) -> None:
    """``call_mcp_tool`` naming the plugin's server, or agy's eager ``mcp_switchboard_switchboard_<tool>``, is
    switchboard's; another server's ``call_mcp_tool``, and any other name, is not. Fails if another server's
    tool is reported (its name and result would leave the machine) or switchboard's is missed."""
    base = agy.payload("PostToolUse_mcp.json")
    other = {
        **base,
        "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "other_server", "ToolName": "say"}},
    }
    eager = {**base, "toolCall": {"name": "mcp_switchboard_switchboard_say", "args": {"text": "x"}}}
    lookalike = {**base, "toolCall": {"name": "mcp_switchboard_other_say", "args": {}}}
    nameless = {**base, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": SERVER}}}
    for p in (other, lookalike, nameless):
        assert agy.run(p) == ""
    assert stub.count() == 0
    assert agy.run(eager) == ""
    assert [(b["tool_name"], b["tool_response"]) for b in stub.bodies()] == [("say", "")]


def test_only_the_batch_tokens_of_a_switchboard_answer_are_sent(agy: AgyHome, stub: Stub) -> None:
    """The answer of a switchboard tool is walked for batch tokens, in order and each once, and only those are
    sent: a token-shaped string that is not a batch token, and any other text, is not. Fails if the answer, or
    a part of it, is relayed."""
    p = agy.payload(
        "PostToolUse_mcp.json",
        result=f"{MARK} yk:b12.0a1b2c3d text yk:b3.ffffffff yk:b12.0a1b2c3d yk:b4.XYZ yk:bq.00000000 {MARK}",
    )
    assert agy.run(p) == ""
    assert stub.bodies()[0]["tool_response"] == "yk:b12.0a1b2c3d yk:b3.ffffffff"
    stub.requests.clear()
    nested = agy.payload("PostToolUse_mcp.json", result={"a": [f"{MARK}", "yk:b5.00000001"], "b": {"c": "x"}})
    assert agy.run(nested) == ""
    assert stub.bodies()[0]["tool_response"] == "yk:b5.00000001"
    assert MARK not in stub.requests[0]["raw"]


def test_a_malformed_counter_is_not_reported_for_a_model_call_and_not_waited_on_at_a_stop(
    agy: AgyHome, stub: Stub
) -> None:
    """A PreInvocation with no usable ``invocationNum`` is not reported (the broker would refuse it); a Stop
    with no usable ``executionNum`` is reported plain, never held. Fails if a bool, a negative or text is sent
    as a counter."""
    for odd in (None, True, -1, "0", 1.5, [0]):
        assert agy.run(agy.payload("PreInvocation_prompt.json", invocationNum=odd)) == "", odd
    assert stub.count() == 0
    for odd in (None, True, -1, "0", 1.5, [0], 10, 11):
        stub.requests.clear()
        assert agy.run(agy.payload("Stop.json", executionNum=odd)) == "", odd
        body = stop_body(stub)
        assert "wait_s" not in body, (odd, body)
        assert body.get("execution_num") in (None, 10, 11), (odd, body)


# ------------------------------------------------------------------------------ the address and the token
def test_the_environments_address_and_token_are_never_used(agy: AgyHome, stub: Stub, tmp_path: Path) -> None:
    """The address and the token come from the plugin's own values in agy's config.json. The environment may
    hold another harness's (#1241, #1243), so ``SWITCHBOARD_URL`` and ``SWITCHBOARD_AGENT_TOKEN`` set to
    another broker and another token are not used: the report goes to the configured one with the configured
    token. Fails if the script prefers, or falls back to, the environment."""
    other = Stub()
    try:
        env = {"SWITCHBOARD_URL": other.url, "SWITCHBOARD_AGENT_TOKEN": "sbat_" + "b" * 43}
        assert agy.run(agy.payload("SessionStart.json"), **env) == ""
        assert stub.requests[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
        assert other.count() == 0
        # with nothing configured, the environment is no fallback
        (agy.config_dir / "config.json").unlink()
        stub.requests.clear()
        assert agy.run(agy.payload("SessionStart.json"), **env) == ""
        assert stub.count() == 0 and other.count() == 0
    finally:
        other.close()


def values(url: Any, token: Any) -> str:
    """A config.json with the plugin's two variables as given (a value of any type)."""
    server = {SERVER: {"variables": {"SWITCHBOARD_URL": url, "SWITCHBOARD_AGENT_TOKEN": token}}}
    return json.dumps({"plugins": {"switchboard": {"mcp": server}}})


BAD_CONFIGS = {
    "missing": None,
    "not json": "not json",
    "a list": "[]",
    "empty": "{}",
    "plugins a list": json.dumps({"plugins": []}),
    "no server": json.dumps({"plugins": {"switchboard": {"mcp": {}}}}),
    "another plugin": json.dumps({"plugins": {"other": {"mcp": {SERVER: {"variables": {}}}}}}),
    "variables a list": json.dumps({"plugins": {"switchboard": {"mcp": {SERVER: {"variables": []}}}}}),
    "no token": json.dumps(
        {"plugins": {"switchboard": {"mcp": {SERVER: {"variables": {"SWITCHBOARD_URL": "u"}}}}}}
    ),
    "address a number": values(1, "t"),
    "address empty": values("", "t"),
    "token empty": values("http://127.0.0.1:9", ""),
    "token a number": values("http://127.0.0.1:9", 5),
    "plain http elsewhere": values("http://example.com", "t"),
    "another scheme": values("ftp://127.0.0.1", "t"),
    "too large": "{" + " " * (300 * 1024) + "}",
}


@pytest.mark.parametrize("case", sorted(BAD_CONFIGS))
def test_anything_odd_in_the_file_of_values_means_no_report(agy: AgyHome, stub: Stub, case: str) -> None:
    """A missing, unreadable, oversized or oddly shaped config.json, a value that is not text or is empty, and
    an address that is not https (or http on this machine) report nothing and print nothing: no token is sent
    to an address nobody set. Fails if any of them reaches a server."""
    path = agy.config_dir / "config.json"
    if BAD_CONFIGS[case] is None:
        path.unlink()
    else:
        path.write_text(BAD_CONFIGS[case])
    assert agy.run(agy.payload("SessionStart.json")) == ""
    assert agy.run(agy.payload("Stop.json")) == ""
    assert stub.count() == 0


def test_the_plugin_folder_is_found_without_plugin_root(agy: AgyHome, stub: Stub) -> None:
    """With no ``PLUGIN_ROOT`` the script uses its own folder's parent: the plugin's folder, and the file of
    values two folders above it. Fails if the script needs the variable."""
    env = agy.env()
    env.pop("PLUGIN_ROOT")
    proc = subprocess.run(
        ["sh", "-c", "exec python3 lib/hook.py"],
        cwd=agy.plugin,
        env=env,
        input=json.dumps(agy.payload("SessionStart.json")),
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0 and proc.stdout == "", proc.stderr
    assert stub.count() == 1


# ------------------------------------------------------------------------------------- what it prints
def test_a_model_call_prints_only_the_exact_context_shape(agy: AgyHome, stub: Stub) -> None:
    """The broker's answer at PreInvocation is printed when it is exactly ``injectSteps`` with one
    ``systemMessage`` step carrying text, on the first call of a turn and on a later one; anything else, a
    permission override included, prints nothing. Fails if a reply with another key, step or type reaches
    agy."""
    for name in ("PreInvocation_prompt.json", "PreInvocation_after_tool.json"):
        stub.replies = [(CONTEXT, None)]
        assert json.loads(agy.run(agy.payload(name))) == CONTEXT
    bad: list[Any] = [
        {**CONTEXT, "permissionOverrides": {"x": 1}},
        {"injectSteps": []},
        {"injectSteps": [{"systemMessage": {"systemMessage": ""}}]},
        {"injectSteps": [{"systemMessage": {"systemMessage": 5}}]},
        {"injectSteps": [{"systemMessage": {"systemMessage": "x", "extra": 1}}]},
        {
            "injectSteps": [
                {"systemMessage": {"systemMessage": "x"}},
                {"systemMessage": {"systemMessage": "y"}},
            ]
        },
        {"injectSteps": [{"systemMessage": {"systemMessage": "x"}, "overwrite": True}]},
        {"injectSteps": "x"},
        {"decision": "allow"},
        CONTINUE,
        [],
        "text",
        {},
    ]
    for reply in bad:
        stub.replies = [(reply, None)]
        assert agy.run(agy.payload("PreInvocation_after_tool.json")) == "", reply


def test_a_stop_prints_only_the_exact_continue_shape(agy: AgyHome, stub: Stub) -> None:
    """A held Stop's answer is printed when it is exactly ``decision: continue`` and a reason; anything else
    (``allow``, a ``block``, an override, an extra key, the context shape) prints nothing. Fails if a reply
    that could decide, approve or end the turn is passed on."""
    stub.replies = [(CONTINUE, None)]
    assert json.loads(agy.run(agy.payload("Stop.json"))) == CONTINUE
    bad: list[Any] = [
        {"decision": "allow", "reason": "x"},
        {"decision": "block", "reason": "x"},
        {"decision": "continue", "reason": ""},
        {"decision": "continue", "reason": 3},
        {"decision": "continue"},
        {**CONTINUE, "terminationBehavior": "x"},
        {**CONTINUE, "permissionOverrides": {}},
        CONTEXT,
        {},
        None,
        "continue",
    ]
    for reply in bad:
        stub.requests.clear()
        stub.replies = [(reply, "ended")]
        assert agy.run(agy.payload("Stop.json")) == "", reply


@pytest.mark.parametrize("name", ["SessionStart.json", "PostToolUse_mcp.json"])
def test_the_other_reports_print_nothing_whatever_the_broker_answers(
    agy: AgyHome, stub: Stub, name: str
) -> None:
    """A tool hook could only replace the tool's result, and SessionStart has no way to carry context: both
    print nothing even for a reply that is a valid shape elsewhere. Fails if the script prints at them."""
    for reply in (CONTEXT, CONTINUE):
        stub.replies = [(reply, None)]
        assert agy.run(agy.payload(name)) == ""


# ------------------------------------------------------------------------------------------------- rounds
def test_a_stop_waits_in_rounds_and_parks_again_only_after_a_round_that_ran_out(
    agy: AgyHome, stub: Stub
) -> None:
    """Each round asks the broker for at most 900 s (10 with the test knob), the next starts only when the
    broker says the round ran out (``X-Switchboard-Park: again``), and a message ends the wait and is printed.
    Fails if a round is asked for more than the knob allows, or the wait ends after an empty round."""
    stub.replies = [({}, "again"), ({}, "again"), (CONTINUE, None)]
    out = agy.run(agy.payload("Stop.json"), SWITCHBOARD_ANTIGRAVITY_ROUND_S="10")
    assert json.loads(out) == CONTINUE
    assert [b["wait_s"] for b in stub.bodies()] == [10, 10, 10]
    stub.requests.clear()
    stub.replies = [({}, "ended"), (CONTINUE, None)]
    assert agy.run(agy.payload("Stop.json")) == ""
    assert [b["wait_s"] for b in stub.bodies()] == [900]


# ----------------------------------------------------------------------------- the wake limit (executionNum)
@pytest.mark.parametrize(("n", "waits"), [(0, True), (8, True), (9, True), (10, False), (11, False)])
def test_a_stop_waits_only_while_agy_would_take_another_continue(
    agy: AgyHome, stub: Stub, n: int, waits: bool
) -> None:
    """agy takes 10 continues in a row and ignores the 11th, so a Stop with ``executionNum`` 9 (the 10th
    continue) is still held and one with 10 is a plain report: the session is idle and not listening until its
    person types. Fails if the script holds a Stop whose continue agy would ignore (the turn would hang for an
    hour), or stops listening one wake early."""
    stub.replies = [({}, "ended")]
    assert agy.run(agy.payload("Stop.json", executionNum=n)) == ""
    body = stop_body(stub)
    assert body["execution_num"] == n and ("wait_s" in body) is waits, body


@pytest.mark.parametrize("reason", ["MAX_STEPS", "ERROR", "USER_CANCELLED", "no_tool_call", "", None])
def test_a_stop_that_is_not_a_plain_end_of_a_turn_is_not_held(agy: AgyHome, stub: Stub, reason: Any) -> None:
    """Only a turn that ended because the model made no tool call (``NO_TOOL_CALL``) is held: any other reason
    is reported plain. Fails if a turn that ended for another reason is held."""
    p = agy.payload("Stop.json")
    if reason is None:
        p.pop("terminationReason")
    else:
        p["terminationReason"] = reason
    assert agy.run(p) == ""
    assert "wait_s" not in stop_body(stub)


# --------------------------------------------------------------------- a prompt typed while the model worked
def waits(agy: AgyHome, stub: Stub, **changes: Any) -> bool:
    """Run a Stop (the stub answers at once) and say whether it asked to be held."""
    stub.requests.clear()
    stub.replies = [({}, "ended")]
    assert agy.run(agy.payload("Stop.json", **changes)) == ""
    return "wait_s" in stop_body(stub)


def test_a_turn_starts_by_writing_its_time_and_only_a_turns_first_model_call_does(
    agy: AgyHome, stub: Stub
) -> None:
    """``PreInvocation`` 0 writes the time (ms) into one small file under ``PLUGIN_DATA``, named by a hash of
    the conversation's id; a later one, a subagent's and a hook with no ``PLUGIN_DATA`` write none. Fails if
    the Stop has no time to compare a typed prompt's with."""
    agy.run(agy.payload("PreInvocation_prompt.json"))
    t = json.loads(agy.turn_file().read_text())["t"]
    assert isinstance(t, int) and t > 1_700_000_000_000  # a time in milliseconds, not seconds
    assert MARK not in agy.turn_file().read_text() and SID not in str(agy.turn_file())
    agy.turn_file().unlink()
    agy.run(agy.payload("PreInvocation_after_tool.json"))
    agy.run(agy.payload("SessionStart.json"))
    assert not agy.turn_file().exists()
    env = agy.env()
    env.pop("PLUGIN_DATA")
    proc = subprocess.run(
        ["sh", "-c", "exec python3 lib/hook.py"],
        cwd=agy.plugin,
        env=env,
        input=json.dumps(agy.payload("PreInvocation_prompt.json")),
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0 and proc.stdout == ""
    assert not agy.turn_file().exists()


def test_a_prompt_typed_while_the_model_worked_is_not_waited_behind(agy: AgyHome, stub: Stub) -> None:
    """agy holds a prompt typed while the model was working behind the Stop hook, so a hook that waited would
    stall it for up to an hour. A line of this conversation in history.jsonl, after the turn began, is such a
    prompt: the Stop is reported plain. Fails if the script holds the turn."""
    write_turn(agy)
    agy.type_prompt("one more thing", timestamp=LATER_MS)
    assert waits(agy, stub) is False


def test_a_prompt_agy_already_sent_mid_turn_does_not_stop_the_wait(agy: AgyHome, stub: Stub) -> None:
    """Alt+M sends the queued prompts into the running turn, as a file in ``messages/`` from ``user``: the
    model has them, nothing is queued, and the hook waits. A file from before the prompt, or from a subagent,
    does not say so. Fails if a steered prompt is taken as a queued one, or another file as a sent one."""
    write_turn(agy)
    agy.type_prompt("steer", timestamp=LATER_MS)
    sent = agy.sent_message()
    os.utime(sent, (3000, 3000))  # 3 000 s, after the turn's 1 000 s
    assert waits(agy, stub) is True
    os.utime(sent, (500, 500))  # from before the turn began
    os.utime(agy.sent_message(name="report.json", sender=SUB), (3000, 3000))
    assert waits(agy, stub) is False


@pytest.mark.parametrize(
    "case",
    ["before", "slash", "other conversation", "partial line", "no time file", "bad time", "no history"],
)
def test_what_is_not_a_queued_prompt_leaves_the_stop_held(agy: AgyHome, stub: Stub, case: str) -> None:
    """A prompt from before the turn began, a slash command (it runs at once), another conversation's prompt,
    a line not yet complete, a turn with no time file or an unreadable one, and no history at all: none is a
    queued prompt, and the Stop is held. Fails if any of them makes the hook give up listening."""
    if case == "no time file":
        agy.type_prompt("later", timestamp=LATER_MS)
    elif case == "bad time":
        for bad in ("garbage", "[1]", '{"t": "x"}', '{"t": true}', '{"t": null}', ""):
            agy.turn_file().parent.mkdir(parents=True, exist_ok=True)
            agy.turn_file().write_text(bad)
            agy.type_prompt("later", timestamp=LATER_MS)
            assert waits(agy, stub) is True, bad
        return
    elif case != "no history":
        write_turn(agy)
        if case == "before":
            agy.type_prompt("earlier", timestamp=BEGAN_MS - 1)
        elif case == "slash":
            agy.type_prompt("/help", timestamp=LATER_MS)
        elif case == "other conversation":
            agy.type_prompt("elsewhere", sid=SUB, timestamp=LATER_MS)
        elif case == "partial line":
            agy.append_raw(json.dumps({"conversationId": SID, "display": "half", "timestamp": LATER_MS}))
    elif case == "no history":
        write_turn(agy)
    assert waits(agy, stub) is True


def test_a_message_waiting_when_the_turn_ends_is_not_waited_behind(agy: AgyHome, stub: Stub) -> None:
    """A marker already in ``messages/undelivered/`` (Alt+M, a subagent's report) is sent by agy the moment
    the hook ends, so the Stop is reported plain. Fails if the hook holds the turn for it."""
    agy.leave_message()
    assert waits(agy, stub) is False


# --------------------------------------------------------------------------------- stepping aside, waiting
def held(agy: AgyHome, stub: Stub, p: dict[str, Any] | None = None) -> subprocess.Popen[str]:
    """A Stop hook held at the stub, started as agy starts it, once the stub has its request."""
    stub.hold = True
    proc = agy.popen(p or agy.payload("Stop.json"), **FAST)
    wait_for(lambda: stub.count() == 1, 20, what="the held Stop")
    assert "wait_s" in stub.bodies()[0]
    return proc


def ended_with_nothing(proc: subprocess.Popen[str]) -> None:
    out, err = proc.communicate(timeout=20)
    assert (proc.returncode, out) == (0, ""), err


def test_a_held_stop_ends_at_once_when_a_message_is_left_for_the_conversation(
    agy: AgyHome, stub: Stub
) -> None:
    """A marker in the conversation's ``undelivered/`` folder (Alt+M, a subagent's report): agy sends it when
    the hook ends, so the hook ends within a look, with nothing printed. Fails if it goes on waiting."""
    proc = held(agy, stub)
    agy.leave_message()
    ended_with_nothing(proc)


def test_a_held_stop_ends_at_once_when_its_person_types_and_not_for_other_lines(
    agy: AgyHome, stub: Stub
) -> None:
    """A new complete line of this conversation in ``history.jsonl`` whose ``display`` is not a slash command
    is its person's prompt: the hook ends at once with nothing printed and agy sends it. Lines before the wait
    began, another conversation's, a slash command and a half-written line do not end it (the last one only
    once it is complete). Fails if the hook keeps the prompt waiting behind it, or ends for what is not
    one."""
    agy.type_prompt("typed before the wait", timestamp=LATER_MS)
    proc = held(agy, stub)
    agy.append_raw("y" * 300_000 + "\n")  # and a long line of anything is passed over
    agy.type_prompt("elsewhere", sid=SUB)
    agy.type_prompt("/compact")
    half = json.dumps({"conversationId": SID, "display": "now", "timestamp": LATER_MS})
    agy.append_raw(half[:20])
    agy.append_raw(half[20:] + "\n")
    ended_with_nothing(proc)


def test_a_held_stop_ends_when_agy_is_gone(agy: AgyHome, stub: Stub) -> None:
    """Quitting agy, or agy dropping the hook (Esc), leaves the hook with another parent: it ends at once, so
    the broker sees the request close and ends the park, and no message is handed to nobody. Fails if the hook
    outlives agy."""
    stub.hold = True
    code = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen(['sh', '-c', sys.argv[1]], cwd=sys.argv[2], stdin=subprocess.PIPE)\n"
        "p.stdin.write(sys.argv[3].encode()); p.stdin.close()\n"
        "print(p.pid, flush=True)\n"
        "time.sleep(600)\n"
    )
    from fakes.antigravity_agent import COMMAND

    helper = subprocess.Popen(
        [sys.executable, "-c", code, COMMAND, str(agy.plugin), json.dumps(agy.payload("Stop.json"))],
        env=agy.env(**FAST),
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert helper.stdout is not None
        pid = int(helper.stdout.readline())
        wait_for(lambda: stub.count() == 1, 20, what="the held Stop")
        assert alive(pid)
        helper.send_signal(signal.SIGKILL)
        wait_for(lambda: not alive(pid), 20, what="the hook to end with agy")
    finally:
        helper.kill()
        helper.wait()
        try:
            os.kill(pid, signal.SIGKILL)
        except (OSError, UnboundLocalError):
            pass


def test_a_held_stop_with_nothing_to_step_aside_for_answers_when_a_message_comes(
    agy: AgyHome, stub: Stub
) -> None:
    """With none of the three reasons, the hook waits for the broker and prints its answer, so stepping aside
    is not a way to lose a wake. (Which lines of history.jsonl count is
    ``test_antigravity_hook_history.py``'s.) Fails if the watch ends a hook it has no reason to."""
    stub.hold = True
    stub.replies = [(CONTINUE, None)]
    proc = agy.popen(agy.payload("Stop.json"), **FAST)
    wait_for(lambda: stub.count() == 1, 20, what="the held Stop")
    stub.release.set()
    out, err = proc.communicate(timeout=20)
    assert proc.returncode == 0, err
    assert json.loads(out) == CONTINUE


def test_a_redirect_is_a_failure_and_the_token_never_follows_it(agy: AgyHome, stub: Stub) -> None:
    """The address the person entered is the only one the token goes to: a 3xx answer is not followed (the
    request would carry the token to wherever it points), at a report and at a held Stop. Fails if the script
    follows a redirect."""
    elsewhere = Stub()
    try:
        stub.redirect = elsewhere.url
        assert agy.run(agy.payload("SessionStart.json")) == ""
        assert agy.run(agy.payload("PreInvocation_prompt.json")) == ""
        assert agy.run(agy.payload("Stop.json", executionNum=10)) == ""
        assert stub.count() == 3 and elsewhere.count() == 0
    finally:
        elsewhere.close()
