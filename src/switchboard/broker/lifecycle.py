"""AppRunner: start, drain and close a built broker app from outside uvicorn (DESIGN.md §3.2, #1020).

A host that runs one broker or several in one process drives each app's lifespan through one
``AppRunner``. The app's lifespan holds FastMCP's session manager, an AnyIO task group that must be
entered and left in the same task, so one owner task per app does both:

- ``start()`` runs the lifespan's startup in the owner task and waits for it. A failed start has
  already released what it acquired (the lifespan registers each cleanup as it acquires the
  resource) and raises here; nothing is left running.
- ``begin_shutdown()`` refuses new HTTP requests and WebSockets (``DrainGate``: 503, or a close
  before accept) and ends the open waits (``BrokerState.begin_shutdown``, §15).
- ``drain(timeout)`` closes the open WebSockets (1012, as uvicorn's shutdown did), then waits for
  every request and WebSocket admitted before the drain (its lease), up to ``timeout``; what is
  still running then is cancelled and waited for, so none of it reaches the store after it closes.
  A response it cuts part way is left unfinished, for the server to close its connection.
- ``close()`` runs the lifespan's cleanup in the owner task: RPC handlers, MCP session ends and the
  meeting task are joined there, before the store closes.

Each runner's owner task is named for its app (``switchboard-app:<name>``, the home's directory name
unless the host gives one), and a drain that has to cancel work says which app it was, so a host with
several apps knows whose stop is stuck (#1048).

``HostServer`` (``restarts.py``) is uvicorn with the lifespan off, in front of one runner or several:
the standalone server (``BrokerServer``) is its case of one, so ``switchboard start`` gets the same drain
and cleanup.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

if TYPE_CHECKING:  # pragma: no cover
    from switchboard.broker.app import BrokerState

log = logging.getLogger("switchboard.broker")

RESTART_MESSAGE = "switchboard is restarting; try again in a minute"
RETRY_AFTER_S = 1
# how long drain() waits for a lease it cancelled to finish its cleanup
CANCEL_WAIT_S = 5.0
# what a WebSocket open at shutdown is closed with: 1012, service restart (what uvicorn's own shutdown sent)
WS_SHUTDOWN_CODE = 1012
# a WebSocket that arrives during the drain is closed before it is accepted: 1013, try again later
WS_REFUSED_CODE = 1013
# the longest app name a runner keeps: it goes into a task's name and log lines
NAME_MAX = 80


class Leases:
    """The HTTP requests and WebSockets in flight: each one's work task, so a drain can wait for it and,
    past its timeout, cancel it."""

    def __init__(self) -> None:
        self.work: set[asyncio.Task[None]] = set()
        self.cancelled: set[asyncio.Task[None]] = set()  # the work a drain cancelled, past its timeout
        self._idle = asyncio.Event()
        self._idle.set()

    def add(self, task: asyncio.Task[None]) -> None:
        self.work.add(task)
        self._idle.clear()

    def discard(self, task: asyncio.Task[None]) -> None:
        self.work.discard(task)
        self.cancelled.discard(task)
        if not self.work:
            self._idle.set()

    def __len__(self) -> int:
        return len(self.work)

    async def wait(self, timeout: float) -> bool:
        """Wait until no lease is held, up to ``timeout``: True when none is."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._idle.wait(), timeout)
        return not self.work

    async def cancel(self, timeout: float = CANCEL_WAIT_S) -> None:
        """Cancel every lease's work and wait for it to finish its cleanup, up to ``timeout``."""
        work = list(self.work)
        for task in work:
            self.cancelled.add(task)
            task.cancel()
        if work:
            await asyncio.wait(work, timeout=timeout)


