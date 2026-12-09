"""Keep every core busy until stopped (#1112): the load the stress job runs the tests under.

    python3 scripts/cpu_load.py [--workers N]   # stops on SIGTERM, SIGINT, or when its parent exits

One busy process per core, at normal priority, so a test competes for its core as it would on a
loaded runner. Standard library only.
"""

from __future__ import annotations

import argparse
import multiprocessing
import os
import signal
import sys
import time


def _spin(parent: int) -> None:
    x = 1
    last = time.monotonic()
    while True:
        for _ in range(200_000):
            x = (x * x + 1) % 1_000_003
        if time.monotonic() - last > 0.5:
            last = time.monotonic()
            if os.getppid() != parent:  # whoever started the load is gone
                return


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    args = ap.parse_args(argv)
    me = os.getpid()
    procs = [multiprocessing.Process(target=_spin, args=(me,), daemon=True) for _ in range(args.workers)]
    for p in procs:
        p.start()
    stop = False

    def _stop(*_: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    parent = os.getppid()
    while not stop and os.getppid() == parent:
        time.sleep(0.2)
    for p in procs:
        p.terminate()
    for p in procs:
        p.join(2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
