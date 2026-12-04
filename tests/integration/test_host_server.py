"""A host that serves several brokers behind one uvicorn, with ``HostServer`` (DESIGN.md §3.2, #1048).

The host builds two apps, one home each, puts them behind one ASGI router of its own (by the Host a
request names) and serves that with one ``HostServer``. These tests hold work open in both apps (an
agent's ``wait()`` and a download whose client stopped reading) and stop the server, as ``sys.stop`` or
SIGTERM would: both apps drain together, each ``wait()`` gets the restart answer, the stop ends within
its bound, and the app whose work had to be cancelled is named in the log.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fakes.fake_agent import FakeAgent
from starlette.responses import FileResponse, PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from switchboard.broker import daemon, restarts
from switchboard.broker.app import create_app
from switchboard.broker.auth import WebOrigin
from switchboard.broker.daemon import loopback_listener
from switchboard.broker.lifecycle import RESTART_MESSAGE, AppRunner
from switchboard.broker.peer import AllowAllHumans
from switchboard.broker.restarts import HostServer
from switchboard.config import Config
from switchboard.mcp.client import call_sync, ping
from switchboard.paths import Paths

CEILING_S = 30.0  # how long a test waits for what takes a second or two, so a loaded machine still passes
DOWNLOAD = 64 << 30  # more than a client reads before the drain is up; sparse, so the file takes no room
NAMES = ("north", "south")


class Router:
    """The host's own ASGI app: a request goes to the broker whose Host it names."""

    def __init__(self, apps: dict[str, ASGIApp]) -> None:
        self.apps = apps

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        host = dict(scope.get("headers") or []).get(b"host", b"").decode("latin-1")
        app = self.apps.get(host)
        if app is None:
            await PlainTextResponse("no such broker", status_code=404)(scope, receive, send)
            return
        await app(scope, receive, send)


class TwoApps:
    """Two brokers, one home each, behind one ``HostServer`` on a loop in a thread of its own, as a host
    runs them. Each app has a large download at ``/test-download``, sent as attachments are."""

    def __init__(self, root: Path, held: Callable[[str], bool] = lambda name: True) -> None:
        self.tcp = loopback_listener(0)
        self.port = self.tcp.getsockname()[1]
        big = root / "big.bin"
        with open(big, "wb") as f:
            f.truncate(DOWNLOAD)

        async def download() -> FileResponse:
            return FileResponse(big, media_type="application/octet-stream")

        self.paths: dict[str, Paths] = {}
        self.apps: dict[str, Any] = {}
        routes: dict[str, ASGIApp] = {}
        runners = []
        for name in NAMES:
            paths = Paths.from_home(root / name)
            host = f"{name}.switchboard.localhost:{self.port}"
            app = create_app(
                paths,
                Config(human_name="alice"),
                AllowAllHumans(),
                True,
                port=self.port,
                web_origin=WebOrigin("http", host),
            )
            app.add_api_route("/test-download", download)
            self.paths[name], self.apps[name], routes[host] = paths, app, app
            runners.append(AppRunner(app, name=name))
        self.server = HostServer(
            uvicorn.Config(Router(routes), log_config=None, ws_ping_interval=None), runners
        )
        for app in self.apps.values():  # sys.stop on either asks the host, which stops them both
            app.state.broker.shutdown_cb = lambda: setattr(self.server, "should_exit", True)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, name="two-apps", daemon=True)

    def _run(self) -> None:
        self.loop = asyncio.new_event_loop()
        try:
            self.loop.run_until_complete(self.server.serve(sockets=[self.tcp]))
        except BaseException as e:  # pragma: no cover - the test reports it
            self.error = e
        finally:
            pending = asyncio.all_tasks(self.loop)  # sse_starlette's shutdown watcher, uvicorn doesn't own
            for task in pending:
                task.cancel()
            if pending:
                self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self.loop.close()

    def start(self) -> TwoApps:
        self.thread.start()
        until(lambda: self.server.started or not self.thread.is_alive(), "the host never started")
        assert self.server.started, repr(self.error)
        return self

    def end(self) -> None:
        self.server.should_exit = True
        self.thread.join(CEILING_S)
        self.tcp.close()

    def start_download(self, name: str) -> socket.socket:
        """A raw client that asks ``name``'s broker for the download, with a socket that fills after a few
        kilobytes, and then never reads."""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        s.connect(("127.0.0.1", self.port))
        s.sendall(
            f"GET /test-download HTTP/1.1\r\nHost: {name}.switchboard.localhost:{self.port}\r\n\r\n".encode()
        )
        return s

    def paused_writes(self) -> int:
        """How many of uvicorn's connections paused their writes because the client stopped reading."""

        async def check() -> int:
            conns = self.server.server_state.connections
            return sum(bool(getattr(getattr(c, "flow", None), "write_paused", False)) for c in conns)

        assert self.loop is not None
        return asyncio.run_coroutine_threadsafe(check(), self.loop).result(10)

    def open_sinks(self, name: str) -> int:
        async def count() -> int:
            return len(self.apps[name].state.broker.engine.sinks.open_sinks())

        assert self.loop is not None
        return asyncio.run_coroutine_threadsafe(count(), self.loop).result(10)


