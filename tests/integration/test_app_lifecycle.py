"""A built app's lifecycle, run from outside uvicorn (DESIGN.md §3.2, #1020).

A host runs a broker with its own HTTP server and an ``AppRunner``: start, begin shutdown, drain, close.
These tests hold work open across a stop (a WebSocket, an agent's ``wait()``, an HTTP request, an RPC
handler, an MCP SessionEnd and a call's task) and check that each one is waited for or ended cleanly,
and that nothing reaches the store after the lifespan closes it.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import sqlite3
import threading
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from conftest import cookie_of, ws_connect
from fakes.fake_agent import FakeAgent
from websockets.exceptions import ConnectionClosed, WebSocketException

from switchboard.broker import rpc as rpc_mod
from switchboard.broker.app import create_app
from switchboard.broker.daemon import loopback_listener
from switchboard.broker.lifecycle import AppRunner
from switchboard.broker.peer import AllowAllHumans
from switchboard.broker.rpc import MethodSpec
from switchboard.config import Config
from switchboard.mcp.client import call_sync, ping
from switchboard.paths import Paths

DRAIN_S = 1.0  # what the tests give a drain: a request still held then is cancelled


class GuardedCon:
    """The store's connection, which records any use after its ``close()``: the bug these tests guard is
    work that outlives the store (a handler, a call's task) and reaches it once it is closed."""

    def __init__(self, con: sqlite3.Connection, late: list[str]) -> None:
        self._con = con
        self._late = late
        self._closed = False

    def close(self) -> None:
        self._closed = True
        self._con.close()

    def __getattr__(self, name: str) -> Any:
        if self._closed:
            self._late.append(name)
            raise sqlite3.ProgrammingError(f"store used after close ({name})")
        return getattr(self._con, name)

    def __enter__(self) -> Any:
        return self.__getattr__("__enter__")()

    def __exit__(self, *exc: Any) -> Any:
        return self.__getattr__("__exit__")(*exc)


class Host:
    """A program that embeds one broker: its own uvicorn (lifespan off) and an ``AppRunner``, on an event
    loop in a thread of its own, so the test's clients (sync and async) run beside it."""

    def __init__(self, home: Path, *, on_stop: Callable[[], None] | None = None) -> None:
        self.paths = Paths.from_home(home)
        self.late: list[str] = []
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="host", daemon=True)
        self.thread.start()
        self.tcp = loopback_listener(0)
        self.port = self.tcp.getsockname()[1]
        self.app = create_app(
            self.paths, Config(human_name="alice"), AllowAllHumans(), True, port=self.port, on_stop=on_stop
        )
        self.runner = AppRunner(self.app)
        self.server: uvicorn.Server | None = None
        self.serving: asyncio.Task[None] | None = None

    @property
    def state(self) -> Any:
        return self.app.state.broker

    @property
    def origin(self) -> str:
        return f"http://switchboard.localhost:{self.port}"

    def run(self, coro: Coroutine[Any, Any, Any], timeout: float = 30.0) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def on_loop(self, fn: Callable[..., Any], *args: Any) -> Any:
        async def call() -> Any:
            return fn(*args)

        return self.run(call())

    def start(self) -> Host:
        async def go() -> None:
            await self.runner.start()
            self.state.store.con = GuardedCon(self.state.store.con, self.late)
            self.server = uvicorn.Server(
                uvicorn.Config(self.app, lifespan="off", log_config=None, ws_ping_interval=None)
            )
            self.serving = asyncio.create_task(self.server.serve(sockets=[self.tcp]))
            while not self.server.started:
                await asyncio.sleep(0.01)

        self.run(go())
        return self

    def stop(self) -> bool:
        """The host's stop: refuse new work, drain, close its server, then the app. True if it drained
        clean."""
        self.on_loop(self.runner.begin_shutdown)
        clean = self.run(self.runner.drain(DRAIN_S))
        self.run(self.close_server())
        self.run(self.runner.close())
        return clean

    async def close_server(self) -> None:
        assert self.server is not None and self.serving is not None
        self.server.should_exit = True
        await self.serving

    def end(self) -> None:
        """Let the loop finish everything still pending (where a late store use would happen), then stop."""

        async def settle() -> None:
            me = asyncio.current_task()
            for _ in range(3):
                pending = [t for t in asyncio.all_tasks() if t is not me]
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

        self.run(settle())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()
        self.tcp.close()

    def web_client(self) -> httpx.Client:
        c = httpx.Client(base_url=self.origin, timeout=10.0, follow_redirects=False, trust_env=False)
        url = call_sync(self.paths.sock, "human.login_link", {})["url"]
        assert c.get(url.removeprefix(self.origin)).status_code == 303
        return c


