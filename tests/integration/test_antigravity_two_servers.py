"""One Antigravity CLI conversation on two switchboards (#1252, DESIGN.md §49.20): the plugin's hook script
with the person's own MCP entry ``switchboard-2`` beside the plugin's.

The first half runs the script as agy runs it against two stubs that record what they are sent
(``tests/fakes/antigravity_agent.py``): what makes a second server and what doesn't, which server hears what,
and what is printed. The second half is two real brokers with a room of the same name on each. Nothing sleeps
to mean "by now": a test waits for a stub or a broker to hold the request, or for the script to end."""

from __future__ import annotations

import importlib.util
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import tmp_homes
from conftest import InProcBroker, make_tmp_home
from fakes.antigravity_agent import PLUGIN, SECOND, SERVER, SID, AgyHome, Stub
from fakes.waiting import wait_for
from test_agents_http import make_token
from test_agents_http_antigravity import TOKEN, Agy, Held, parked, row
from test_antigravity_hook_script import CONTEXT, CONTINUE, FAST

TOKEN_1, TOKEN_2 = "sbat_" + "a" * 43, "sbat_" + "b" * 43
FIRST_SAYS, SECOND_SAYS = f"[switchboard server: {SERVER}]\n", f"[switchboard server: {SECOND}]\n"


@pytest.fixture
def stubs() -> Iterator[tuple[Stub, Stub]]:
    a, b = Stub(), Stub()
    yield a, b
    a.close()
    b.close()


@pytest.fixture
def agy(tmp_path: Path, stubs: tuple[Stub, Stub]) -> AgyHome:
    """agy with the plugin on the first stub and the person's ``switchboard-2`` on the second."""
    home = AgyHome(tmp_path / "home", stubs[0].url, TOKEN_1)
    home.add_second(stubs[1].url, TOKEN_2)
    return home


def context(text: str) -> dict[str, Any]:
    return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}


def sent(stub: Stub) -> list[tuple[str, int | None]]:
    """The events a stub was sent, each with its ``invocation_num``; and forget them."""
    got = [(b["event"], b.get("invocation_num")) for b in stub.bodies()]
    stub.requests.clear()
    return got


def tool_call(home: AgyHome, name: str, args: dict[str, Any]) -> dict[str, Any]:
    p = home.payload("PostToolUse_mcp.json", result="yk:b7.0a1b2c3d")
    p["toolCall"] = {**p["toolCall"], "name": name, "args": args}
    return p


# ------------------------------------------------------------------------------- what is a second server
@pytest.mark.parametrize(
    "case",
    [
        "no file",
        "an empty file",
        "not an object",
        "too large",
        "another entry",
        "turned off",
        "an odd disabled",
        "no address",
        "two addresses",
        "an address that is not /mcp",
        "a placeholder in the address",
        "an address that does not parse",
        "plain http to another machine",
        "no header",
        "another scheme",
        "a placeholder for the token",
        "two headers",
        "a header that is not text",
        "the first server's address",
    ],
)
def test_anything_but_a_usable_second_entry_changes_nothing_for_the_first_server(
    agy: AgyHome, stubs: tuple[Stub, Stub], case: str
) -> None:
    """With no ``switchboard-2`` entry, or one that is off or odd, the second server hears nothing, the first
    hears exactly what it did before #1252, and its text is printed as it came, with no server's name in
    front. Fails if a person with one switchboard sees any difference, or a token goes to an address that
    isn't a switchboard's over https."""
    a, b = stubs
    path = agy.config_dir / "mcp_config.json"
    auth = {"Authorization": f"Bearer {TOKEN_2}"}
    if case == "no file":
        path.unlink()
    elif case == "an empty file":  # as agy itself leaves it
        path.write_text("")
    elif case == "not an object":
        path.write_text(json.dumps({"mcpServers": [SECOND]}))
    elif case == "too large":
        path.write_text(path.read_text() + " " * 300_000)
    elif case == "another entry":
        path.write_text(path.read_text().replace(SECOND, "switchboard-3"))
    else:
        agy.add_second(
            a.url if case == "the first server's address" else b.url,
            TOKEN_2,
            **{
                "turned off": {"disabled": True},
                "an odd disabled": {"disabled": "no"},
                "no address": {"serverUrl": None},
                "two addresses": {"url": f"{b.url}/mcp"},
                "an address that is not /mcp": {"serverUrl": b.url},
                "a placeholder in the address": {"serverUrl": "https://${SECOND_HOST}/mcp"},
                "an address that does not parse": {"serverUrl": "https://[sb/mcp"},
                "plain http to another machine": {"serverUrl": "http://sb.example.com/mcp"},
                "no header": {"headers": None},
                "another scheme": {"headers": {"Authorization": f"Basic {TOKEN_2}"}},
                "a placeholder for the token": {"headers": {"Authorization": "Bearer ${SECOND_TOKEN}"}},
                "two headers": {"headers": {**auth, "authorization": f"Bearer {TOKEN_2}"}},
                "a header that is not text": {"headers": {"Authorization": [f"Bearer {TOKEN_2}"]}},
                "the first server's address": {},
            }[case],
        )
    a.replies = [(CONTEXT, None)]
    printed = json.loads(agy.run(agy.payload("PreInvocation_prompt.json")))
    assert printed == context("[switchboard] hello")
    a.replies = [(CONTINUE, None)]
    printed = json.loads(agy.run(agy.payload("Stop.json")))
    assert printed == {"decision": "continue", "reason": CONTINUE["reason"]}
    assert sent(a) == [("PreInvocation", 0), ("Stop", None)]
    assert b.count() == 0


