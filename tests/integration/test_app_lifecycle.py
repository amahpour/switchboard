"""A built app's lifecycle, run from outside uvicorn (DESIGN.md §3.2, #1020).

A host runs a broker with its own HTTP server and an ``AppRunner``: start, begin shutdown, drain, close.
These tests hold work open across a stop (a WebSocket, an agent's ``wait()``, an HTTP request, an RPC
handler, an MCP SessionEnd and a call's task) and check that each one is waited for or ended cleanly,
and that nothing reaches the store after the lifespan closes it. The last ones stop the standalone server
(``BrokerServer``) with a download open, and a call whose joinly holds its join and its leave.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import fcntl
import json
import os
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from conftest import InProcBroker, cookie_of, ws_connect
from fakes.fake_agent import FakeAgent
from fakes.fake_joinly import FakeJoinly, tiny_png
from pg_suite import raw_db
from starlette.responses import FileResponse
from websockets.exceptions import ConnectionClosed, WebSocketException

from switchboard.broker import restarts
from switchboard.broker import rpc as rpc_mod
from switchboard.broker.app import create_app
from switchboard.broker.daemon import loopback_listener
from switchboard.broker.lifecycle import AppRunner
from switchboard.broker.peer import AllowAllHumans
from switchboard.broker.rpc import MethodSpec
from switchboard.config import Config, MeetingCfg
from switchboard.mcp.client import call_sync, ping
from switchboard.paths import Paths

DRAIN_S = 1.0  # what the tests give a drain: a request still held then is cancelled
CEILING_S = 30.0  # how long a test waits for what takes a second or two, so a loaded machine still passes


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

    def __init__(
        self, home: Path, *, on_stop: Callable[[], None] | None = None, cfg: Config | None = None
    ) -> None:
        self.paths = Paths.from_home(home)
        self.late: list[str] = []
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="host", daemon=True)
        self.thread.start()
        self.tcp = loopback_listener(0)
        self.port = self.tcp.getsockname()[1]
        self.app = create_app(
            self.paths,
            cfg or Config(human_name="alice"),
            AllowAllHumans(),
            True,
            port=self.port,
            on_stop=on_stop,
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
    if state.store.backend == "sqlite":  # on Postgres, Opened.close() disposes of the engine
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


def until(cond: Callable[[], bool], what: str) -> None:
    """Wait for ``cond`` (an event in another thread), up to CEILING_S."""
    deadline = time.monotonic() + CEILING_S
    while not cond():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


# ---------------------------------------------------- the standalone server's stop, with a download open
DOWNLOAD = 64 << 30  # more than a test reads before the drain is up; sparse, so the file takes no room


def download_server(home: Path, monkeypatch: pytest.MonkeyPatch) -> InProcBroker:
    """The standalone server (``BrokerServer``, as `switchboard start` runs it) with a short drain and a
    large download at ``/test-download``, sent as attachments and backups are (``FileResponse``)."""
    monkeypatch.setattr(restarts, "DRAIN_S", 0.3)
    big = home / "big.bin"
    with open(big, "wb") as f:
        f.truncate(DOWNLOAD)
    b = InProcBroker(home).start()

    async def download() -> FileResponse:
        return FileResponse(big, media_type="application/octet-stream")

    b.app.add_api_route("/test-download", download)
    return b


def start_download(b: InProcBroker, rcvbuf: int | None = None) -> socket.socket:
    """A raw client that asks for the download. A small ``rcvbuf`` fills after a few kilobytes."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if rcvbuf is not None:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
    s.connect(("127.0.0.1", b.port))
    s.sendall(f"GET /test-download HTTP/1.1\r\nHost: switchboard.localhost:{b.port}\r\n\r\n".encode())
    return s


def writes_paused(b: InProcBroker) -> bool:
    """Whether uvicorn paused its writes to a client because the client stopped reading: the transport's
    buffer is past its high-water mark (uvicorn's ``FlowControl``), so the response's next ``send`` waits."""

    async def check() -> bool:
        conns = b.server.server_state.connections
        return any(getattr(getattr(c, "flow", None), "write_paused", False) for c in conns)

    assert b.loop is not None
    return asyncio.run_coroutine_threadsafe(check(), b.loop).result(10)


