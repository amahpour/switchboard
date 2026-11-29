"""HostPolicy: what a host may share between the brokers it runs in one process (DESIGN.md §3, #1019).

A standalone ``switchboard start`` runs one broker and never builds one: ``create_app`` makes its
own, with these defaults. A program that embeds several brokers (each with its own home) passes
one ``HostPolicy`` to all of them, so the limits that protect the machine are held once for the
machine and not once per app:

- ``password_work``: the scrypt workers that bound checks running at once, handed to the apps in
  turn, the count of strangers' checks queued for them, and each app's share of that count (#182,
  #1051, §32.4);
- ``calls``: how many calls are open, counted across every app that registered with it
  (``[meeting] max_calls`` is a limit on the memory of the machine, §52);
- ``disk_room``: the host's check before a write that grows the disk (an upload, an avatar, an admin's
  backup), told the app's home and the bytes about to be written; it may refuse (#1051).

It holds no secret and reads no environment; it only says who shares what.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("switchboard.host")

# The host's check before a write that grows: ``(home, size) -> True`` lets it happen. Anything but
# True, or an exception, refuses it.
DiskRoom = Callable[[Path, int], bool]


class FairWorkers:
    """``n`` workers shared by the apps of one host, handed out in turn (#1051).

    Each app's waiters queue apart, and a freed worker goes to the next app in line, never to a
    second waiter of the app just served while another app waits: a flood in one app delays only
    that app's checks. With one app it is a FIFO semaphore, which is what a standalone server had."""

    def __init__(self, n: int) -> None:
        self._free = n
        self._waiting: OrderedDict[object, deque[asyncio.Future[None]]] = OrderedDict()

    def waiting(self, app: object) -> int:
        """How many of ``app``'s checks wait for a worker (for tests and a host's own figures)."""
        return len(self._waiting.get(app, ()))

    @contextlib.asynccontextmanager
    async def slot(self, app: object) -> AsyncIterator[None]:
        await self._acquire(app)
        try:
            yield
        finally:
            self._release()

    async def _acquire(self, app: object) -> None:
        if self._free > 0 and not self._waiting:
            self._free -= 1
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        queue = self._waiting.setdefault(app, deque())
        queue.append(fut)
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self._release()  # handed a worker as it was cancelled: pass the worker on
            else:
                with contextlib.suppress(ValueError):
                    queue.remove(fut)
                if not queue and self._waiting.get(app) is queue:
                    del self._waiting[app]
            raise

    def _release(self) -> None:
        while self._waiting:
            app, queue = next(iter(self._waiting.items()))
            fut = queue.popleft()
            if queue:
                self._waiting.move_to_end(app)  # its next waiter goes behind every other app's
            else:
                del self._waiting[app]
            if not fut.done():
                fut.set_result(None)
                return
        self._free += 1


@dataclass
class PasswordWork:
    """Scrypt workers: strangers share two, a browser the broker already trusts has one of its own.

    ``app_share`` is how many strangers' checks one app may have running or queued (#1051): a flood
    of sign-ins in one app then fills its own share and not the host's whole queue, so another app's
    strangers, a claim among them, still get in. None (the default) is no share of its own: one app
    may fill the whole queue, as a standalone server's always could."""

    open_work: FairWorkers = field(default_factory=lambda: FairWorkers(2))
    trusted_work: FairWorkers = field(default_factory=lambda: FairWorkers(1))
    # strangers' checks running or queued, across every app sharing these workers (#1038): the queue's
    # bound is the workers', so N apps don't queue N bounds. Touched only on the loop, never awaited.
    open_queued: int = 0
    app_share: int | None = None

    def __post_init__(self) -> None:
        share = self.app_share
        if share is not None and (type(share) is not int or share < 1):
            raise ValueError("app_share is a whole number of checks, at least 1, or None")


class CallCap:
    """The number of open calls across every app registered here. An app asks ``total()`` and
    compares it with its own ``[meeting] max_calls``; alone, that is today's count of its own home."""

    def __init__(self) -> None:
        self._counters: dict[int, Callable[[], int]] = {}

    def register(self, owner: object, count: Callable[[], int]) -> None:
        self._counters[id(owner)] = count

    def unregister(self, owner: object) -> None:
        self._counters.pop(id(owner), None)

    def total(self) -> int:
        return sum(count() for count in list(self._counters.values()))


@dataclass(frozen=True)
class HostPolicy:
    password_work: PasswordWork = field(default_factory=PasswordWork)
    calls: CallCap = field(default_factory=CallCap)
    disk_room: DiskRoom | None = None

    def room_on_disk(self, home: Path, size: int) -> bool:
        """Whether ``size`` more bytes may be written in ``home``: always, with no ``disk_room``. A hook
        that answers anything but True, or raises, refuses (fails closed), and the app writes nothing."""
        if self.disk_room is None:
            return True
        try:
            return self.disk_room(home, max(0, int(size))) is True
        except Exception:
            log.warning("the host's disk check failed; the write is refused")
            return False