def test_a_projects_own_mcp_file_names_no_second_server(agy: AgyHome, stubs: tuple[Stub, Stub]) -> None:
    """Only the person's own file is read: an entry of the same name in the plugin's folder (the script's
    working directory) or in a project's ``.agents`` there is not one. Fails if a repository can choose where
    a session's status is reported."""
    text = (agy.config_dir / "mcp_config.json").read_text()
    (agy.config_dir / "mcp_config.json").unlink()
    (agy.plugin / ".agents").mkdir()
    (agy.plugin / ".agents" / "mcp_config.json").write_text(text)
    agy.run(agy.payload("SessionStart.json"))
    assert (stubs[0].count(), stubs[1].count()) == (1, 0)


# --------------------------------------------------------------------------------------- who hears what
def test_each_server_hears_each_event_with_its_own_token(agy: AgyHome, stubs: tuple[Stub, Stub]) -> None:
    """A session's start, its model calls and a Stop that isn't held go to both, the same report to each, with
    the token of that server and never the other's. Fails if a server misses one (Members there would show the
    wrong status) or is handed the other's token."""
    for name, changes in (
        ("SessionStart.json", {}),
        ("PreInvocation_prompt.json", {}),
        ("PreInvocation_after_tool.json", {}),
        ("Stop.json", {"executionNum": 10}),
    ):
        assert agy.run(agy.payload(name, **changes)) == ""
    for stub, token, other in ((stubs[0], TOKEN_1, TOKEN_2), (stubs[1], TOKEN_2, TOKEN_1)):
        assert {r["path"] for r in stub.requests} == {"/mcp/event"}
        assert {r["headers"]["Authorization"] for r in stub.requests} == {f"Bearer {token}"}
        assert other not in json.dumps(stub.requests)
    assert stubs[0].bodies() == stubs[1].bodies() and stubs[0].count() == 4
    assert not any("wait_s" in b for b in stubs[1].bodies())


@pytest.mark.parametrize(
    ("name", "args", "to", "tool"),
    [
        ("call_mcp_tool", {"ServerName": SERVER, "ToolName": "say"}, 0, "say"),
        ("call_mcp_tool", {"ServerName": SECOND, "ToolName": "say"}, 1, "say"),
        ("mcp_switchboard_switchboard_read", {}, 0, "read"),
        ("mcp_switchboard-2_read", {}, 1, "read"),
        ("mcp_switchboard_2_read", {}, 1, "read"),
        ("call_mcp_tool", {"ServerName": "github", "ToolName": "say"}, None, None),
        ("call_mcp_tool", {"ServerName": [SECOND], "ToolName": "say"}, None, None),
        ("run_command", {}, None, None),
    ],
)
def test_a_switchboard_tool_is_reported_to_its_own_server_only(
    agy: AgyHome, stubs: tuple[Stub, Stub], name: str, args: dict[str, Any], to: int | None, tool: str | None
) -> None:
    """A tool's report confirms what that server's answer gave the model, so it goes to the server whose tool
    it was, and any other tool to neither. Fails if one server learns what was done on the other, or a read
    isn't confirmed where it was made."""
    assert agy.run(tool_call(agy, name, args)) == ""
    got = [[(b["event"], b["tool_name"], b["tool_response"]) for b in s.bodies()] for s in stubs]
    want: list[list[Any]] = [[], []]
    if to is not None:
        want[to] = [("PostToolUse", tool, "yk:b7.0a1b2c3d")]
    assert got == want


