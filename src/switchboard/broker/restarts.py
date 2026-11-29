"""The standalone server, and long polls released before it drains on restart (DESIGN.md §3.2, §15, §49).

``BrokerServer`` is uvicorn with its lifespan off: the app's lifespan runs in an ``AppRunner``
(``lifecycle.py``), the same one a host that embeds the broker uses, so ``switchboard start`` gets
its drain and cleanup (#1020). ``DrainGate`` refuses new requests once draining begins; the gate
here ends MCP's idle GET streams, which hold no sink."""

from __future__ import annotations

import asyncio
import logging
import socket
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

import uvicorn
from sse_starlette.sse import AppStatus
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from switchboard.broker.lifecycle import RESTART_MESSAGE, RETRY_AFTER_S, AppRunner

if TYPE_CHECKING:
    from switchboard.broker.app import BrokerState

__all__ = ["DRAIN_S", "GRACE_S", "RESTART_MESSAGE", "RETRY_AFTER_S", "BrokerServer", "RestartGate"]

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


class BrokerServer(uvicorn.Server):
    """uvicorn, with the app's lifespan driven by an ``AppRunner`` (``config.lifespan`` is set off)."""

    def __init__(self, config: uvicorn.Config, state: BrokerState) -> None:
        config.lifespan = "off"
        config.timeout_graceful_shutdown = GRACE_S  # a stop always ends, whatever a client does
        super().__init__(config)
        self.broker = state
        self.runner = AppRunner(config.app)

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
            await self.runner.start()
        except Exception as e:
            log.error("broker start failed: %s", e, exc_info=e)
            sys.exit(STARTUP_FAILURE)  # what uvicorn's own lifespan did
        try:
            await super().startup(sockets)
        except BaseException:
            await self.runner.close()
            raise

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        # The waits end first (day-long Stop hooks among them), then the requests in flight drain, then
        # uvicorn closes its connections (waiting at most GRACE_S), and only then does the lifespan's
        # cleanup run.
        self.runner.begin_shutdown()
        try:
            await self.runner.drain(DRAIN_S)
            await super().shutdown(sockets)
        finally:
            try:
                await self.runner.close()
            except Exception:  # logged, as uvicorn's lifespan did with a failed cleanup
                log.exception("broker shutdown failed")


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