def until(cond: Callable[[], bool], what: str) -> None:
    """Wait for ``cond`` (an event in another thread), up to CEILING_S."""
    deadline = time.monotonic() + CEILING_S
    while not cond():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


async def open_wait(host: TwoApps, name: str) -> tuple[FakeAgent, asyncio.Task[dict[str, Any]]]:
    """An agent of ``name``'s broker in a room of its own, with a ``wait()`` open there."""
    call_sync(host.paths[name].sock, "room.create", {"name": "#build"})
    agent = await FakeAgent(host.paths[name].home, f"host-{name}").start()
    await agent.join("#build", f"codex-{name}")
    wait = agent.wait_task("#build", timeout_s=600)
    while not await asyncio.to_thread(host.open_sinks, name):
        await asyncio.sleep(0.02)
    return agent, wait


def test_a_host_stops_two_apps_behind_one_server_within_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Two apps behind one ``HostServer``, each with an agent's ``wait()`` open and a download whose client
    stopped reading. A stop (``sys.stop`` on one of them, which asks the host) drains both: each ``wait()``
    is answered with the restart message rather than a cut connection, each download is cancelled past the
    drain and its app is named in the log, both apps close (no socket left), and the whole stop ends within
    the 10 s `switchboard stop` waits for. Fails without ``HostServer``: a host had to copy
    ``BrokerServer``'s drain, its grace and its SSE switch, and one that left any out cut the waits or never
    ended."""
    monkeypatch.setattr(restarts, "DRAIN_S", 0.3)
    caplog.set_level(logging.INFO, logger="switchboard.broker")
    host = TwoApps(tmp_path).start()
    clients: list[socket.socket] = []
    try:

        async def scenario() -> tuple[list[Any], float]:
            opened = [await open_wait(host, name) for name in NAMES]
            try:
                clients.extend(host.start_download(name) for name in NAMES)
                await asyncio.to_thread(
                    until, lambda: host.paused_writes() == len(NAMES), "the downloads never filled"
                )
                began = time.monotonic()
                assert await asyncio.to_thread(call_sync, host.paths[NAMES[0]].sock, "sys.stop", {}) == {}
                await asyncio.to_thread(host.thread.join, CEILING_S)
                took = time.monotonic() - began
                answers = await asyncio.gather(*(w for _, w in opened), return_exceptions=True)
                return answers, took
            finally:
                for agent, _ in opened:
                    await agent.close()

        answers, took = asyncio.run(scenario())
    finally:
        for c in clients:
            c.close()
        host.end()
    assert not host.thread.is_alive(), "the stop never ended"
    assert host.error is None, repr(host.error)
    assert took < daemon.STOP_WAIT_S, f"the stop took {took:.1f} s"
    for answer in answers:
        assert isinstance(answer, dict), repr(answer)
        assert answer["ok"] is False and answer["code"] == "restarting", answer
        assert answer["error"] == RESTART_MESSAGE
    for name in NAMES:
        assert f"switchboard-app:{name}" in caplog.text, caplog.text
        assert not host.paths[name].sock.exists() and ping(host.paths[name].sock) is None
    assert "(cancelled requests)" in caplog.text, caplog.text  # the stop's timing line says it cancelled


def test_only_the_stuck_app_is_named_and_its_owner_task_carries_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Of two apps behind one ``HostServer``, only one has a download stuck in its drain: the warning that
    the drain cancelled work names that app's owner task, and the other app is in no log line. Each app's
    owner task is named for its app. Fails when every owner task is ``switchboard-app`` (as before #1048),
    which left a host with several apps unable to tell whose stop was stuck."""
    monkeypatch.setattr(restarts, "DRAIN_S", 0.3)
    caplog.set_level(logging.WARNING, logger="switchboard.broker")
    host = TwoApps(tmp_path).start()
    stuck, clean = NAMES
    client = host.start_download(stuck)
    try:

        async def owners() -> set[str]:
            return {t.get_name() for t in asyncio.all_tasks() if t.get_name().startswith("switchboard-app")}

        assert host.loop is not None
        names = asyncio.run_coroutine_threadsafe(owners(), host.loop).result(10)
        assert names == {f"switchboard-app:{n}" for n in NAMES}, names
        until(lambda: host.paused_writes() == 1, "the download never filled")
    finally:
        try:
            host.end()  # while the client still holds the download, so the drain finds it stuck
        finally:
            client.close()
    assert host.error is None, repr(host.error)
    stuck_lines = [r.getMessage() for r in caplog.records if "still running" in r.getMessage()]
    assert len(stuck_lines) == 1 and f"switchboard-app:{stuck}" in stuck_lines[0], stuck_lines
    assert f"switchboard-app:{clean}" not in caplog.text, caplog.text


def test_an_apps_name_defaults_to_its_homes(tmp_path: Path) -> None:
    """A runner given no name is named for its home's directory, so the standalone server's one app is
    named too. Fails if the name is dropped or left as the old fixed ``switchboard-app``."""
    app = create_app(Paths.from_home(tmp_path / "team-a"), Config(human_name="alice"))
    assert AppRunner(app).task_name == "switchboard-app:team-a"
    assert AppRunner(app, name="x" * 500).name == "x" * 80