def test_a_second_servers_tool_is_not_reported_when_it_is_no_server(
    agy: AgyHome, stubs: tuple[Stub, Stub]
) -> None:
    """The entry was turned off in the middle of a session: a tool of it goes nowhere, least of all to the
    first server. Fails if the first server is told of a tool of another."""
    agy.add_second(stubs[1].url, disabled=True)
    agy.run(tool_call(agy, "call_mcp_tool", {"ServerName": SECOND, "ToolName": "say"}))
    assert (stubs[0].count(), stubs[1].count()) == (0, 0)


# ------------------------------------------------------------------------------------- what is printed
def test_a_model_call_prints_what_both_answered_as_one_system_message(
    agy: AgyHome, stubs: tuple[Stub, Stub]
) -> None:
    """Both servers have something for a busy session: agy reads one system message with both texts, the
    first server's first, each under the name of its server, which is also the name its tools are called by.
    One with nothing, or with an answer of any other shape, adds nothing. Fails if a text is lost, comes
    without its server's name, or a shape that could decide something is printed."""
    a, b = stubs
    a.replies, b.replies = [(context("one"), None)], [(context("two"), None)]
    printed = json.loads(agy.run(agy.payload("PreInvocation_after_tool.json")))
    assert printed == context(f"{FIRST_SAYS}one\n\n{SECOND_SAYS}two")
    b.replies = [(context("two"), None)]
    printed = json.loads(agy.run(agy.payload("PreInvocation_after_tool.json")))
    assert printed == context(f"{SECOND_SAYS}two")
    for bad in ({"decision": "allow"}, {**context("x"), "permissionOverrides": {}}, CONTINUE, [], None):
        a.replies, b.replies = [(context("one"), None)], [(bad, None)]
        printed = json.loads(agy.run(agy.payload("PreInvocation_after_tool.json")))
        assert printed == context(f"{FIRST_SAYS}one"), bad


@pytest.mark.parametrize("winner", [0, 1])
def test_the_first_message_ends_the_wait_and_the_other_server_is_told_a_turn_began(
    agy: AgyHome, stubs: tuple[Stub, Stub], winner: int
) -> None:
    """A Stop waits on both servers at once. A message from either ends it, under that server's name, though
    the other is still holding its request. The turn it starts goes on counting for the server that started
    it; to the other its next report says that a turn began (``invocation_num`` 0), once. Fails if only one
    server can wake the session, the hook waits for the slow one, or the other server takes this turn as the
    proof that its own follow-up ran."""
    woke, other = stubs[winner], stubs[1 - winner]
    woke.hold = other.hold = True
    woke.replies = [(CONTINUE, None)]
    proc = agy.popen(agy.payload("Stop.json"), **FAST)
    wait_for(lambda: woke.count() == 1 and other.count() == 1, 20, what="both held Stops")
    woke.release.set()
    out, err = proc.communicate(timeout=20)
    assert proc.returncode == 0, err
    name = (FIRST_SAYS, SECOND_SAYS)[winner]
    assert json.loads(out) == {"decision": "continue", "reason": name + CONTINUE["reason"]}
    assert sent(woke) == sent(other) == [("Stop", None)]
    agy.run(agy.payload("PreInvocation_continuation.json"))
    assert (sent(woke), sent(other)) == ([("PreInvocation", 1)], [("PreInvocation", 0)])
    agy.run(agy.payload("PreInvocation_continuation.json", invocationNum=2))
    assert sent(woke) == sent(other) == [("PreInvocation", 2)]


