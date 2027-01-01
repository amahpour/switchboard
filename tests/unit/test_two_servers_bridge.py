"""The two-servers bridge's own functions (``plugins/codex/bin/two-servers.py``, DESIGN.md §49.19, #1178).

The process-level tests are in ``tests/integration/test_codex_two_servers.py``; these are the cases that
need a state a real run reaches only by luck (a broker down at the first ``tools/list``, a thousand failures).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

PATH = Path(__file__).resolve().parents[2] / "plugins" / "codex" / "bin" / "two-servers.py"
spec = importlib.util.spec_from_file_location("two_servers_bridge", PATH)
assert spec is not None and spec.loader is not None
ts: Any = importlib.util.module_from_spec(spec)
sys.modules["two_servers_bridge"] = ts
spec.loader.exec_module(ts)


def bridge(first: list[str] | None, second: list[str] | None) -> Any:
    """A bridge whose upstreams listed these tool names (None: that broker was down at the first list)."""
    up1 = ts.Upstream("primary", "http://127.0.0.1:1/mcp", "t1", "one")
    up2 = ts.Upstream("second", "http://127.0.0.1:2/mcp", "t2", "two")
    up1.tools = None if first is None else [{"name": n} for n in first]
    up2.tools = None if second is None else [{"name": n} for n in second]
    return ts.Bridge(up1, up2)


def test_a_backoff_after_a_thousand_failures_does_not_overflow() -> None:
    """A broker that this thread waits for and that has failed 5000 times in a row is still asked again, after
    the longest pause. Fails with OverflowError if ``2.0 ** (failures - 1)`` is computed before it is capped
    (past about 1025), and if the leg never gets to its back-off (a request is counted as a failure)."""
    br = bridge(["say"], ["say"])
    br.second.failures = 5000
    br.held[("second", "thread")] = True  # one it doesn't wait for is tried with no back-off
    woke = asyncio.Event()
    woke.set()  # the other side has woken the thread: the leg ends in its back-off, nothing sent
    assert asyncio.run(br._leg(br.second, {"session_id": "thread"}, {}, woke)) is None
    assert br.second.failures == 5000


def test_the_hook_tool_is_no_tools_call_with_either_prefix() -> None:
    """``hook`` and ``second_hook`` are never a tool of either broker, whatever either listed or didn't.
    Fails if a broker whose list is unknown lets the hidden tool through, outside the hook filters."""
    for first, second in ((["say"], ["say"]), (["say"], None), (None, ["say"]), (["say"], ["say", "hook"])):
        br = bridge(first, second)
        assert br.owner("second_hook") is None and br.owner("hook") is None
        with pytest.raises(ts.Unavailable):
            asyncio.run(br.tools_call({"name": "second_hook", "arguments": {"event": "Stop"}}))


def test_a_side_with_no_tool_list_accepts_only_the_names_the_other_listed() -> None:
    """With one broker down at the first ``tools/list``, its name is checked against the other's list, never
    accepted whatever it is. Fails if an unknown name (``second_not_a_tool``) is forwarded."""
    br = bridge(["say", "read"], None)
    assert br.owner("second_not_a_tool") is None
    found = br.owner("second_say")
    assert found is not None and found[0] is br.second and found[1] == "say"
    br = bridge(None, ["say", "read"])
    assert br.owner("not_a_tool") is None
    found = br.owner("read")
    assert found is not None and found[0] is br.primary and found[1] == "read"


def test_a_malformed_address_never_puts_itself_in_the_message() -> None:
    """A malformed address holding a password raises the bridge's own fixed message. Fails if the parse sits
    outside the try: Python 3.13's ValueError can hold the raw netloc, and ``config`` prints it."""
    for raw in (
        "https://alice:hunter2-secret@[::1/mcp",
        "https://alice:hunter2-secret@[bad]/mcp",
        "http://[x:y@h",
    ):
        with pytest.raises(ValueError) as e:
            ts.server_url(raw)
        assert "hunter2" not in str(e.value) and "alice" not in str(e.value)
        assert e.value.__cause__ is None and e.value.__suppress_context__


def test_an_mcp_error_result_reaches_codex_as_the_generic_text() -> None:
    """A tool result with ``isError`` is the MCP layer failing (the broker's own errors are ``{"ok": false}``
    results, DESIGN §5.1), so its text becomes the bridge's generic one, labelled and still an error; a
    broker's ``{"ok": false}`` answer passes as it is. Fails if the upstream's error text is copied
    through."""
    raw = "Traceback: RAW-UPSTREAM-DIAGNOSTIC at /srv/app.py"
    out = ts.labelled({"isError": True, "content": [{"type": "text", "text": raw}]}, "home")
    assert out["isError"] is True
    assert out["content"] == [
        {"type": "text", "text": "[switchboard server: home]\nswitchboard server home returned an error"}
    ]
    ok_false = '{"ok":false,"error":"you are not in #reviews","code":"not_member"}'
    out = ts.labelled({"content": [{"type": "text", "text": ok_false}]}, "home")
    assert "isError" not in out and out["content"][0]["text"].endswith(ok_false)