def stop_server(b: InProcBroker) -> None:
    """Stop the standalone server as ``sys.stop`` and SIGTERM do, and see the stop end, cleanly."""
    b.server.should_exit = True
    b.thread.join(CEILING_S)
    assert not b.thread.is_alive(), "the stop never ended"
    assert b.error is None, repr(b.error)


def test_a_stop_ends_when_a_client_stopped_reading_a_download(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client starts a large download, stops reading once its socket fills and keeps the connection open;
    the standalone server's stop still ends (#1036). Before, the drain cancelled the download, then uvicorn
    waited for that connection with no limit (asyncio holds a transport's close until its buffer is sent),
    so `switchboard stop` gave up at 10 s and the old broker kept running, and kept its home's lock."""
    b = download_server(tmp_home, monkeypatch)
    client = start_download(b, rcvbuf=4096)
    try:
        until(lambda: writes_paused(b), "the download never filled the client's socket")
        stop_server(b)
    finally:
        client.close()
        b.stop()


def test_a_download_the_stop_cuts_ends_its_connection_and_the_stop_ends_cleanly(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A download still being read when the drain's time is up is cut: the client gets the end of the
    connection before the Content-Length it was promised, and the server stops cleanly (#1036). Before, the
    gate sent an empty last body. h11 refused it (too little data for the Content-Length) and left the
    connection open, so either uvicorn's own shutdown failed on it (``LocalProtocolError``) or the client
    waited for the rest for good."""
    b = download_server(tmp_home, monkeypatch)
    client = start_download(b)
    try:
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = client.recv(65536)
            assert chunk, "the download never started"
            head += chunk
        header, _, rest = head.partition(b"\r\n\r\n")
        assert f"content-length: {DOWNLOAD}".encode() in header.lower()
        body = [len(rest)]
        ended = threading.Event()

        def read() -> None:
            try:
                while chunk := client.recv(1 << 20):
                    body[0] += len(chunk)
            except OSError:
                return  # this test closed the socket: not an end the server sent
            ended.set()

        reader = threading.Thread(target=read, name="download-reader", daemon=True)
        reader.start()
        until(lambda: body[0] > 1 << 20, "the download never got going")
        stop_server(b)
        assert ended.wait(CEILING_S), "the client never saw the cut download's connection end"
        assert body[0] < DOWNLOAD
    finally:
        client.close()
        b.stop()


# ------------------------------------------------------ a call still running at a stop, with joinly stalled
END_NOTICE = "The call ended because the broker stopped."


@pytest.mark.parametrize("protocol_held", [False, True], ids=["leave-held", "cancel-and-delete-held-too"])
def test_a_call_still_running_at_a_stop_has_its_end_written_once_before_the_store_closes(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch, protocol_held: bool
) -> None:
    """A call stalled in its join (joinly does not answer it) is still running LEAVE_WAIT_S into a stop. The
    stop writes its end and its notice itself, once, while the store is open, then cancels it and gives it at
    most CANCEL_JOIN_S to leave. The call still tries to leave against a joinly that holds the leave too,
    and in the second case also the protocol's cancellation notifications and the session's DELETE, as an
    endpoint or a proxy that stopped answering does: the MCP library's own waits on the way out (a courtesy
    cancel of up to 5 s queued behind the held POST) then make the call outlast the stop's wait. Either way
    the stop ends within its bound, and the call, let finish once the store has closed, touches nothing
    (#1036). Before, the call's own ``finally`` wrote its end; with the protocol held it ran after the store
    had closed, so the end and its notice were lost to a closed connection. The call ``hold_work`` plants
    ends in a synchronous ``finally``, so it can't see this."""
    from switchboard.meeting import bridge

    monkeypatch.setattr(bridge, "LEAVE_WAIT_S", 0.5)
    joinly = FakeJoinly().start()
    joinly.hold_join = joinly.hold_leave = True
    joinly.hold_protocol = protocol_held
    meeting = MeetingCfg(joinly_url=joinly.url, transcriber="whisper")
    host = Host(tmp_home, cfg=Config(human_name="alice").replace(meeting=meeting)).start()
    ends: list[int] = []  # every call's end the store was asked to write, by meeting id
    try:
        store = host.state.store
        end_meeting = store.end_meeting

        def counted(meeting_id: int, error: str | None) -> None:
            ends.append(meeting_id)
            end_meeting(meeting_id, error)

        host.on_loop(setattr, store, "end_meeting", counted)
        web = host.web_client()
        headers = {"Origin": host.origin, "X-Switchboard": "1", "Content-Type": "application/json"}
        assert web.post("/api/rooms", json={"name": "#build"}, headers=headers).status_code == 200
        said = web.post(
            "/api/rooms/build/command", json={"text": "/meeting https://zoom.us/j/555"}, headers=headers
        )
        assert said.status_code == 200, said.text
        web.close()
        until(lambda: joinly.join_attempts == 1, "the call never asked joinly to join")
        began = time.monotonic()
        assert host.stop() is True
        took = time.monotonic() - began
        bound = DRAIN_S + bridge.LEAVE_WAIT_S + bridge.CANCEL_JOIN_S + 5.0  # 5 s for the rest of the teardown
        assert took < bound, f"the stop took {took:.1f} s"
        if protocol_held:
            assert joinly.held_cancels >= 1  # the join's cancellation was held: the case is what it says
        else:
            assert joinly.leave_attempts == 1  # the cancelled call still tried to leave
        # the store is closed now: let joinly answer, and see the call finish unwinding
        joinly.release_protocol()
        joinly.release_leave()
        joinly.release_join()
        until(lambda: not host.on_loop(lambda: bool(host.state.meetings._tasks)), "the call never ended")
    finally:
        host.end()
        joinly.release_protocol()
        joinly.release_leave()
        joinly.release_join()
        joinly.stop()
    assert host.late == [], f"the store was used after it closed: {host.late}"
    con = raw_db(host.paths.db)  # the stopped home's database, on either engine
    try:
        rows = con.execute("SELECT id, state FROM meetings").fetchall()
        notices = [t for (t,) in con.execute("SELECT text FROM messages WHERE kind = 'notice'")]
    finally:
        con.close()
    assert [state for _, state in rows] == ["ended"], rows
    assert ends == [rows[0][0]], ends  # the end was written once
    assert notices.count(END_NOTICE) == 1, notices  # and its notice once


class StalledJoinly:
    """In place of the bridge's joinly client: it joins at once, then holds ``speak_text``,
    ``get_video_snapshot`` and ``leave_meeting`` until ``go``, cancelled or not. That is the worst an MCP
    library can do on the way out: a call, its speech and its snapshot go on after the stop for as long as
    it likes, and only the bridge itself keeps them off the store."""

    def __init__(self) -> None:
        from switchboard.meeting import joinly

        self.handler = joinly.Updates()
        self.go = asyncio.Event()
        self.held: set[str] = set()  # the calls being held, by tool name
        self.segments: list[dict[str, Any]] = []
        self.session = SimpleNamespace(subscribe_resource=self._subscribe)

    async def __aenter__(self) -> StalledJoinly:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def _subscribe(self, uri: str) -> None:
        return None

    async def list_tools(self) -> list[Any]:
        return [SimpleNamespace(name="speak_text", inputSchema={"properties": {"text": {}}})]

    async def read_resource(self, uri: str) -> str:
        return json.dumps({"segments": self.segments})

    async def call_tool(self, name: str, args: dict[str, Any], timeout: float | None = None) -> Any:
        if name == "join_meeting":
            return SimpleNamespace(data="joined", content=[])
        if name == "transcription_status":
            return SimpleNamespace(data=json.dumps({"ok": True, "reason": "on"}), content=[])
        self.held.add(name)
        while not self.go.is_set():
            with contextlib.suppress(asyncio.CancelledError):  # a cancel is not answered, only go is
                await self.go.wait()
        if name == "get_video_snapshot":
            picture = base64.b64encode(tiny_png()).decode()
            return SimpleNamespace(content=[SimpleNamespace(type="image", data=picture)])
        return SimpleNamespace(data="Finished speaking.", content=[])


def test_a_live_calls_speech_snapshot_and_line_still_going_at_a_stop_touch_no_store_after_it_closes(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the stop, a live call is speaking an agent's ``@call`` line and taking the snapshot a line on the
    call asked for, and joinly answers neither, nor the leave, whether they are cancelled or not. The stop
    writes the call's end once while the store is open and ends within its bound. Let go once the store has
    closed, the speech, the snapshot, the line waiting for it and the call's own end all go on, and touch
    nothing: no notice, no frame for the bar, no snapshot file or card, no line (#1036). Before, each of
    them wrote to the closed store."""
    from switchboard.meeting import bridge, joinly

    monkeypatch.setattr(bridge, "LEAVE_WAIT_S", 0.5)
    # what is held never ends by itself, so the stop's wait for it always runs out: no use waiting long
    monkeypatch.setattr(bridge, "CANCEL_JOIN_S", 1.0)
    stub = StalledJoinly()
    monkeypatch.setattr(joinly, "open_client", lambda url, header: (stub, stub.handler))
    meeting = MeetingCfg(joinly_url="http://127.0.0.1:9/mcp/")
    cfg = Config(human_name="alice").replace(meeting=meeting)
    cfg = cfg.with_delivery(quiet_s=0.0, max_hold_s=0.0, unaddressed_hold_s=0.0, rate_limit_s=0.0)
    host = Host(tmp_home, cfg=cfg).start()
    ends: list[int] = []
    line = "claude-1, look at the screen"

    def live() -> Any:
        return next(iter(host.state.meetings._live.values()), None)

    async def scenario() -> tuple[float, asyncio.Task[None]]:
        web = await asyncio.to_thread(host.web_client)
        headers = {"Origin": host.origin, "X-Switchboard": "1", "Content-Type": "application/json"}

        def command(text: str) -> None:
            r = web.post("/api/rooms/build/command", json={"text": text}, headers=headers)
            assert r.status_code == 200, r.text

        assert (
            await asyncio.to_thread(web.post, "/api/rooms", json={"name": "#build"}, headers=headers)
        ).is_success
        agent = await FakeAgent(host.paths.home, "speaker").start()
        try:
            await agent.join("#build", "claude-1")
            await asyncio.to_thread(command, "/meeting https://zoom.us/j/555")
            await asyncio.to_thread(until, lambda: host.on_loop(live) is not None, "the call never went live")
            await asyncio.to_thread(command, "/meeting voice on")
            assert (await agent.say("#build", "@call the build is green")).get("posted_id")
            await asyncio.to_thread(until, lambda: "speak_text" in stub.held, "the line was never spoken")
            speech = host.on_loop(lambda: live().worker)

            def hear() -> None:
                stub.segments.append(
                    {"text": line, "start": 0.0, "end": 1.0, "speaker": "bob", "role": "participant"}
                )
                stub.handler.updated.set()

            host.on_loop(hear)
            await asyncio.to_thread(until, lambda: "get_video_snapshot" in stub.held, "the line never asked")
            web.close()
            began = time.monotonic()
            assert await asyncio.to_thread(host.stop) is True
            return time.monotonic() - began, speech
        finally:
            await agent.close()

    try:
        store = host.state.store
        end_meeting = store.end_meeting

        def counted(meeting_id: int, error: str | None) -> None:
            ends.append(meeting_id)
            end_meeting(meeting_id, error)

        host.on_loop(setattr, store, "end_meeting", counted)
        took, speech = asyncio.run(scenario())
        assert took < DRAIN_S + bridge.LEAVE_WAIT_S + bridge.CANCEL_JOIN_S + 5.0, (
            f"the stop took {took:.1f} s"
        )
        host.on_loop(stub.go.set)  # the store is closed: let everything that was held go on
        until(lambda: host.on_loop(lambda: not host.state.meetings._tasks), "the call never ended")
        until(lambda: host.on_loop(speech.done), "the speech never ended")
    finally:
        host.end()
    assert host.late == [], f"the store was used after it closed: {host.late}"
    con = raw_db(host.paths.db)  # the stopped home's database, on either engine
    try:
        rows = con.execute("SELECT id, state FROM meetings").fetchall()
        notices = [t for (t,) in con.execute("SELECT text FROM messages WHERE kind = 'notice'")]
        posted = [t for (t,) in con.execute("SELECT text FROM messages WHERE sender_kind = 'meeting'")]
        files = con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    finally:
        con.close()
    assert [state for _, state in rows] == ["ended"], rows
    assert ends == [rows[0][0]], ends  # the end was written once
    assert notices.count(END_NOTICE) == 1, notices
    assert posted == [] and files == 0, (posted, files)  # the line and its snapshot stayed off the store