@pytest.mark.parametrize(
    ("first", "n"), [("PreInvocation_continuation.json", 1), ("PreInvocation_prompt.json", 0)]
)
def test_a_server_that_missed_the_turns_start_is_told_until_it_answers(
    agy: AgyHome, stubs: tuple[Stub, Stub], first: str, n: int
) -> None:
    """The first server woke the session (or its person typed just then), and the second can't be reached at
    the turn's first model call. A tool of its own is not reported to it, and it is told at the next model
    call that a turn began. Any other report would confirm a follow-up it may have sent, which never ran: its
    message would be lost. Fails if the start is told once and forgotten."""
    a, b = stubs
    a.replies = [(CONTINUE, None)]
    b.hold = True
    json.loads(agy.run(agy.payload("Stop.json")))
    sent(a), sent(b)
    b.redirect = "http://127.0.0.1:9/"  # any answer but a 200 is a report that wasn't taken
    agy.run(agy.payload(first))
    agy.run(tool_call(agy, "call_mcp_tool", {"ServerName": SECOND, "ToolName": "read"}))
    assert sent(b) == [("PreInvocation", 0)]
    b.redirect = None
    b.replies = [(context("taken back, and here it is"), None)]
    printed = json.loads(agy.run(agy.payload("PreInvocation_continuation.json", invocationNum=2)))
    assert printed == context(f"{SECOND_SAYS}taken back, and here it is")
    agy.run(tool_call(agy, "call_mcp_tool", {"ServerName": SECOND, "ToolName": "read"}))
    agy.run(agy.payload("PreInvocation_continuation.json", invocationNum=3))
    assert sent(b) == [("PreInvocation", 0), ("PostToolUse", None), ("PreInvocation", 3)]
    assert sent(a) == [("PreInvocation", i) for i in (n, 2, 3)]


def test_one_servers_end_does_not_end_the_wait_on_the_other(agy: AgyHome, stubs: tuple[Stub, Stub]) -> None:
    """A server that ends its wait with no message (the session is in no room there, or the room is paused) is
    out of it, and the other is still waited on. Fails if joining a room on one server only makes the session
    deaf there."""
    a, b = stubs
    a.replies, b.replies = [({}, "ended")], [(CONTINUE, None)]
    b.hold = True
    proc = agy.popen(agy.payload("Stop.json"), **FAST)
    wait_for(lambda: a.count() == 1 and b.count() == 1, 20, what="both Stops")
    b.release.set()
    out, err = proc.communicate(timeout=20)
    assert proc.returncode == 0, err
    assert json.loads(out)["reason"] == SECOND_SAYS + CONTINUE["reason"]


def test_a_prompt_its_person_types_ends_the_wait_on_both(agy: AgyHome, stubs: tuple[Stub, Stub]) -> None:
    """The hook steps aside for its person as it does with one server: the process ends, and both requests
    with it. Fails if the wait on either outlives the prompt."""
    a, b = stubs
    a.hold = b.hold = True
    proc = agy.popen(agy.payload("Stop.json"), **FAST)
    wait_for(lambda: a.count() == 1 and b.count() == 1, 20, what="both held Stops")
    agy.type_prompt("do this instead")
    out, err = proc.communicate(timeout=20)
    assert (proc.returncode, out) == (0, ""), err


def test_without_a_place_to_keep_who_woke_it_only_the_first_server_is_waited_on(
    agy: AgyHome, stubs: tuple[Stub, Stub]
) -> None:
    """With no ``PLUGIN_DATA`` the script can't remember which server started a turn, and a message the other
    sent at that moment could be lost. So it waits on the first alone, and the second hears that the session
    is idle and not listening, so its messages wait there. The first one's message still says where it came
    from: agy has the tools of both. Fails if it waits on both all the same, or the name is left out."""
    a, b = stubs
    a.replies = [(CONTINUE, None)]
    printed = json.loads(agy.run(agy.payload("Stop.json"), PLUGIN_DATA=""))
    assert printed == {"decision": "continue", "reason": FIRST_SAYS + CONTINUE["reason"]}
    assert ["wait_s" in x for x in a.bodies()] == [True]
    assert ["wait_s" in x for x in b.bodies()] == [False]