def test_a_stop_request_that_never_ends_is_given_up_at_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """A broker whose Stop answer never ends (an SSE stream that only sends heartbeats resets a read timeout
    forever) is given up at ``STOP_READ_S`` for the whole request, so the other broker's wake reaches Codex.
    Fails if only each read is bounded: the round never returns."""
    br = bridge(["say"], ["say"])
    monkeypatch.setattr(ts, "STOP_READ_S", 0.2)

    async def forever(up: Any, fields: Any, meta: Any, read_s: float) -> str:
        await asyncio.Event().wait()  # an answer that keeps the connection busy and never finishes
        return "{}"

    async def woke_by_one(up: Any, fields: Any, meta: Any, read_s: float) -> str:
        return '{"decision": "block", "reason": "news"}'

    async def call(up: Any, fields: Any, meta: Any, read_s: float) -> str:
        return await (woke_by_one if up is br.primary else forever)(up, fields, meta, read_s)

    monkeypatch.setattr(br, "_hook_call", call)
    parts = asyncio.run(asyncio.wait_for(br.stop_round({}, {}), 5))
    assert parts == ["[switchboard server: one]\nnews"]
    assert br.second.failures == 1


def stop_with(
    monkeypatch: pytest.MonkeyPatch, br: Any, first: str | None, second: list[str | None], pause: float = 0.0
) -> tuple[str, list[str]]:
    """A Stop against servers that answer at once: the first always ``first``, the second each of ``second``
    in turn, then its last (None: it can't be reached; ``STALLED``: it takes the request and never answers).
    ``pause`` is the longest wait between tries of a failing server. The answer, and which servers were
    asked."""
    asked: list[str] = []

    async def call(up: Any, fields: Any, meta: Any, read_s: float) -> str:
        asked.append(up.label)
        assert len(asked) < 50, "the Stop asks and asks"
        text = first if up is br.primary else second[min(asked.count("two"), len(second)) - 1]
        if text is None:
            raise ts.Unavailable("down")
        if text == STALLED:
            await asyncio.Event().wait()
        return text

    monkeypatch.setattr(br, "_hook_call", call)
    monkeypatch.setattr(ts, "BACKOFF_MAX_S", pause)
    fields = {"event": "Stop", "session_id": "thread", "wait_s": "86390"}
    return asyncio.run(asyncio.wait_for(br.stop(fields, {}), 10)), asked


STALLED = "stalled"
NEWS = '{"decision": "block", "reason": "news"}'
RESTARTING = "Error executing tool hook: switchboard is restarting; try again in a minute"


@pytest.mark.parametrize("trouble", [None, STALLED])
def test_a_server_that_is_away_does_not_keep_a_thread_it_never_held(
    monkeypatch: pytest.MonkeyPatch, trouble: str | None
) -> None:
    """The first server has nothing for the thread, and the second never answered for it: it can't be reached
    (a home server, from elsewhere), or it takes the request and says nothing. The turn ends after a few
    tries. Fails if such a server counts as a room to wait for: every thread, one that never used switchboard
    included, would look busy for a day."""
    monkeypatch.setattr(ts, "STOP_READ_S", 0.05)
    br = bridge(["say"], ["say"])
    out, asked = stop_with(monkeypatch, br, "{}", [trouble])
    assert out == "{}" and asked.count("two") == ts.UNKNOWN_TRIES
    # it has been away for long: the next turn asks it once more and ends, with no pause first
    br.second.failures = 50
    out, asked = stop_with(monkeypatch, br, "{}", [trouble], pause=3600.0)
    assert out == "{}" and asked.count("two") == 1


@pytest.mark.parametrize("trouble", [None, STALLED, RESTARTING])
def test_a_quick_empty_answer_then_a_failure_uses_up_a_try(
    monkeypatch: pytest.MonkeyPatch, trouble: str | None
) -> None:
    """A server that never held the thread answers quickly with nothing, and fails when it is asked again to
    be sure, every time. The turn ends after the same few tries as for a server that only fails. Fails if the
    first answer, which decides nothing, starts the count of tries over: the thread would look busy for a
    day."""
    monkeypatch.setattr(ts, "STOP_READ_S", 0.05)
    out, asked = stop_with(monkeypatch, bridge(["say"], ["say"]), "{}", ["{}", trouble] * 20)
    assert out == "{}" and asked.count("two") == 2 * ts.UNKNOWN_TRIES


@pytest.mark.parametrize("trouble", [None, RESTARTING, '{"decision": "approve"}'])
def test_a_server_the_thread_waits_on_is_waited_for_through_its_failures(
    monkeypatch: pytest.MonkeyPatch, trouble: str | None
) -> None:
    """The second server held this thread before, and now can't be reached, says it is restarting, or answers
    in a shape the bridge doesn't know, more often than an unknown server gets tries. None of those says "in
    no room", so its later message still wakes the thread. Fails if anything but an empty answer ends the
    wait."""
    br = bridge(["say"], ["say"])
    br.held[("second", "thread")] = True
    out, _ = stop_with(monkeypatch, br, "{}", [trouble] * (ts.UNKNOWN_TRIES + 2) + [NEWS])
    assert json.loads(out)["reason"] == "[switchboard server: two]\nnews"


