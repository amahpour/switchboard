"""What a timed-out test against an in-process broker leaves in its report, and what a failed ``stop`` shows.

A CI run (2026-12-04, a slow runner) failed three tests that nobody could reproduce: an httpx ReadTimeout on
the first request after a restart, a wait for a park, a ``switchboard stop`` that was still shutting down.
The reports said only that they timed out. ``conftest.py`` now adds the broker thread's stack to a timeout's
report, and ``SubprocBroker.log_tail`` gives a failed stop the broker's own log.
"""

from __future__ import annotations

import threading
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import InProcBroker, SubprocBroker, broker_thread_stacks


def test_the_broker_threads_stacks_name_where_the_loop_is(broker: InProcBroker) -> None:
    """A running in-process broker's thread shows its event loop's wait (``select``/``run_forever``), and a
    thread that is not the broker's is left out. Fails if the stacks are empty or take every thread."""
    release = threading.Event()
    other = threading.Thread(target=release.wait, name="not-the-broker", daemon=True)
    other.start()  # alive while the stacks are taken, or leaving it out proves nothing
    try:
        text = broker_thread_stacks()
    finally:
        release.set()
        other.join(10)
    assert "thread yk-broker" in text and "run_forever" in text, text
    assert "not-the-broker" not in text, text


def _report(error: BaseException) -> Any:
    """Run the repository's ``pytest_runtest_makereport`` wrapper on a call phase that raised ``error``, as
    pytest does: to its ``yield``, then on with the report pytest made. Driven by hand, not by a nested
    in-process pytest run: that one puts ``sys.modules`` back afterwards, and a module it had half imported
    then broke a later test in the same worker (#1129's review)."""
    import conftest

    item = types.SimpleNamespace(stash=pytest.Stash())
    call = types.SimpleNamespace(when="call", excinfo=types.SimpleNamespace(value=error))
    rep = types.SimpleNamespace(when="call", sections=[])
    hook = conftest.pytest_runtest_makereport(item, call)  # type: ignore[arg-type]
    next(hook)
    with pytest.raises(StopIteration) as done:
        hook.send(rep)
    return done.value.value


def test_a_timeout_against_a_broker_gets_its_threads_in_the_report(broker: InProcBroker) -> None:
    """A call that raised ``httpx.ReadTimeout`` (or ``TimeoutError``) while a broker thread lives gets a
    report section with that thread's stack; a plain assertion failure gets none. Fails without the
    ``pytest_runtest_makereport`` addition."""
    for error in (httpx.ReadTimeout("slow"), TimeoutError("slow")):
        sections = _report(error).sections
        assert [title for title, _ in sections] == ["in-process broker threads at the timeout"], sections
        assert "thread yk-broker" in sections[0][1], sections
    assert _report(AssertionError("plain")).sections == []


def test_a_failed_stop_can_show_the_broker_log(tmp_home: Path) -> None:
    """``SubprocBroker.log_tail`` returns the last lines of ``broker.log`` (and says so when there is none),
    for the failure message of a ``switchboard stop`` that gave up. Fails without the method."""
    b = SubprocBroker(tmp_home)
    assert "no broker log" in b.log_tail()
    b.paths.logs_dir.mkdir(parents=True, exist_ok=True)
    b.paths.log.write_text("".join(f"line {i}\n" for i in range(100)))
    tail = b.log_tail(3)
    assert tail.splitlines()[1:] == ["line 97", "line 98", "line 99"], tail
