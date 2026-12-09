"""The broker logs each Stop park's start and end at INFO (#1073, DESIGN.md §9.4, §49.4).

A Grok session parked in its Stop hook on a hosted broker and never got a mention 40 minutes later; the log
could not say whether its re-sent request reached the broker, whether a park was filled and the answer lost,
or whether the park ended some other way. Each test holds a real Stop hook (Grok's plugin script, over HTTPS,
against the in-process broker) and reads the records of ``switchboard.agents``: a start line, and an end
line that names why the park ended, from the sink's own ``close_reason``. No record may hold a message's
text."""

from __future__ import annotations

import logging
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import InProcBroker, child_env
from fakes.waiting import wait_for
from test_agents_http import make_token
from test_agents_http_grok import SCRIPT, Grok, Held, parked, payload
from test_agents_http_grok import hook as run_hook


@pytest.fixture
def joined(broker: InProcBroker, tmp_path: Path) -> tuple[InProcBroker, str, Grok, Path]:
    """A broker with one joined Grok session, ``grok-1`` in ``#build``."""
    broker.call("room.create", {"name": "#build"})
    token = make_token(broker)
    g = Grok(broker, token).start()
    assert g.call("join", room="#build", screen_name="grok-1")["ok"]
    return broker, token, g, tmp_path / "plugin-data"


MARKER = "zq7-unique-marker-1073"


def lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "switchboard.agents"]


def park_lines(caplog: pytest.LogCaptureFixture, what: str) -> list[str]:
    return [m for m in lines(caplog) if m.startswith("park ") and f" {what}:" in m]


def held_stop(b: InProcBroker, token: str, data: Path, **changes: Any) -> Held:
    return Held(b, token, data, payload("Stop.json", **changes))


