"""Throwaway, reverted in the next commit: shows the `stress` job failing a test that sleeps to mean
"by now" (#1112). A thread does 10 ms of CPU work; the test sleeps 15 ms and asserts it finished."""

from __future__ import annotations

import threading
import time


def test_a_flag_is_set_by_now() -> None:
    done = threading.Event()

    def work() -> None:
        end = time.process_time() + 0.010
        while time.process_time() < end:  # 10 ms of this process's CPU time
            pass
        done.set()

    threading.Thread(target=work, daemon=True).start()
    time.sleep(0.015)
    assert done.is_set()