def hold_work(host: Host) -> dict[str, Any]:
    """Open work a stop has to deal with, each piece touching the store when it ends (in its ``finally``,
    so a cancel reaches it too): an HTTP request, an RPC handler, an MCP SessionEnd and a call's task.
    Each waits on an event nobody sets, so only the stop ends it."""
    state = host.state
    ended: dict[str, Any] = {}
    entered = {k: threading.Event() for k in ("http", "rpc")}

    async def held(what: str) -> None:
        try:
            if what in entered:
                entered[what].set()
            await asyncio.Event().wait()
        finally:
            ended[what] = state.store.count_open_meetings()  # the store, at the moment the work ends

    async def slow_route() -> dict[str, str]:
        await held("http")
        return {}

    host.app.add_api_route("/test-held", slow_route)

    async def slow_rpc(conn: Any, p: dict[str, Any]) -> dict[str, Any]:
        await held("rpc")
        return {}

    state.rpc.methods["test.held"] = MethodSpec("anon", slow_rpc)

    def plant() -> None:
        loop = asyncio.get_running_loop()
        ending = loop.create_task(held("session_end"))
        state.agent_auth._ending.add(ending)
        ending.add_done_callback(state.agent_auth._ending.discard)
        room = 999_999  # a call's task that never sees its stop: the bridge must not leave it running
        state.meetings._stops[room] = asyncio.Event()
        state.meetings._tasks[room] = loop.create_task(held("meeting"))

    host.on_loop(plant)
    return {"ended": ended, "entered": entered}


