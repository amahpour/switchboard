"""The servers, and long polls released before they drain on restart (DESIGN.md §3.2, §15, §49).

``HostServer`` is uvicorn with its lifespan off in front of one built app or several, each app's
lifespan run by its ``AppRunner`` (``lifecycle.py``): a host that embeds brokers uses it to stop them
all for real (#1048). ``BrokerServer`` is its case of one, the standalone server, so ``switchboard
start`` gets the same drain and cleanup (#1020). ``DrainGate`` refuses new requests once draining
begins; the gate here ends MCP's idle GET streams, which hold no sink."""

from __future__ import annotations

import asyncio
import logging
import socket
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING

import uvicorn
from sse_starlette.sse import AppStatus
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from switchboard.broker.lifecycle import RESTART_MESSAGE, RETRY_AFTER_S, AppRunner

if TYPE_CHECKING:
    from switchboard.broker.app import BrokerState

__all__ = [
    "DRAIN_S",
    "GRACE_S",
    "RESTART_MESSAGE",
    "RETRY_AFTER_S",
    "BrokerServer",
    "HostServer",
    "RestartGate",
]

log = logging.getLogger("switchboard.broker")

# how long a stop waits for the requests in flight once their waits have ended, before it cancels them;
# under `switchboard stop`'s own 10 s, so the process it waits for has gone by then
DRAIN_S = 8.0
# then how long uvicorn waits for its connections to close before it cancels what is left (#1036). A client
# that stopped reading never lets its connection close: asyncio holds a transport's close until its buffer is
# sent, and uvicorn waits for every connection with no limit unless it is given one. DRAIN_S and this stay
# under `switchboard stop`'s 10 s.
GRACE_S = 1
# uvicorn's exit status for a failed start, kept for a lifespan that is now the runner's
STARTUP_FAILURE = 3