def test_a_server_that_hangs_does_not_take_the_others_answer_with_it() -> None:
    """The reports to two servers are waited for together, for less than the 5 s agy gives the hook: what came
    is used, and the one that hangs is left. A failure of one ends its part. Fails if the wait lasts as long
    as the slow one, past which agy kills the hook and the other server's message is lost."""
    spec = importlib.util.spec_from_file_location(
        "antigravity_hook_two_under_test", PLUGIN / "lib" / "hook.py"
    )
    assert spec is not None and spec.loader is not None
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    assert hook.REPORT_TIMEOUT < hook.REPORTS_S < 5  # hooks.json's timeout for these events
    hangs = threading.Event()

    def ask(name: str) -> str | None:
        if name == "hangs":
            hangs.wait(60)
        return name

    try:
        assert list(hook.each(["hangs", "answers"], ask, 0.5)) == [("answers", "answers")]
    finally:
        hangs.set()


def test_what_one_server_said_survives_a_hook_that_was_ended_while_it_waited_for_the_other(
    agy: AgyHome, stubs: tuple[Stub, Stub]
) -> None:
    """The first server has a message for a working session, and counts it as read once it has answered. The
    second hangs, and the person presses Esc: agy kills the hook before it printed. The next model call gets
    the message, once, and the second still hears that a turn began, which it was owed. Fails if either is
    gone with the hook (the review of #1253)."""
    a, b = stubs
    a.replies = [(CONTEXT, None)]
    b.hangs = True
    text = FIRST_SAYS + CONTEXT["injectSteps"][0]["systemMessage"]["systemMessage"]
    agy.turn_file().parent.mkdir(parents=True, exist_ok=True)
    agy.turn_file().write_text(json.dumps({"owed": [SECOND]}))
    proc = agy.popen(agy.payload("PreInvocation_continuation.json"))
    try:
        wait_for(lambda: "unprinted" in agy.turn_file().read_text(), 10, what="the script to keep the text")
    finally:
        proc.kill()  # the shell is the script itself by now (``exec``)
    out, _ = proc.communicate(timeout=10)
    assert out == ""
    b.hangs = False
    b.release.set()
    assert sent(b) == [("PreInvocation", 0)]
    assert json.loads(agy.run(agy.payload("PreInvocation_continuation.json"))) == context(text)
    assert sent(b) == [("PreInvocation", 0)]
    assert agy.run(agy.payload("PreInvocation_continuation.json")) == ""
    assert "unprinted" not in agy.turn_file().read_text()


# ------------------------------------------------------------------------------------- two real brokers
@pytest.fixture
def two(tmp_home: Path) -> Iterator[tuple[InProcBroker, InProcBroker]]:
    """Two independent brokers, each with a room named #build."""
    other = make_tmp_home()
    a, b = InProcBroker(tmp_home).start(), InProcBroker(other).start()
    try:
        for x in (a, b):
            x.call("room.create", {"name": "#build"})
        yield a, b
    finally:
        for x in (a, b):
            x.stop()
        tmp_homes.remove_home(other)


@pytest.fixture
def joined(two: tuple[InProcBroker, InProcBroker], tmp_path: Path) -> tuple[AgyHome, list[Agy], str]:
    """agy with both servers, and its conversation's tools on each, in #build there as antigravity-1; and the
    second server's token."""
    a, b = two
    one, second = make_token(a), make_token(b)
    home = AgyHome(tmp_path / "agy", a.base, one)
    home.add_second(b.base, second)
    tools = [Agy(a, one), Agy(b, second)]
    for g in tools:
        assert g.call("join", room="#build", screen_name="antigravity-1")["ok"]
    return home, tools, second


def mention(b: InProcBroker, text: str) -> None:
    b.call("human.say", {"room": "#build", "text": f"@antigravity-1 {text}"})


def batch(b: InProcBroker, text: str) -> Any:
    found = TOKEN.search(text)
    assert found is not None, text
    return b.on_loop(b.state.store.get_batch, int(found.group(1)))