def test_a_park_that_a_message_fills_logs_its_start_and_a_filled_end_and_never_the_text(
    joined: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Start: sink, participant, harness, name, connection, seconds. End: the same ids, how long, ``filled``
    with the batch id and item count. Fails if a park ends unlogged, or if the message's text is logged."""
    caplog.set_level(logging.INFO, logger="switchboard.agents")
    b, token, _g, data = joined
    run_hook(b, token, data, payload("UserPromptSubmit.json"))
    stop = held_stop(b, token, data)
    wait_for(lambda: parked(b), 10, what="the Stop hook to be held")
    b.call("human.say", {"room": "#build", "text": f"@grok-1 {MARKER}"})
    assert MARKER in stop.result()
    wait_for(lambda: park_lines(caplog, "end"), 10, what="the park's end line")
    (start,), (end,) = park_lines(caplog, "open"), park_lines(caplog, "end")
    assert "grok" in start and "grok-1" in start and "held up to" in start, start
    assert "filled, batch " in end and "1 item(s)" in end, end
    assert start.split()[1] == end.split()[1]  # the same sink id
    assert not [r for r in caplog.records if MARKER in r.getMessage() or MARKER in str(r.args)]


def test_a_park_that_runs_out_logs_timeout(joined: Any, caplog: pytest.LogCaptureFixture) -> None:
    """The park's deadline passes (the engine's own ``sink_timeout``, as the broker's timer calls it):
    the end line says ``timeout``. The hook's round ran out, so it parks again (§49.15), and a message ends
    its wait. Fails if a timed-out park is logged as anything else or not at all."""
    caplog.set_level(logging.INFO, logger="switchboard.agents")
    b, token, _g, data = joined
    run_hook(b, token, data, payload("UserPromptSubmit.json"))
    stop = held_stop(b, token, data)
    wait_for(lambda: parked(b), 10, what="the Stop hook to be held")
    sid = b.on_loop(lambda: b.state.engine.sinks.open_sinks()[0].id)
    b.on_loop(lambda: b.state.runner.execute(b.state.engine.sink_timeout(sid)))
    wait_for(lambda: park_lines(caplog, "end"), 10, what="the park's end line")
    assert ", timeout" in park_lines(caplog, "end")[0], lines(caplog)
    wait_for(lambda: len(park_lines(caplog, "open")) == 2 and parked(b), 10, what="the next round to be held")
    b.call("human.say", {"room": "#build", "text": "@grok-1 go"})
    stop.result()


def test_a_park_whose_hook_connection_is_dropped_logs_disconnect(
    joined: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Grok's hook is killed while held: the broker sees the connection go and the end line says
    ``disconnect``. Fails if that park's end is logged as anything else or not at all."""
    caplog.set_level(logging.INFO, logger="switchboard.agents")
    b, token, _g, data = joined
    run_hook(b, token, data, payload("UserPromptSubmit.json"))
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
        import json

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
    wait_for(lambda: park_lines(caplog, "end"), 10, what="the park's end line")
    assert ", disconnect" in park_lines(caplog, "end")[0], lines(caplog)


def test_a_second_stop_of_the_same_session_logs_the_first_park_as_superseded(
    joined: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A newer park of the same session replaces the older one: the older one's end line says
    ``superseded``. Fails if a replaced park is logged as anything else or not at all."""
    caplog.set_level(logging.INFO, logger="switchboard.agents")
    b, token, _g, data = joined
    run_hook(b, token, data, payload("UserPromptSubmit.json"))
    first = held_stop(b, token, data)
    wait_for(lambda: len(park_lines(caplog, "open")) == 1, 10, what="the first park")
    second = held_stop(b, token, data)
    wait_for(lambda: park_lines(caplog, "end"), 10, what="the first park's end line")
    assert ", superseded" in park_lines(caplog, "end")[0], lines(caplog)
    first.result()
    b.call("human.say", {"room": "#build", "text": "@grok-1 go"})
    second.result()


def end_of_held_park(joined: Any, caplog: pytest.LogCaptureFixture) -> tuple[Any, Held, int]:
    """A Stop held in ``#build``, with the logger at INFO: the broker, the hook and the sink's id."""
    caplog.set_level(logging.INFO, logger="switchboard.agents")
    b, token, _g, data = joined
    run_hook(b, token, data, payload("UserPromptSubmit.json"))
    stop = held_stop(b, token, data)
    wait_for(lambda: parked(b), 10, what="the Stop hook to be held")
    return b, stop, b.on_loop(lambda: b.state.engine.sinks.open_sinks()[0].id)


def test_a_park_in_a_room_that_is_paused_before_its_deadline_logs_paused(
    joined: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """``/pause`` in the room ends the held Stop before its deadline: the end line says ``paused``.
    Fails if a park a pause ended is logged as a timeout, or as anything else."""
    b, stop, _sid = end_of_held_park(joined, caplog)
    assert b.call("human.command", {"room": "#build", "text": "/pause"})
    stop.result()
    wait_for(lambda: park_lines(caplog, "end"), 10, what="the park's end line")
    assert ", paused" in park_lines(caplog, "end")[0], lines(caplog)


def test_a_park_that_a_restart_ends_logs_restart(joined: Any, caplog: pytest.LogCaptureFixture) -> None:
    """``close_for_restart`` (what a shutdown runs) ends every open park: the end line says ``restart``.
    Fails if a park a restart ended is logged as anything else or not at all."""
    b, stop, _sid = end_of_held_park(joined, caplog)
    b.on_loop(lambda: b.state.runner.execute(b.state.engine.close_for_restart()))
    wait_for(lambda: park_lines(caplog, "end"), 10, what="the park's end line")
    assert ", restart" in park_lines(caplog, "end")[0], lines(caplog)
    # the plugin's script parks again after a restart; a pause lets the hook end
    wait_for(lambda: len(park_lines(caplog, "open")) == 2, 10, what="the hook's second park")
    b.call("human.command", {"room": "#build", "text": "/pause"})
    stop.result()


def test_a_park_whose_task_ends_with_no_closed_sink_logs_no_close(
    joined: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A second ``_park`` on the same open sink is cancelled while the sink is still open (the handler's
    task ended some way no one closed it): the end line says ``no-close``. Fails if that is logged as a
    reason the sink never had, or not logged."""
    import asyncio
    from types import SimpleNamespace

    b, stop, sid = end_of_held_park(joined, caplog)
    assert b.loop is not None
    held = b.on_loop(lambda: b.state.runner.futures[sid])  # the held Stop's, which the second park replaces
    task = asyncio.run_coroutine_threadsafe(
        b.state.agents._park(SimpleNamespace(id=987654), sid, []),  # type: ignore[arg-type]
        b.loop,
    )
    wait_for(lambda: len(park_lines(caplog, "open")) == 2, 10, what="the second park")
    task.cancel()
    wait_for(lambda: park_lines(caplog, "end"), 10, what="the park's end line")
    assert "no-close" in park_lines(caplog, "end")[0], lines(caplog)
    # the first hook's future was replaced by the second park's: nothing but the broker's stop would end it
    assert stop.thread.is_alive()
    # So give it its future back and end it as a person would: left held, it kept the broker's stop draining
    # for its full 8 s before the stop cancelled it (#1118)
    b.on_loop(lambda: b.state.runner.futures.__setitem__(sid, held))
    assert b.call("human.command", {"room": "#build", "text": "/pause"})
    stop.result()


def test_a_log_call_that_raises_never_breaks_the_park_or_the_stop_s_answer(
    joined: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both of ``_park``'s log lines raise: the held Stop still gets the message it was woken with, and the
    two guards say so at DEBUG. Fails (the hook errors out) if either ``except`` is removed."""
    from switchboard.broker import agents

    caplog.set_level(logging.DEBUG, logger="switchboard.agents")
    b, token, _g, data = joined

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("the log is broken")

    monkeypatch.setattr(agents.log, "info", boom)
    run_hook(b, token, data, payload("UserPromptSubmit.json"))
    stop = held_stop(b, token, data)
    wait_for(lambda: parked(b), 10, what="the Stop hook to be held")
    b.call("human.say", {"room": "#build", "text": f"@grok-1 {MARKER}"})
    assert MARKER in stop.result()
    wait_for(lambda: "park end line failed" in caplog.text, 10, what="the guard")
    assert "park start line failed" in caplog.text
