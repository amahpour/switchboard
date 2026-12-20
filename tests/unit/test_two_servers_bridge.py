"""The two-servers bridge's own functions (``plugins/codex/bin/two-servers.py``, DESIGN.md §49.19, #1178).

The process-level tests are in ``tests/integration/test_codex_two_servers.py``; these are the cases that
need a state a real run reaches only by luck (a broker down at the first ``tools/list``, a thousand failures).
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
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
    """A broker that has failed 5000 times in a row is still asked again, after the longest pause. Fails
    with OverflowError if ``2.0 ** (failures - 1)`` is computed before it is capped (past about 1025)."""
    br = bridge(["say"], ["say"])
    br.second.failures = 5000
    woke = asyncio.Event()
    woke.set()  # the other side has woken the thread: the leg ends in its back-off, nothing sent
    assert asyncio.run(br._leg(br.second, {}, {}, woke)) is None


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


def test_desktop_steer_is_local_and_scoped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a fresh, successful steer of this exact thread may release Stop (#1186)."""
    import datetime as dt

    start = dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    folder = tmp_path / (start - dt.timedelta(days=1)).strftime("%Y/%m/%d")
    folder.mkdir(parents=True)
    log = folder / "codex-desktop-test.log"
    sid = "00000000-0000-0000-0000-000000000001"
    line = (
        f"{start.date()}T00:00:01.000Z info [AppServerConnection] response_routed conversationId={sid} "
        "durationMs=1 errorCode=null method=turn/steer requestId=test\n"
    )
    for bad in (
        line.replace(sid, sid[:-1] + "2"),
        line.replace("null", "500"),
        line.replace("steer", "start"),
        line.replace("00:00:01", "00:00:00"),
        line.rstrip(),
        "untrusted text " + line,
    ):
        log.write_text(bad)
        assert not ts.desktop_steered(tmp_path, sid, start, {})
    seen: dict[Path, tuple[int, int]] = {}
    log.write_text(line.replace("steer", "start"))
    assert not ts.desktop_steered(tmp_path, sid, start, seen)
    with log.open("a") as stream:
        stream.write(line)
    assert ts.desktop_steered(tmp_path, sid, start, seen)
    assert not ts.desktop_steered(tmp_path, "", start, {})
    assert not ts.desktop_steered(tmp_path / "missing", sid, start, {})
    monkeypatch.delenv("SWITCHBOARD_WINDOWS_STEER", raising=False)
    assert ts.desktop_logs() is None
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("SWITCHBOARD_WINDOWS_STEER", "1")
    assert (ts.desktop_logs() is not None) == (sys.platform == "win32")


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

    monkeypatch.setattr(ts, "desktop_logs", lambda: Path("."))
    monkeypatch.setattr(ts, "desktop_steered", lambda *_: True)
    monkeypatch.setattr(br, "stop_round", one_round)
    result = asyncio.run(br.stop({"session_id": "thread", "wait_s": "86390"}, {}))
    assert len(calls) == 1
    assert result == ('{"decision": "block", "reason": "room delivery"}' if parts else "{}")