def test_a_join_counts_before_the_first_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A thread that joined in this turn is waited for on that server even when its first Stop finds it down.
    Fails if only an earlier Stop can say that the thread is in a room there."""
    br = bridge(["join"], ["join"])

    async def ok(method: str, params: Any, read_s: float) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": '{"ok":true}'}]}

    monkeypatch.setattr(br.second, "request", ok)
    call = {"name": "second_join", "arguments": {}, "_meta": {"threadId": "thread"}}
    asyncio.run(br.tools_call(call))
    out, _ = stop_with(monkeypatch, br, "{}", [None] * (ts.UNKNOWN_TRIES + 2) + [NEWS])
    assert "news" in out


@pytest.mark.parametrize(
    "refusal",
    [
        {"content": [{"type": "text", "text": '{"ok":false,"error":"no such room","code":"not_found"}'}]},
        {"content": [{"type": "text", "text": '{"ok":true}'}], "isError": True},
        {"content": [{"type": "text", "text": "Error executing tool join"}]},
    ],
)
def test_a_refused_join_is_no_room_to_wait_for(
    monkeypatch: pytest.MonkeyPatch, refusal: dict[str, Any]
) -> None:
    """A join the server refused, or that failed, doesn't make the bridge wait for that server when it then
    goes down. Fails if any answer to a join counts as one: the thread would look busy for a day."""
    br = bridge(["join"], ["join"])

    async def refused(method: str, params: Any, read_s: float) -> dict[str, Any]:
        return refusal

    monkeypatch.setattr(br.second, "request", refused)
    asyncio.run(br.tools_call({"name": "second_join", "arguments": {}, "_meta": {"threadId": "thread"}}))
    out, asked = stop_with(monkeypatch, br, "{}", [None])
    assert out == "{}" and asked.count("two") == ts.UNKNOWN_TRIES


def test_one_quick_empty_answer_does_not_end_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A broker ends a held Stop at once, with the same empty answer as for "in no room", when another hook of
    the session arrives. The bridge asks that server again before it believes it, and the later message wakes
    the thread. Fails if one quick empty answer means "in no room": the thread would sleep through it."""
    out, asked = stop_with(monkeypatch, bridge(["say"], ["say"]), "{}", ["{}", NEWS])
    assert json.loads(out)["reason"] == "[switchboard server: two]\nnews"
    assert asked.count("two") == 2


@pytest.fixture
def desktop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str, str, dt.datetime]:
    """Use recorded inputs, with the UTC date pinned across midnight regardless of local time."""
    fixture = Path(__file__).parents[1] / "fixtures/payloads/codex/desktop-steer.txt"
    record = json.loads(fixture.read_text())
    line = record["log"]
    sid = record["stop"]["session_id"]
    assert f" conversationId={sid} " in line
    stamp = dt.datetime.fromisoformat(line.split()[0])
    start = stamp - dt.timedelta(milliseconds=1)
    now = (stamp + dt.timedelta(days=1)).replace(hour=0, minute=0)
    clock = SimpleNamespace(now=lambda zone: now.astimezone(zone))
    monkeypatch.setattr(
        ts, "dt", SimpleNamespace(datetime=clock, timezone=dt.timezone, timedelta=dt.timedelta)
    )
    # Freeze only the bridge module's clock. asyncio and pytest keep their real clocks.
    monkeypatch.setattr(ts, "time", SimpleNamespace(monotonic=lambda: 0.0))
    folder = tmp_path / stamp.strftime("%Y/%m/%d")
    folder.mkdir(parents=True)
    return folder / "codex-desktop-test.log", sid, line, start


def test_desktop_steer_is_local_and_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, desktop: Any
) -> None:
    """Only a fresh, successful steer of this exact thread may release Stop (#1186)."""
    log, sid, line, start = desktop
    for bad in (
        line.replace(sid, sid[:-1] + "2"),
        line.replace("null", "500"),
        line.replace("steer", "start"),
        start.isoformat(timespec="milliseconds")[:23] + line[23:],
        line.rstrip(),
        "untrusted text " + line,
    ):
        log.write_text(bad)
        assert not ts.desktop_steered((tmp_path,), sid, start, {})
    seen: dict[Path, tuple[int, int]] = {}
    log.write_text(line.replace("steer", "start"))
    assert not ts.desktop_steered((tmp_path,), sid, start, seen)
    with log.open("a") as stream:
        stream.write(line)
    assert ts.desktop_steered((tmp_path,), sid, start, seen)
    assert not ts.desktop_steered((tmp_path,), "", start, {})
    assert not ts.desktop_steered((tmp_path / "missing",), sid, start, {})
    monkeypatch.delenv("SWITCHBOARD_WINDOWS_STEER", raising=False)
    assert ts.desktop_logs() == ()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("SWITCHBOARD_WINDOWS_STEER", "1")
    assert bool(ts.desktop_logs()) == (sys.platform == "win32")


