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
from typing import TYPE_CHECKING

from conftest import InProcBroker, SubprocBroker, broker_thread_stacks

if TYPE_CHECKING:
    from _pytest.pytester import Pytester

pytest_plugins = ["pytester"]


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


def test_a_timeout_against_a_broker_gets_its_threads_in_the_report(
    pytester: Pytester, broker: InProcBroker
) -> None:
    """A nested run, with the repository's conftest hook, of a test that raises ``httpx.ReadTimeout`` while a
    broker thread lives: the failure report has a section with that thread's stack. A plain assertion
    failure gets none. Fails without the ``pytest_runtest_makereport`` addition."""
    import conftest

    hooks = types.ModuleType("report_hooks")  # only the repository's report hook, not its fixtures
    hooks.pytest_runtest_makereport = conftest.pytest_runtest_makereport  # type: ignore[attr-defined]
    pytester.makepyfile(
        "import httpx\n"
        "def test_timeout():\n"
        "    raise httpx.ReadTimeout('slow')\n"
        "def test_plain():\n"
        "    assert False\n"
    )
    result = pytester.runpytest_inprocess(
        "-p", "no:cacheprovider", "-p", "no:playwright", "-p", "no:asyncio", plugins=[hooks]
    )  # the nested run reads none of the repository's settings, so no plugin that needs them
    out = result.stdout.str()
    assert out.count("in-process broker threads at the timeout") == 1, out
    assert "thread yk-broker" in out, out
    assert out.count("in-process broker threads") == 1  # test_plain's failure has no such section


def test_a_failed_stop_can_show_the_broker_log(tmp_home: Path) -> None:
    """``SubprocBroker.log_tail`` returns the last lines of ``broker.log`` (and says so when there is none),
    for the failure message of a ``switchboard stop`` that gave up. Fails without the method."""
    b = SubprocBroker(tmp_home)
    assert "no broker log" in b.log_tail()
    b.paths.logs_dir.mkdir(parents=True, exist_ok=True)
    b.paths.log.write_text("".join(f"line {i}\n" for i in range(100)))
    tail = b.log_tail(3)
    assert tail.splitlines()[1:] == ["line 97", "line 98", "line 99"], tail