class DrainGate:
    """Every HTTP request and WebSocket holds a lease while it runs; once the broker drains, a new one is
    refused (a 503 with ``Retry-After``, or a WebSocket closed before it is accepted). The work runs in a
    task of its own, so a drain past its timeout can cancel it without cancelling the server's task."""

    def __init__(self, app: ASGIApp, state: BrokerState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        if self.state.draining:
            await _refuse(kind, scope, receive, send)
            return
        started = finished = False

        async def tracked(message: Message) -> None:
            nonlocal started, finished
            t = message["type"]
            if t in ("http.response.start", "websocket.accept"):
                started = True
            elif (
                t == "http.response.body" and not message.get("more_body", False)
            ) or t == "websocket.close":
                finished = True
            await send(message)

        work = asyncio.ensure_future(self.app(scope, receive, tracked))
        leases = self.state.leases
        leases.add(work)
        try:
            await work
        except asyncio.CancelledError:
            me = asyncio.current_task()
            if me is not None and me.cancelling():  # the server cancelled us: pass it on
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                raise
            if work not in leases.cancelled:
                raise  # the app's own cancellation, not the drain's: it reaches the server as before
            # the drain cancelled the work past its timeout. A response not started is answered 503, and an
            # open WebSocket is closed. A response already under way is left unfinished, so the server closes
            # its connection and the client sees it was cut (#1036): an empty last body would wait on a
            # client that stopped reading, h11 refuses it under a Content-Length (leaving the connection open
            # for good, or failing uvicorn's own shutdown on it), and a chunked download would look whole.
            with contextlib.suppress(Exception):
                if not started:
                    await _refuse(kind, scope, receive, send)
                elif not finished and kind == "websocket":
                    await send({"type": "websocket.close", "code": WS_SHUTDOWN_CODE})
        finally:
            leases.discard(work)


async def _refuse(kind: str, scope: Scope, receive: Receive, send: Send) -> None:
    if kind == "websocket":
        await send({"type": "websocket.close", "code": WS_REFUSED_CODE})
        return
    response = JSONResponse(
        {"error": "restarting", "message": RESTART_MESSAGE},
        status_code=503,
        headers={"Retry-After": str(RETRY_AFTER_S), "Cache-Control": "no-store"},
    )
    await response(scope, receive, send)


class AppRunner:
    """One built app's lifespan, driven from one owner task (module docstring). One runner runs its app
    once: a host builds a new app (``create_app``) to start a broker again.

    ``name`` is what the owner task and the logs call the app; the home's directory name by default."""

    def __init__(self, app: Any, name: str | None = None) -> None:
        self.app = app
        self.state: BrokerState = app.state.broker
        self.name = (name or self.state.paths.home.name or "switchboard")[:NAME_MAX]
        self._owner: asyncio.Task[None] | None = None
        self._release: asyncio.Event | None = None
        self.started = False

    async def start(self) -> None:
        """Run the app's startup in the owner task and wait for it; a failed start raises its error."""
        if self._owner is not None:
            raise RuntimeError("this app has already run; build a new one with create_app")
        loop = asyncio.get_running_loop()
        up: asyncio.Future[None] = loop.create_future()
        self._release = release = asyncio.Event()

        async def own() -> None:
            try:
                async with self.app.router.lifespan_context(self.app):
                    up.set_result(None)
                    await release.wait()
            except BaseException as e:
                if not up.done():
                    up.set_exception(e)
                    return
                raise

        self._owner = asyncio.create_task(own(), name=self.task_name)
        try:
            await asyncio.shield(up)
        except asyncio.CancelledError:
            # whoever waited for the start went away: stop what started, then pass the cancel on
            release.set()
            await asyncio.gather(self._owner, return_exceptions=True)
            raise
        self.started = True

    @property
    def task_name(self) -> str:
        """The owner task's name: ``switchboard-app:<name>``."""
        return f"switchboard-app:{self.name}"

    def begin_shutdown(self) -> None:
        """Refuse new work and end the open waits (§15). Safe to call more than once."""
        if self.started:
            self.state.begin_shutdown()

    async def drain(self, timeout: float) -> bool:
        """Close the open WebSockets and wait for the requests in flight, up to ``timeout``; cancel the
        rest and wait for their cleanup. True when everything ended by itself."""
        if not self.started:
            return True
        self.begin_shutdown()
        self.state.hub.close_all(code=WS_SHUTDOWN_CODE)
        clean = await self.state.leases.wait(timeout)
        if not clean:
            log.warning(
                "shutdown: %s: %d request(s) still running after %g s; cancelling them",
                self.task_name,
                len(self.state.leases),
                timeout,
            )
            await self.state.leases.cancel()
        return clean

    async def close(self) -> None:
        """Run the app's cleanup in the owner task and wait for it. Safe to call more than once."""
        if self._owner is None or self._release is None:
            return
        self.begin_shutdown()
        self._release.set()
        await asyncio.shield(self._owner)
        self.started = False

    async def stop(self, timeout: float) -> None:
        """``begin_shutdown``, ``drain(timeout)`` and ``close``, in that order."""
        self.begin_shutdown()
        await self.drain(timeout)
        await self.close()