@pytest.mark.parametrize(
    "layout", ["Packages/OpenAI.Codex_2p2nqsd0c76g0/LocalCache/Local/Codex/Logs", "Codex/Logs"]
)
def test_a_steer_is_found_in_either_desktop_log_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, desktop: Any, layout: str
) -> None:
    """Codex Desktop keeps its logs in the app's package folder on some installs and in LocalAppData's own
    Codex folder on others. Fails if the bridge looks in only one, as it did in 1.31.0 (#1186's report)."""
    log, sid, line, start = desktop
    local = tmp_path / "local"
    moved = local / layout / log.parent.relative_to(tmp_path)
    moved.mkdir(parents=True)
    (moved / log.name).write_text(line)
    monkeypatch.setattr(ts, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("SWITCHBOARD_WINDOWS_STEER", "1")
    assert ts.desktop_steered(ts.desktop_logs(), sid, start, {})


@pytest.mark.parametrize("parts", [[], ["room delivery"]])
def test_steer_drains_both_and_preserves_room_reply(
    monkeypatch: pytest.MonkeyPatch, parts: list[str]
) -> None:
    """A pending steer releases a quiet round, without swallowing a simultaneous room wake."""
    br = bridge(["say"], ["say"])
    calls: list[tuple[Any, ...]] = []

    async def one_round(*args: Any) -> list[str]:
        calls.append(args)
        assert len(calls) == 1
        return parts

    monkeypatch.setattr(ts, "desktop_logs", lambda: (Path("."),))
    monkeypatch.setattr(ts, "desktop_steered", lambda *_: True)
    monkeypatch.setattr(br, "stop_round", one_round)
    result = asyncio.run(br.stop({"session_id": "thread", "wait_s": "86390"}, {}))
    assert len(calls) == 1
    assert result == ('{"decision": "block", "reason": "room delivery"}' if parts else "{}")


def test_steer_scan_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, desktop: Any) -> None:
    """A scan that reaches its deadline leaves the log eligible for the next quiet round."""
    log, sid, line, start = desktop
    log.write_text(line)
    seen: dict[Path, tuple[int, int]] = {}
    # Start at zero, then reach the deadline during discovery without sleeping.
    ticks = iter((0.0, ts.SCAN_SECONDS))
    with monkeypatch.context() as patch:
        patch.setattr(ts.time, "monotonic", lambda: next(ticks, ts.SCAN_SECONDS))
        assert not ts.desktop_steered((tmp_path,), sid, start, seen)
    assert not seen
    assert ts.desktop_steered((tmp_path,), sid, start, seen)


def test_steer_scan_limits_and_busy_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, desktop: Any
) -> None:
    """Look past the old 256 KiB cutoff while respecting a shared file and byte budget."""
    log, sid, line, start = desktop
    log.write_bytes(line.encode() + b"noise".ljust(300000, b"x"))
    assert ts.desktop_steered((tmp_path,), sid, start, {})
    other = log.with_name("codex-desktop-new.log")
    other.write_bytes(b"x" * 65536)
    stamp = log.stat().st_mtime + 10
    os.utime(other, (stamp, stamp))
    monkeypatch.setattr(ts, "SCAN_FILES", 1)
    assert not ts.desktop_steered((tmp_path,), sid, start, {})
    monkeypatch.setattr(ts, "SCAN_FILES", 2)
    monkeypatch.setattr(ts, "SCAN_BYTES", 350000)
    assert not ts.desktop_steered((tmp_path,), sid, start, {})
    monkeypatch.setattr(ts, "SCAN_BYTES", 400000)
    assert ts.desktop_steered((tmp_path,), sid, start, {})
    monkeypatch.setattr(ts, "SCAN_ENTRIES_PER_DAY", 0)
    assert not ts.desktop_steered((tmp_path,), sid, start, {})


def test_no_redirects_or_special_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, desktop: Any) -> None:
    """Refuse a junction above the date folder and non-regular candidates before opening."""
    log, sid, line, start = desktop
    log.write_text(line)
    original = Path.lstat

    def redirected(path: Path) -> Any:
        if path == log.parents[2]:
            return SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(path)

    monkeypatch.setattr(Path, "lstat", redirected)
    assert not ts.desktop_steered((tmp_path,), sid, start, {})
    monkeypatch.setattr(Path, "lstat", original)
    log.unlink()
    log.mkdir()
    assert ts.plain_path(log, directory=False) is None
    if hasattr(os, "mkfifo"):
        log.rmdir()
        os.mkfifo(log)
        assert ts.plain_path(log, directory=False) is None