def test_an_app_stops_with_work_in_flight_and_starts_again(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twice in one process, on one home: start an app, open a WebSocket, an agent's ``wait()``, an HTTP
    request, an RPC call, an MCP SessionEnd and a call's task, then stop it from outside uvicorn. Once the
    stop begins, a new request gets 503 and a new WebSocket is refused. The WebSocket is closed with 1012,
    the ``wait()`` returns ``restarting``, the held request, RPC handler, SessionEnd and call task are each
    ended and waited for, and none of them touches the store after it closes. Fails without #1020's
    runner: the lifespan closed the store with RPC handlers and SessionEnds still running, the meeting
    bridge returned with its task alive, and a request in flight held the drain forever."""
    from switchboard.broker import agent_http
    from switchboard.meeting import bridge

    monkeypatch.setattr(rpc_mod, "STOP_JOIN_S", 0.5)
    monkeypatch.setattr(agent_http, "ENDING_WAIT_S", 0.5)
    monkeypatch.setattr(bridge, "LEAVE_WAIT_S", 0.5)
    for _ in range(2):
        host = Host(tmp_home).start()
        try:
            stop_with_work_in_flight(host)
        finally:
            host.end()
        assert host.late == [], f"the store was used after it closed: {host.late}"


def stop_with_work_in_flight(host: Host) -> None:
    """One run of the test above, on a started host: open the work, stop the host, check each piece."""
    web = host.web_client()
    assert web.post(
        "/api/rooms",
        json={"name": "#build"},
        headers={"Origin": host.origin, "X-Switchboard": "1", "Content-Type": "application/json"},
    ).status_code in (200, 409)
    where = SimpleNamespace(origin=host.origin, port=host.port)
    ws = ws_connect(where, cookie_of(web))
    held = hold_work(host)

    async def agent_side() -> dict[str, Any]:
        agent = await FakeAgent(host.paths.home, "lifecycle").start()
        try:
            await agent.join("#build", "codex-1")
            wait = agent.wait_task("#build", timeout_s=600)
            while not await asyncio.to_thread(
                host.on_loop, lambda: bool(host.state.engine.sinks.open_sinks())
            ):
                await asyncio.sleep(0.02)
            request = asyncio.ensure_future(
                asyncio.to_thread(httpx.get, host.origin + "/test-held", timeout=30.0, trust_env=False)
            )
            rpc = asyncio.ensure_future(asyncio.to_thread(call_sync, host.paths.sock, "test.held", {}, 30.0))
            for what in ("http", "rpc"):
                assert await asyncio.to_thread(held["entered"][what].wait, 10)
            host.on_loop(host.runner.begin_shutdown)
            refused = await asyncio.to_thread(
                httpx.get, host.origin + "/healthz", timeout=10.0, trust_env=False
            )
            assert refused.status_code == 503 and refused.headers["retry-after"] == "1"
            with pytest.raises(WebSocketException):
                await asyncio.to_thread(ws_connect, where, cookie_of(web))
            clean = await asyncio.to_thread(host.stop)
            answers = await asyncio.gather(wait, request, rpc, return_exceptions=True)
            return {"clean": clean, "wait": answers[0], "request": answers[1]}
        finally:
            await agent.close()

    got = asyncio.run(agent_side())
    with pytest.raises(ConnectionClosed):
        while True:
            ws.recv(timeout=5)
    web.close()
    assert ws.close_code == 1012, ws.close_code
    assert got["wait"]["ok"] is False and got["wait"]["code"] == "restarting", got["wait"]
    assert got["clean"] is False  # the held request outlived the drain, and was cancelled
    assert isinstance(got["request"], httpx.Response) and got["request"].status_code == 503
    assert sorted(held["ended"]) == ["http", "meeting", "rpc", "session_end"], held["ended"]
    assert not host.paths.sock.exists()
    assert ping(host.paths.sock) is None


def test_a_start_that_fails_halfway_releases_what_it_had(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start that fails after the database, the socket and the background tasks exist raises from
    ``start()`` and leaves none of them: the store is closed, the socket file is gone, every task has
    ended and the call cap no longer counts the app, so the same home starts again at once. Before #1020
    the lifespan's cleanup sat after its ``yield``, so a failure there left all of it behind."""
    from switchboard.broker import app as app_mod

    class Broke(Exception):
        pass

    real = app_mod.webhook.Notifier

    def broken(state: Any) -> Any:
        raise Broke("the notifier would not start")

    monkeypatch.setattr(app_mod.webhook, "Notifier", broken)
    app = create_app(Paths.from_home(tmp_home), Config(human_name="alice"), AllowAllHumans(), True, port=0)
    runner = AppRunner(app)
    state = app.state.broker

    async def go() -> list[asyncio.Task[Any]]:
        with pytest.raises(Broke):
            await runner.start()
        return list(state.tasks)

    tasks = asyncio.run(go())
    assert tasks and all(t.done() for t in tasks)
    with pytest.raises(sqlite3.ProgrammingError):
        state.store.con.execute("select 1")
    assert not Paths.from_home(tmp_home).sock.exists()
    assert state.host.calls.total() == 0 and not state.host.calls._counters
    monkeypatch.setattr(app_mod.webhook, "Notifier", real)
    again = AppRunner(
        create_app(Paths.from_home(tmp_home), Config(human_name="alice"), AllowAllHumans(), True)
    )

    async def restart() -> None:
        await again.start()
        await again.stop(1.0)

    asyncio.run(restart())


def test_the_daemon_releases_its_lock_when_the_app_fails_to_start(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``switchboard start --foreground`` whose app fails halfway exits with uvicorn's status for a failed
    start (3), as before, and leaves the home free: no socket, the home lock released. The daemon's
    ``BrokerServer`` now starts the app through ``AppRunner``, so this guards that path too."""
    from switchboard.broker import app as app_mod
    from switchboard.broker import daemon

    def broken(state: Any) -> Any:
        raise RuntimeError("the notifier would not start")

    listener = loopback_listener(0)
    monkeypatch.setattr(app_mod.webhook, "Notifier", broken)
    monkeypatch.setattr(daemon, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "loopback_listener", lambda port: listener)
    paths = Paths.from_home(tmp_home)
    old_umask = os.umask(0o077)
    try:
        with pytest.raises(SystemExit) as stopped:
            daemon.run_foreground(
                paths, Config(human_name="alice"), port=0, test_trust_uds=True, announce=False
            )
    finally:
        os.umask(old_umask)
        listener.close()
    assert stopped.value.code == 3
    assert not paths.sock.exists() and not paths.pidfile.exists()
    fd = os.open(paths.lockfile, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if the daemon still held it
    finally:
        os.close(fd)


def test_sys_stop_in_an_embedded_app_asks_the_host(tmp_home: Path) -> None:
    """``switchboard stop`` against an embedded app calls the stop callback its host gave ``create_app``
    and nothing else: the app keeps answering until the host stops it, and the process goes on. Fails if
    ``sys.stop`` exits the process or the app has no way to be told whom to ask."""
    asked = threading.Event()
    host = Host(tmp_home, on_stop=asked.set).start()
    try:
        assert call_sync(host.paths.sock, "sys.stop", {}, 5.0) == {}
        assert asked.wait(10)
        assert ping(host.paths.sock) is not None  # still up: stopping is the host's to do
        assert host.stop() is True
    finally:
        host.end()
    assert host.late == []
