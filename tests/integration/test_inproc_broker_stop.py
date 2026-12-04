"""``InProcBroker.stop`` and ``restart`` on a stop that is too slow (tests/conftest.py).

``stop()`` waited 10 s for the broker thread and then went on whether it had ended or not, so ``restart()``
could start a second broker on the same home and port while the first was still closing: the server's own
stop may take ``DRAIN_S``, ``GRACE_S`` and a cancelled request's cleanup. A CI run (47255906029, on a runner
about twice as slow as usual) timed out on the first request after a ``restart()``. A stop now waits for the
thread, with a ceiling for a loaded runner, and says so when the thread outlives it."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from pathlib import Path

import pytest
from conftest import InProcBroker

# how long the cleanup waits for a broker once it is let go: a literal, since the run that shows these tests
# failing without the change has no STOP_TIMEOUT_S to read
CLEANUP_JOIN_S = 60.0


def test_a_stop_past_its_deadline_says_so_and_restart_starts_nothing_beside_it(tmp_home: Path) -> None:
    """With the server's shutdown held, stop() raises that the broker did not stop within the ceiling, and
    restart() raises the same instead of starting a second broker while the first is still running. Fails if
    a stop that gave up goes on as if the broker had gone."""

    class SlowStop(InProcBroker):
        STOP_TIMEOUT_S = 0.2

    b = SlowStop(tmp_home).start()
    first_app, first_thread = b.app, b.thread
    assert first_thread is not None
    held = threading.Event()
    shutdown = b.server.shutdown

    async def held_shutdown(sockets: object = None) -> None:
        await asyncio.get_running_loop().run_in_executor(None, held.wait)  # until the test lets it go
        await shutdown(sockets)

    b.server.shutdown = held_shutdown
    try:
        with pytest.raises(RuntimeError, match=r"did not stop within 0\.2 s"):
            b.restart()
        assert first_thread.is_alive()  # the first broker is still closing...
        assert b.app is first_app and b.thread is first_thread  # ...and no second one was started
    finally:
        held.set()
        first_thread.join(CLEANUP_JOIN_S)
        if b.thread is not first_thread and b.thread is not None:  # a second broker started beside it
            b.server.should_exit = True
            b.thread.join(CLEANUP_JOIN_S)
        with contextlib.suppress(OSError):
            b.tcp.close()
    assert not first_thread.is_alive() and b.error is None  # once let go, it stopped as any broker does


def test_the_stop_ceiling_is_a_ceiling_not_a_wait(tmp_home: Path) -> None:
    """A stop returns when the broker thread ends, and leaves no thread. With an hour's ceiling, a stop that
    waited its ceiling out would hold this test for that hour instead of returning, so it checks that without
    timing anything. Fails if the default ceiling is too short for a loaded runner's stop."""

    class HourCeiling(InProcBroker):
        STOP_TIMEOUT_S = 3600.0

    assert InProcBroker.STOP_TIMEOUT_S >= 30
    b = HourCeiling(tmp_home).start()
    b.stop()
    assert b.thread is not None and not b.thread.is_alive()