def test_blocked_scan_does_not_hold_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stalled filesystem cannot keep the next broker round from delivering a wake."""
    br = bridge(["say"], ["say"])
    rounds = iter([[], ["news"]])

    async def one_round(*args: Any) -> list[str]:
        return next(rounds)

    async def blocked(*args: Any) -> bool:
        await asyncio.Event().wait()
        return False

    monkeypatch.setattr(br, "stop_round", one_round)
    monkeypatch.setattr(ts, "desktop_logs", lambda: (Path("."),))
    monkeypatch.setattr(ts, "SCAN_SECONDS", 0.02)
    monkeypatch.setattr(ts.asyncio, "to_thread", blocked)

    async def run() -> str:
        return await asyncio.wait_for(br.stop({"session_id": "thread", "wait_s": "60"}, {}), 2)

    assert json.loads(asyncio.run(run()))["reason"] == "news"


# ------------------------------------------------------------------ one server (#1186)
ONE = {"SWITCHBOARD_URL": "http://127.0.0.1:1", "SWITCHBOARD_AGENT_TOKEN": "tok-one"}
TWO = {"SWITCHBOARD_URL_2": "http://127.0.0.1:2", "SWITCHBOARD_AGENT_TOKEN_2": "tok-two"}


def set_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for var in (*ONE, *TWO):
        monkeypatch.delenv(var, raising=False)
    for var, value in values.items():
        monkeypatch.setenv(var, value)


def test_config_with_only_the_first_pair_gives_one_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    """The second pair is optional: unset or empty, the bridge has one server; both set, two. Fails on main,
    where ``config`` exits unless both pairs are set."""
    set_env(monkeypatch, **ONE)
    primary, second = ts.config()
    assert primary.url == "http://127.0.0.1:1/mcp" and second is None
    set_env(monkeypatch, **ONE, SWITCHBOARD_URL_2="", SWITCHBOARD_AGENT_TOKEN_2="")
    assert ts.config()[1] is None
    set_env(monkeypatch, **ONE, **TWO)
    assert ts.config()[1].url == "http://127.0.0.1:2/mcp"


@pytest.mark.parametrize("missing", ["SWITCHBOARD_URL_2", "SWITCHBOARD_AGENT_TOKEN_2"])
def test_a_half_set_second_server_exits_naming_the_missing_variable(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """Exactly one of the second pair set is a mistake: exit naming the missing variable, never a value.
    Fails if the bridge quietly drops to one server, or prints what was set."""
    set_env(monkeypatch, **ONE, **{k: v for k, v in TWO.items() if k != missing})
    with pytest.raises(SystemExit) as e:
        ts.config()
    message = str(e.value)
    assert missing in message and "tok-two" not in message and "127.0.0.1:2" not in message


def test_the_first_pair_is_still_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """One server needs the first pair: with only the second set, the bridge exits."""
    set_env(monkeypatch, **TWO)
    with pytest.raises(SystemExit) as e:
        ts.config()
    assert "SWITCHBOARD_URL" in str(e.value)


def one_server(tools: list[str]) -> Any:
    up = ts.Upstream("primary", "http://127.0.0.1:1/mcp", "t1", "one")
    up.tools = [{"name": n} for n in tools]
    return ts.Bridge(up)


def test_one_server_has_no_second_tools_and_refuses_a_second_call() -> None:
    """With one upstream a ``second_`` name is no tool: it is not stripped to reach the server's own. Fails
    on main, where ``Bridge`` needs a second upstream."""
    br = one_server(["say"])
    assert br.owner("say") is not None and br.owner("second_say") is None
    with pytest.raises(ts.Unavailable, match="unknown tool"):
        asyncio.run(br.tools_call({"name": "second_say", "arguments": {}}))


def test_one_server_lists_its_own_tools_only() -> None:
    br = one_server(["say"])

    async def listed(up: Any) -> list[dict[str, Any]]:
        return [{"name": "say", "description": "d"}]

    br._list = listed  # type: ignore[method-assign]
    tools = asyncio.run(br.tools_list())["tools"]
    assert [t["name"] for t in tools] == ["say"]
    assert tools[0]["description"].startswith("[switchboard server: one]")


def test_one_server_steer_releases_a_quiet_stop_after_the_request_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quiet Stop on one server is released by a desktop steer once its one request has answered, and a
    room message still wins. Fails on main, where a bridge has no one-server form to release."""
    quiet = ([], "{}")
    wake = (
        ["room delivery"],
        json.dumps({"decision": "block", "reason": "[switchboard server: one]\nroom delivery"}),
    )
    for parts, want in (quiet, wake):
        br = one_server(["say"])
        rounds: list[str] = []

        async def hook_call(
            up: Any, fields: Any, meta: Any, read_s: float, _p: list[str] = parts, _r: list[str] = rounds
        ) -> str:
            _r.append(up.label)
            return json.dumps({"decision": "block", "reason": _p[0]}) if _p else "{}"

        monkeypatch.setattr(br, "_hook_call", hook_call)
        monkeypatch.setattr(ts, "HELD_S", 0.0)  # the server held it: only the steer can end the wait
        monkeypatch.setattr(ts, "desktop_logs", lambda: (Path("."),))
        monkeypatch.setattr(ts, "desktop_steered", lambda *_, _r=rounds: bool(_r))  # true after the request
        assert asyncio.run(br.stop({"session_id": "thread", "wait_s": "86390"}, {})) == want
        assert rounds == ["one"]


