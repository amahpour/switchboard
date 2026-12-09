"""A stop says how long each of its steps took in ``broker.log``, as each ends (DESIGN.md §3.2).

A CI run's ``switchboard stop`` once gave up after 10 s ("still shutting down") and nothing said which step
had the time: the waits, the drain, uvicorn's close or the app's cleanup. ``HostServer.shutdown`` now logs a
line as each step ends, so a stop still running says which step it is in (the one after its last line), and
the total whatever happened.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

import pytest
import uvicorn
from conftest import InProcBroker

from switchboard.broker.restarts import HostServer

STEP = re.compile(r"shutdown: (?P<step>.+) in (?P<secs>\d+\.\d\d)s")
TOTAL = re.compile(r"shutdown took (?P<secs>\d+\.\d\d)s")


def shutdown_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [m for r in caplog.records if (m := r.getMessage()).startswith(("shutdown: ", "shutdown took"))]


def test_a_stop_logs_each_step_as_it_ends_then_its_total(
    tmp_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Stop an in-process broker: a line for each of the four steps, in order, with "nothing cancelled" for a
    drain with no work left, then the total. Fails without the lines (a stuck stop shows nothing of where it
    spent its 10 s) and if a step is missing or out of order."""
    caplog.set_level(logging.INFO, logger="switchboard.broker")
    b = InProcBroker(tmp_home).start()
    b.stop()
    lines = [x for x in shutdown_lines(caplog) if not x.startswith("shutdown: switchboard-app")]
    steps = [m["step"] for x in lines[:-1] if (m := STEP.fullmatch(x))]
    assert steps == ["waits ended", "drain (nothing cancelled)", "uvicorn close", "cleanup"], lines
    assert TOTAL.fullmatch(lines[-1]), lines


class _RaisingRunner:
    """A runner whose waits fail to end: what the stop's first step meets."""

    task_name = "switchboard-app:raising"

    def begin_shutdown(self) -> None:
        raise RuntimeError("the waits did not end")


def test_a_stop_whose_first_step_raises_still_logs_its_total(caplog: pytest.LogCaptureFixture) -> None:
    """Ending the waits raises: the stop raises it as before, with no step line for it, and the total is still
    logged. Fails if the total is skipped when a step raises (#1129's review)."""
    caplog.set_level(logging.INFO, logger="switchboard.broker")

    async def no_app(scope: object, receive: object, send: object) -> None:  # never served here
        raise AssertionError("not served")

    server = HostServer(uvicorn.Config(no_app), [_RaisingRunner()])  # type: ignore[list-item]
    with pytest.raises(RuntimeError, match="the waits did not end"):
        asyncio.run(server.shutdown())
    lines = shutdown_lines(caplog)
    assert len(lines) == 1 and TOTAL.fullmatch(lines[0]), lines