class HostServer(uvicorn.Server):
    """One uvicorn in front of N built apps, each driven by its ``AppRunner`` (DESIGN.md §3.2, #1048).

    ``config.app`` is the host's own ASGI app, which routes each request to one of its brokers (by Host,
    by path: the host's choice); ``config.lifespan`` is set off, since each app's lifespan is its runner's.
    What makes a stop real, for every app at once:

    - the apps start together; if one fails, the ones that started are closed and the process exits with
      uvicorn's status for a failed start, as its own lifespan did;
    - a stop ends every app's waits first, then drains them all together within one ``DRAIN_S``, before
      uvicorn closes its connections, so an agent's ``wait()`` gets the restart answer and not a cut;
    - uvicorn then waits at most ``GRACE_S`` for its connections, whatever a client does;
    - while it owns the signals, sse_starlette's own cut of event streams at SIGTERM is off;
    - only then does each app's cleanup run.
    """

    def __init__(self, config: uvicorn.Config, runners: Sequence[AppRunner]) -> None:
        if not runners:
            raise ValueError("a HostServer needs at least one app")
        config.lifespan = "off"
        config.timeout_graceful_shutdown = GRACE_S  # a stop always ends, whatever a client does
        super().__init__(config)
        self.runners: tuple[AppRunner, ...] = tuple(runners)

    def _which(self, runner: AppRunner) -> str:
        # a log line names the app when there is more than one; the standalone server's lines are as before
        return f" ({runner.task_name})" if len(self.runners) > 1 else ""

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        # The SSE library otherwise cancels POST streams as soon as SIGTERM arrives,
        # before shutdown() can answer them. This server closes its own streams instead.
        # Threaded test servers do not own signals and must not change this process-wide flag.
        own_drain = (
            threading.current_thread() is threading.main_thread()
            and AppStatus.enable_automatic_graceful_drain
        )
        if own_drain:
            AppStatus.disable_automatic_graceful_drain()
        try:
            with super().capture_signals():
                yield
        finally:
            if own_drain:
                AppStatus.enable_automatic_graceful_drain_mode()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        try:
            results = await asyncio.gather(*(r.start() for r in self.runners), return_exceptions=True)
        except BaseException:  # cancelled while starting: what did start is closed again
            await self._close()
            raise
        failed = False
        for runner, result in zip(self.runners, results, strict=True):
            if isinstance(result, Exception):
                failed = True
                log.error("broker start failed%s: %s", self._which(runner), result, exc_info=result)
            elif isinstance(result, BaseException):
                await self._close()
                raise result
        if failed:
            await self._close()
            sys.exit(STARTUP_FAILURE)  # what uvicorn's own lifespan did
        try:
            await super().startup(sockets)
        except BaseException:
            await self._close()
            raise

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        # The waits end first (day-long Stop hooks among them), then the requests in flight drain, then
        # uvicorn closes its connections (waiting at most GRACE_S), and only then does the lifespan's
        # cleanup run. Every app at each step, so one app's drain doesn't wait for another's.
        began = time.monotonic()
        for runner in self.runners:
            runner.begin_shutdown()
        waits_s = time.monotonic() - began
        drain_s = uvicorn_s = None
        cancelled = False
        try:
            drains = (r.drain(DRAIN_S) for r in self.runners)
            drained = await asyncio.gather(*drains, return_exceptions=True)
            for runner, result in zip(self.runners, drained, strict=True):
                if isinstance(result, Exception):
                    log.error("broker drain failed%s", self._which(runner), exc_info=result)
                elif result is False:
                    cancelled = True
            drain_s = time.monotonic() - began - waits_s
            await super().shutdown(sockets)
            uvicorn_s = time.monotonic() - began - waits_s - drain_s
        finally:
            closing = time.monotonic()
            try:
                await self._close()
            finally:
                # one line, so a stop that ran long says which step took the time (a step that never
                # ran or never ended shows as "-")
                def secs(v: float | None) -> str:
                    return "-" if v is None else f"{v:.2f}s"

                log.info(
                    "shutdown took %s: waits ended %s, drain %s (%s), uvicorn close %s, cleanup %s",
                    secs(time.monotonic() - began),
                    secs(waits_s),
                    secs(drain_s),
                    "cancelled requests" if cancelled else "nothing cancelled",
                    secs(uvicorn_s),
                    secs(time.monotonic() - closing),
                )

    async def _close(self) -> None:
        """Close every app, together; a failed cleanup is logged, as uvicorn's lifespan did."""
        results = await asyncio.gather(*(r.close() for r in self.runners), return_exceptions=True)
        fatal: BaseException | None = None
        for runner, result in zip(self.runners, results, strict=True):
            if isinstance(result, Exception):
                log.error("broker shutdown failed%s", self._which(runner), exc_info=result)
            elif isinstance(result, BaseException) and fatal is None:
                fatal = result
        if fatal is not None:
            raise fatal


class BrokerServer(HostServer):
    """The standalone server: a ``HostServer`` with one app, which is also the ASGI app it serves."""

    def __init__(self, config: uvicorn.Config, state: BrokerState) -> None:
        super().__init__(config, [AppRunner(config.app)])
        self.broker = state
        self.runner = self.runners[0]


class RestartGate:
    """End MCP's idle GET stream when draining starts (``DrainGate`` refuses new requests)."""

    def __init__(self, app: ASGIApp, state: BrokerState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] == "http" and path == "/mcp" and scope.get("method") == "GET":
            # MCP's idle server-to-client SSE stream has no sink. End it too, or Uvicorn
            # never reaches the lifespan that owns its session manager.
            started = finished = False

            async def forward(message: Message) -> None:
                nonlocal started, finished
                if message["type"] == "http.response.start":
                    started = True
                elif message["type"] == "http.response.body" and not message.get("more_body", False):
                    finished = True
                await send(message)

            work = asyncio.ensure_future(self.app(scope, receive, forward))
            stopping = asyncio.create_task(self.state.restart_event.wait())
            try:
                await asyncio.wait({work, stopping}, return_when=asyncio.FIRST_COMPLETED)
                if work.done():
                    await work
                else:
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)
                    if started and not finished:
                        await send({"type": "http.response.body", "body": b""})
            finally:
                work.cancel()
                stopping.cancel()
                await asyncio.gather(work, stopping, return_exceptions=True)
            return
        await self.app(scope, receive, send)