def test_a_stale_directory_entry_does_not_hide_a_grown_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, desktop: Any
) -> None:
    """On Windows scandir's size and mtime are the directory entry's cache, which stays stale while the
    desktop holds its log open and appends. Fails if a file whose entry equals `seen` is skipped (#1210)."""
    log, sid, line, start = desktop
    log.write_text(line.replace("steer", "start"))
    seen: dict[Path, tuple[int, int]] = {}
    assert not ts.desktop_steered((tmp_path,), sid, start, seen)
    stale = seen[log]
    with log.open("a") as stream:
        stream.write(line)
    assert log.stat().st_size > stale[0]
    real = os.scandir

    class StaleEntry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self.path = entry.path

        def stat(self, *, follow_symlinks: bool = True) -> Any:
            return SimpleNamespace(st_size=stale[0], st_mtime_ns=stale[1])

    class StaleScan:
        def __init__(self, folder: Any) -> None:
            self.inner = real(folder)

        def __enter__(self) -> Any:
            return (StaleEntry(entry) for entry in self.inner.__enter__())

        def __exit__(self, *exc: Any) -> Any:
            return self.inner.__exit__(*exc)

    monkeypatch.setattr(ts.os, "scandir", StaleScan)
    assert ts.desktop_steered((tmp_path,), sid, start, seen)


def test_the_read_bounds_come_from_the_open_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, desktop: Any
) -> None:
    """The size from `lstat` before the open can be older than the file. A line past it is still read, and
    `seen` records what the handle reported (#1210)."""
    log, sid, line, start = desktop
    junk = b"x\n" * 8
    log.write_bytes(junk + line.encode())
    original = Path.lstat

    def short(path: Path) -> Any:
        info = original(path)
        if path != log:
            return info
        fields = {n: getattr(info, n) for n in dir(info) if n.startswith("st_")}
        return SimpleNamespace(**{**fields, "st_size": len(junk)})

    monkeypatch.setattr(Path, "lstat", short)
    assert ts.desktop_steered((tmp_path,), sid, start, {})
    seen: dict[Path, tuple[int, int]] = {}
    assert not ts.desktop_steered((tmp_path,), sid, start + dt.timedelta(seconds=1), seen)
    assert seen[log][0] == len(junk) + len(line.encode())


# ------------------------------------------------------------------ the wait after a quiet Stop (#1186)
THREAD = "00000000-0000-4000-8000-0000000000a1"
QUIET = {"session_id": THREAD, "wait_s": "86390"}


def test_process_of_gives_this_processes_parent_and_program() -> None:
    """The walk up to Codex needs each process's parent and program, from /proc, libproc and Windows' own
    calls. Fails if a platform's branch gives the wrong parent or no program: Codex would not be found, or
    another program would be run in its place. Runs in the suite on Linux and macOS, and in CI's Windows
    job."""
    got = ts.process_of(os.getpid())
    assert got is not None
    parent, program = got
    assert parent == os.getppid()
    assert program.is_absolute() and program.name.lower().startswith("python"), program


@pytest.mark.parametrize(
    ("chain", "found"),
    [
        (["/usr/bin/uv", "/opt/codex/codex", "/bin/zsh"], "/opt/codex/codex"),
        (["/opt/codex/Codex.exe"], "/opt/codex/Codex.exe"),
        (["/opt/near/codex", "/opt/far/codex"], "/opt/near/codex"),
        (["/usr/bin/codex-helper", "/bin/sh"], None),
        (["codex"], None),
    ],
)
def test_codex_is_the_nearest_ancestor_of_that_name(
    monkeypatch: pytest.MonkeyPatch, chain: list[str], found: str | None
) -> None:
    """Only a process above the bridge whose program is ``codex`` or ``codex.exe``, the nearest one, and only
    by a full path. Fails if a name like it, a farther one or a bare name is run."""
    tree = {100 + i: (101 + i, Path(exe)) for i, exe in enumerate(chain)}
    tree[os.getpid()] = (100, Path("/usr/bin/python3"))
    tree[100 + len(chain)] = (1, Path("/sbin/init"))
    monkeypatch.setattr(ts, "process_of", tree.get)
    monkeypatch.setattr(ts.Path, "is_absolute", lambda p: p.as_posix().startswith("/"))  # on Windows too
    assert ts.find_codex() == (None if found is None else Path(found))


