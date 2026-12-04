"""A stop says how long each of its steps took, in one line of ``broker.log`` (DESIGN.md §3.2).

A CI run's ``switchboard stop`` once gave up after 10 s ("still shutting down") and nothing said which step
had the time: the waits, the drain, uvicorn's close or the app's cleanup. ``HostServer.shutdown`` now logs
all four, so one log is enough.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest
from conftest import InProcBroker

LINE = re.compile(
    r"shutdown took (?P<total>\d+\.\d\ds): waits ended (?P<waits>\d+\.\d\ds), "
    r"drain (?P<drain>\d+\.\d\ds) \((?P<cancel>[a-z ]+)\), "
    r"uvicorn close (?P<uvicorn>\d+\.\d\ds), cleanup (?P<cleanup>\d+\.\d\ds)"
)


def test_a_stop_logs_the_time_of_each_step_in_one_line(
    tmp_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Stop an in-process broker: exactly one ``shutdown took`` line, with the four steps timed and
    "nothing cancelled" for a drain with no work left. Fails without the line (a stuck stop shows nothing
    of where it spent its 10 s) and if a step is missing from it."""
    caplog.set_level(logging.INFO, logger="switchboard.broker")
    b = InProcBroker(tmp_home).start()
    b.stop()
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("shutdown took")]
    assert len(lines) == 1, caplog.text
    m = LINE.fullmatch(lines[0])
    assert m is not None, lines[0]
    assert m["cancel"] == "nothing cancelled"
    assert float(m["total"][:-1]) >= float(m["cleanup"][:-1])
