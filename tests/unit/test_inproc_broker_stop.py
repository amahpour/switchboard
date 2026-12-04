"""``InProcBroker.stop`` and ``restart`` on a stop that is too slow (tests/conftest.py).

``stop()`` waited 10 s for the broker thread and then went on whether it had ended or not, so ``restart()``
could start a second broker on the same home and port while the first was still closing: the server's own
stop may take ``DRAIN_S``, ``GRACE_S`` and a cancelled request's cleanup. A CI run (47255906029, on a runner
about twice as slow as usual) timed out on the first request after a ``restart()``. A stop now waits for the
thread, with a ceiling for a loaded runner, and says so when the thread outlives it."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest
from conftest import InProcBroker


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
        first_thread.join(InProcBroker.STOP_TIMEOUT_S)
        b.tcp.close()
    assert not first_thread.is_alive() and b.error is None  # once let go, it stopped as any broker does


def test_the_stop_ceiling_is_a_ceiling_not_a_wait(tmp_home: Path) -> None:
    """A normal stop returns as soon as the broker thread ends, whatever the ceiling, and leaves no thread.
    Fails if the ceiling is short enough for a loaded runner's stop to outlive it, or if stop() waits it
    out."""
    assert InProcBroker.STOP_TIMEOUT_S >= 30
    b = InProcBroker(tmp_home).start()
    t = time.monotonic()
    b.stop()
    assert time.monotonic() - t < 10
    assert b.thread is not None and not b.thread.is_alive()