class Held:
    """A bridge with a Codex, over one server that holds every Stop until ``news`` and a ``codex queue``
    that takes the line only when ``taken``. Every wait is for an event."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answer: bool = True) -> None:
        self.br = one_server(["say"])
        self.br.codex = Path("/opt/codex/codex")
        self.news, self.asked, self.queueing, self.taken = (asyncio.Event() for _ in range(4))
        self.queued: list[str] = []
        self.events: list[str] = []
        self.answer = answer
        monkeypatch.setattr(ts, "GRACE_S", 0.01)
        monkeypatch.setattr(self.br, "_hook_call", self.hook_call)
        monkeypatch.setattr(ts, "queue_line", self.queue_line)

    async def hook_call(self, up: Any, fields: Any, meta: Any, read_s: float) -> str:
        self.events.append(fields["event"])
        if fields["event"] != "Stop":
            return "{}"
        self.asked.set()
        await self.news.wait()
        return NEWS

    async def queue_line(self, codex: Path, sid: str, line: str) -> bool:
        self.queued.append(line)
        self.queueing.set()
        await self.taken.wait()
        return self.answer

    async def stop(self) -> str:
        return await self.br.stop({"event": "Stop", **QUIET}, {})

    async def prompt(self) -> None:
        await self.br.hook({"event": "UserPromptSubmit", "session_id": THREAD}, {})


async def steps() -> None:
    """Every step the other tasks can take on their own."""
    for _ in range(100):
        await asyncio.sleep(0)


def test_a_new_prompt_ends_the_wait_before_the_server_hears_of_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """UserPromptSubmit has cancelled the thread's wait, and its rounds, by the time the server is told of the
    prompt. Fails if the wait goes on: it would queue a line into a chat whose person is at work."""

    async def run() -> None:
        held = Held(monkeypatch)
        assert await held.stop() == "{}"
        wait = held.br.waiting[THREAD]
        forwarded = held.hook_call

        async def check(up: Any, fields: Any, meta: Any, read_s: float) -> str:
            if fields["event"] == "UserPromptSubmit":
                assert wait.done() and not held.br.waiting
            return await forwarded(up, fields, meta, read_s)

        monkeypatch.setattr(held.br, "_hook_call", check)
        await held.prompt()
        assert held.events[-1] == "UserPromptSubmit" and held.queued == []

    asyncio.run(run())


def test_a_prompt_before_the_stop_has_answered_leaves_no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A prompt in the second a Stop looks for a message ends that Stop's rounds, before the server is told of
    it, and the Stop answers ``{}`` with no wait behind it. Fails if only a wait that has begun is ended: this
    one would begin after the prompt, and queue a line into the person's turn."""

    async def run() -> None:
        held = Held(monkeypatch)
        monkeypatch.setattr(ts, "GRACE_S", 3600.0)
        stop = asyncio.create_task(held.stop())
        await held.asked.wait()
        rounds = held.br.looking[THREAD].rounds
        forwarded = held.hook_call

        async def check(up: Any, fields: Any, meta: Any, read_s: float) -> str:
            assert rounds is not None and rounds.cancelled()
            return await forwarded(up, fields, meta, read_s)

        monkeypatch.setattr(held.br, "_hook_call", check)
        await held.prompt()
        await steps()
        assert stop.done() and stop.result() == "{}"
        assert held.events == ["Stop", "UserPromptSubmit"]
        assert not held.br.waiting and not held.br.looking and held.queued == []

    asyncio.run(run())


def test_a_prompt_while_a_stop_waits_for_a_line_leaves_no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Stop lets the line on its way finish before it asks a server. A prompt in that time means its turn is
    not the newest, so it answers ``{}`` and asks nothing. Fails if it begins a wait after the prompt."""

    async def run() -> None:
        held = Held(monkeypatch)
        assert await held.stop() == "{}"
        held.news.set()
        await held.queueing.wait()
        held.news.clear()
        stop = asyncio.create_task(held.stop())
        await steps()
        await held.prompt()
        held.taken.set()
        assert await stop == "{}"
        assert held.events == ["Stop", "UserPromptSubmit"]
        assert not held.br.waiting and not held.br.looking and len(held.queued) == 1

    asyncio.run(run())


def test_a_prompt_does_not_drop_a_message_a_stop_has_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """One server has handed its message over and the other's request is still open when a prompt comes: the
    Stop answers with the message. Fails if the prompt ends the rounds then, since the server may count a
    message it has answered with as delivered, and nobody would see it."""

    async def run() -> None:
        held = Held(monkeypatch)
        held.br.second = ts.Upstream("second", "http://127.0.0.1:2/mcp", "t2", "two")
        late = asyncio.Event()

        async def hook_call(up: Any, fields: Any, meta: Any, read_s: float) -> str:
            if fields["event"] == "Stop" and up is held.br.second:
                held.asked.set()
                await late.wait()
            return NEWS if fields["event"] == "Stop" and up is held.br.primary else "{}"

        monkeypatch.setattr(held.br, "_hook_call", hook_call)
        stop = asyncio.create_task(held.stop())
        await held.asked.wait()
        await held.br.looking[THREAD].woke.wait()
        await held.prompt()
        late.set()
        assert json.loads(await stop)["reason"] == "[switchboard server: one]\nnews"
        assert not held.br.waiting and not held.br.looking and held.queued == []

    asyncio.run(run())


def test_a_thread_never_has_two_lines_on_the_way(monkeypatch: pytest.MonkeyPatch) -> None:
    """While ``codex queue`` is taking a thread's line, a prompt goes straight on and leaves it to finish, and
    the next Stop waits for it before it asks any server. Fails if the prompt kills it (the line may or may
    not be stored) or the Stop starts a second wait that could queue a second line beside it."""

    async def run() -> None:
        held = Held(monkeypatch)
        assert await held.stop() == "{}"
        held.news.set()
        await held.queueing.wait()
        first = held.br.waiting[THREAD]
        await held.prompt()
        assert not first.done(), "a line on its way was cut off"
        held.news.clear()
        held.asked.clear()
        second = asyncio.create_task(held.stop())
        await steps()
        assert not held.asked.is_set() and not second.done()
        held.taken.set()
        assert await second == "{}"
        assert first.done() and len(held.queued) == 1
        await held.br.end_wait(THREAD)

    asyncio.run(run())


def test_a_line_codex_did_not_take_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``codex queue`` that fails is run again with the same line, and the servers are asked nothing in
    between. Fails if one failure ends the wait: that Stop has answered, so nothing would listen for the chat
    until its person types. Asking again with a Stop would count the message as read."""

    async def run() -> None:
        held = Held(monkeypatch)
        monkeypatch.setattr(ts, "QUEUE_PAUSES", (0.0, 0.0))
        lines: list[str] = []

        async def third_time(codex: Path, sid: str, line: str) -> bool:
            lines.append(line)
            return len(lines) == 3

        monkeypatch.setattr(ts, "queue_line", third_time)
        assert await held.stop() == "{}"
        wait = held.br.waiting[THREAD]
        held.news.set()
        await asyncio.wait([wait])
        assert len(lines) == 3 and len(set(lines)) == 1
        assert held.events == ["Stop"]
        assert held.br.codex is None and not held.br.queueing  # later Stops are held: it did fail

    asyncio.run(run())