def test_one_conversation_is_woken_by_a_mention_on_either_of_two_brokers(two: Any, joined: Any) -> None:
    """The session is idle in a room of the same name on two brokers. A mention on the second wakes it, then
    one on the first; each is confirmed at the model call it starts, the text says which server it came from,
    and the session is busy on both while it works. Fails if a session hears one of its switchboards only."""
    a, b = two
    home, (on_a, on_b), _ = joined
    home.run(home.payload("PreInvocation_prompt.json"))
    for n, (x, other, name, g) in enumerate(((b, a, SECOND_SAYS, on_b), (a, b, FIRST_SAYS, on_a))):
        stop = Held(home, home.payload("Stop.json" if n == 0 else "Stop_continuation.json"))
        wait_for(lambda: parked(a) and parked(b), 10, what="both brokers to hold the Stop")
        mention(x, f"wake {n}")
        reason = json.loads(stop.result())["reason"]
        assert reason.startswith(name) and f"wake {n}" in reason, reason
        wait_for(lambda o=other: not parked(o), 10, what="the other broker to see the request close")
        assert home.run(home.payload("PreInvocation_continuation.json", invocationNum=n + 1)) == ""
        assert batch(x, reason).state == "confirmed"
        assert [row(y, "antigravity-1")["status"] for y in (a, b)] == ["busy", "busy"]
        assert g.call("say", room="#build", text=f"answer {n}")["ok"]  # or its server asks again


def test_a_message_the_other_broker_sent_at_the_same_moment_is_handed_over_at_the_next_model_call(
    two: Any, joined: Any
) -> None:
    """The first broker's message wakes the session. The second answered its held Stop in the same moment, and
    counts its follow-up as sent, but the hook had ended (played here by answering that Stop to nobody). At
    the model call the first message starts, the second broker is told that a turn began: it takes the
    follow-up back and gives the same message to that call. Fails if the message is marked delivered when no
    model ever read it."""
    a, b = two
    home, _, token = joined
    home.run(home.payload("PreInvocation_prompt.json"))
    stop = Held(home, home.payload("Stop.json"))
    wait_for(lambda: parked(a) and parked(b), 10, what="both brokers to hold the Stop")
    mention(a, "from the first")
    assert "from the first" in json.loads(stop.result())["reason"]
    wait_for(lambda: not parked(b), 10, what="the second broker to see the request close")
    mention(b, "from the second")
    lost = httpx.post(
        f"{b.base}/mcp/event",
        headers={"authorization": f"Bearer {token}"},
        json={
            "harness": "antigravity",
            "event": "Stop",
            "session_id": SID,
            "reason": "NO_TOOL_CALL",
            "execution_num": 0,
            "wait_s": 10,
        },
        timeout=30,
    ).json()["reason"]
    assert "from the second" in lost
    out = json.loads(home.run(home.payload("PreInvocation_continuation.json")))
    text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert text.startswith(SECOND_SAYS) and "from the second" in text, text
    old = batch(b, lost)
    assert (old.state, old.expire_reason) == ("expired", "human_prompt")


@pytest.mark.parametrize("then", ["another model call", "the end of the turn"])
def test_a_tool_call_does_not_mark_the_other_brokers_message_read_when_its_report_was_lost(
    two: Any, joined: Any, then: str
) -> None:
    """Both brokers answered in the same moment, the first one's message woke the session, and the report that
    would tell the second broker so never reached it. The model then uses a tool of the second. That call says
    nothing about the message, which no model was given: it stays unconfirmed, and is handed over at the next
    hook that gets through. Fails if the call marks it delivered: it would be lost (the review of #1253)."""
    _, b = two
    home, (_, on_b), token = joined
    home.run(home.payload("PreInvocation_prompt.json"))
    stop = {"harness": "antigravity", "event": "Stop", "session_id": SID, "reason": "NO_TOOL_CALL"}
    mention(b, "from the second")
    lost = httpx.post(
        f"{b.base}/mcp/event",
        headers={"authorization": f"Bearer {token}"},
        json={**stop, "execution_num": 0, "wait_s": 10},
        timeout=30,
    ).json()["reason"]
    assert "from the second" in lost
    # agy goes on with the first broker's message, and the report of that model call is lost here
    assert on_b.call("who", room="#build")["ok"]
    assert batch(b, lost).state == "offered"
    report = {k: v for k, v in stop.items() if k != "reason"}
    if then == "another model call":
        report |= {"event": "PreInvocation", "invocation_num": 0}
    else:
        report |= {"reason": "NO_TOOL_CALL", "execution_num": 1, "wait_s": 10}
    again = httpx.post(
        f"{b.base}/mcp/event", headers={"authorization": f"Bearer {token}"}, json=report, timeout=30
    )
    assert "from the second" in again.text
    assert batch(b, lost).state == "expired"
