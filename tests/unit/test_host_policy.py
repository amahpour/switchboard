"""What a host shares between its apps (broker/host.py, DESIGN.md §3.3, #1051): the password workers
handed out in turn, and the disk check that fails closed."""

from __future__ import annotations

import asyncio
from pathlib import Path

from switchboard.broker.host import FairWorkers, HostPolicy

A, B = object(), object()


async def _order(workers: FairWorkers, plan: list[tuple[str, object]]) -> list[str]:
    """Queue ``plan`` behind one held worker, free it, and return the order the waiters were served in."""
    served: list[str] = []
    hold = asyncio.Event()

    async def one(name: str, app: object, *, keep: bool = False) -> None:
        async with workers.slot(app):
            served.append(name)
            if keep:
                await hold.wait()

    first = asyncio.create_task(one("a0", A, keep=True))
    await asyncio.sleep(0)  # a0 takes the only worker
    tasks = [asyncio.create_task(one(name, app)) for name, app in plan]
    for _ in plan:
        await asyncio.sleep(0)  # each queues in turn, in plan's order
    hold.set()
    await asyncio.gather(first, *tasks)
    return served


async def test_a_freed_worker_goes_to_the_next_app_before_a_floods_next_check() -> None:
    """A's flood queued first, then B's one check: B is served right after the check that was running,
    not after A's whole flood. Fails with a plain FIFO semaphore, which serves a1, a2, a3 first."""
    plan = [("a1", A), ("a2", A), ("a3", A), ("b1", B)]
    assert await _order(FairWorkers(1), plan) == ["a0", "a1", "b1", "a2", "a3"]


async def test_one_app_alone_is_served_in_the_order_it_asked() -> None:
    """With one app (a standalone server) the workers are a FIFO queue, as its semaphore was."""
    plan = [("a1", A), ("a2", A), ("a3", A)]
    assert await _order(FairWorkers(1), plan) == ["a0", "a1", "a2", "a3"]


async def test_a_cancelled_waiter_neither_keeps_a_worker_nor_loses_one() -> None:
    """A check whose request went away while it waited leaves the line, and one cancelled just as it was
    handed the worker passes it on: either way the next check runs, and the workers are all free after.
    Fails if a cancelled waiter is still served, or a worker leaks."""
    workers = FairWorkers(1)
    hold = asyncio.Event()

    async def held() -> None:
        async with workers.slot(A):
            await hold.wait()

    async def quick(app: object) -> str:
        async with workers.slot(app):
            return "ran"

    first = asyncio.create_task(held())
    await asyncio.sleep(0)
    gone = asyncio.create_task(quick(B))
    await asyncio.sleep(0)
    assert workers.waiting(B) == 1
    gone.cancel()
    await asyncio.gather(gone, return_exceptions=True)
    assert workers.waiting(B) == 0
    handed = asyncio.create_task(quick(A))
    after = asyncio.create_task(quick(B))
    await asyncio.sleep(0)
    hold.set()
    await asyncio.sleep(0)  # first releases: ``handed`` is given the worker, but hasn't run yet
    handed.cancel()
    assert await after == "ran"
    await asyncio.gather(first, handed, return_exceptions=True)
    assert workers._free == 1 and not workers._waiting


def test_no_disk_check_lets_every_write_happen_and_a_hook_fails_closed(tmp_path: Path) -> None:
    """With no ``disk_room`` (a standalone server) nothing is refused. A hook that answers anything but True,
    or raises, refuses. Fails if a truthy answer or an exception lets the write through."""
    assert HostPolicy().room_on_disk(tmp_path, 10**12) is True
    asked: list[tuple[Path, int]] = []

    def answer(value: object) -> HostPolicy:
        def hook(home: Path, size: int) -> bool:
            asked.append((home, size))
            if isinstance(value, Exception):
                raise value
            return value  # type: ignore[return-value]

        return HostPolicy(disk_room=hook)

    assert answer(True).room_on_disk(tmp_path, 5) is True
    assert asked == [(tmp_path, 5)]
    for no in (False, 1, "yes", None, OSError("statvfs")):
        assert answer(no).room_on_disk(tmp_path, 5) is False, no
    assert answer(True).room_on_disk(tmp_path, -3) is True and asked[-1] == (tmp_path, 0)