@pytest.mark.parametrize("when", ["the command runs", "the pause after it"])
def test_a_prompt_ends_the_tries_of_a_line(monkeypatch: pytest.MonkeyPatch, when: str) -> None:
    """A prompt while a ``codex queue`` that will fail is running, or in the pause after it, means no further
    try. Fails if either goes on: the line would land in the turn the person started."""

    async def run() -> None:
        held = Held(monkeypatch, answer=False)
        monkeypatch.setattr(ts, "QUEUE_PAUSES", (0.0,) if when == "the command runs" else (3600.0,))
        assert await held.stop() == "{}"
        wait = held.br.waiting[THREAD]
        held.news.set()
        await held.queueing.wait()
        if when == "the command runs":
            await held.prompt()
            held.taken.set()
        else:
            held.taken.set()
            await steps()
            assert not wait.done()
            await held.prompt()
        await steps()
        assert wait.done() and len(held.queued) == 1
        assert held.br.codex is None and not held.br.waiting

    asyncio.run(run())


def test_two_stops_at_once_leave_one_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two Stops of one thread that overlap leave one wait, so one message queues one line. Fails if the first
    one's rounds go on untracked and each queues its own."""

    async def run() -> None:
        held = Held(monkeypatch)
        held.taken.set()
        assert await asyncio.gather(held.stop(), held.stop()) == ["{}", "{}"]
        held.news.set()
        await asyncio.wait([held.br.waiting[THREAD]])
        assert len(held.queued) == 1 and not held.br.waiting

    asyncio.run(run())


def test_a_wait_that_fails_says_so_and_holds_the_next_stop(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An exception in the background wait is said on stderr, by its type only, and the next Stop is held
    open. Fails if it vanishes in the task: every later message would be found by nothing, with no sign."""

    async def run() -> None:
        held = Held(monkeypatch)

        async def broken(*args: Any) -> bool:
            raise RuntimeError("upstream words and a path")

        monkeypatch.setattr(ts, "queue_line", broken)
        assert await held.stop() == "{}"
        wait = held.br.waiting[THREAD]
        held.news.set()
        await asyncio.wait([wait])
        assert wait.exception() is None and held.br.codex is None
        assert json.loads(await held.stop())["reason"] == "[switchboard server: one]\nnews"

    asyncio.run(run())
    err = capsys.readouterr().err
    assert "RuntimeError" in err and "holding Stop open" in err and "upstream words" not in err


QUEUE = """
import json, os, sys
window = 0
if sys.platform == "win32":
    import ctypes
    window = ctypes.windll.kernel32.GetConsoleWindow()
ours = sorted(k for k in os.environ if k.upper().startswith("SWITCHBOARD_"))
with open("ran.json", "w") as f:
    json.dump({"argv": sys.argv, "ours": ours, "window": window}, f)
sys.exit(3 if sys.argv[-1] == "refuse" else 0)
"""


def test_queue_line_runs_one_command_and_says_whether_it_took_the_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``queue_line`` as a real process, on Windows too: these five arguments, nothing named ``SWITCHBOARD_``
    and, on Windows, no console window (the desktop app has none to share, so one would pop up at each
    message). Python stands in for Codex: it runs the script named ``queue`` in the home. Fails if a token
    reaches the child, or a refusal counts as a line on its way."""
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("SWITCHBOARD_AGENT_TOKEN", "a-token")
    (tmp_path / "queue").write_text(QUEUE)
    python = Path(sys.executable)
    assert asyncio.run(ts.queue_line(python, THREAD, "two words")) is True
    ran = json.loads((tmp_path / "ran.json").read_text())
    assert ran == {"argv": ["queue", "--thread", THREAD, "--message", "two words"], "ours": [], "window": 0}
    assert asyncio.run(ts.queue_line(python, THREAD, "refuse")) is False
    assert asyncio.run(ts.queue_line(tmp_path / "gone", THREAD, "two words")) is False
