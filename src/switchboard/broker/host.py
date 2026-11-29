"""HostPolicy: what a host may share between the brokers it runs in one process (DESIGN.md §3, #1019).

A standalone ``switchboard start`` runs one broker and never builds one: ``create_app`` makes its
own, with these defaults. A program that embeds several brokers (each with its own home) passes
one ``HostPolicy`` to all of them, so the limits that protect the machine are held once for the
machine and not once per app:

- ``password_work``: the two semaphores that bound scrypt checks running at once, and the count of
  strangers' checks queued for them (#182, §32.4);
- ``calls``: how many calls are open, counted across every app that registered with it
  (``[meeting] max_calls`` is a limit on the memory of the machine, §52).

It holds no secret and reads no environment; it only says who shares what.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class PasswordWork:
    """Scrypt workers: strangers share two, a browser the broker already trusts has one of its own."""

    open_work: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))
    trusted_work: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))
    # strangers' checks running or queued, across every app sharing these workers (#1038): the queue's
    # bound is the workers', so N apps don't queue N bounds. Touched only on the loop, never awaited.
    open_queued: int = 0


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
