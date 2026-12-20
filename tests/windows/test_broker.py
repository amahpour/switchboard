"""Windows foreground regression tests (#1174, DESIGN.md §2).

Before the port, even importing the foreground daemon failed on fcntl.
Run with --confcutdir=tests/windows to exclude the Unix process fixtures.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows")


def test_lock(tmp_path: Path) -> None:
    """A second writer is refused until the first descriptor closes."""
    from switchboard.homelock import HomeBusy, HomeLock
    from switchboard.paths import Paths

    paths = Paths(tmp_path / "home")
    paths.ensure()
    first = HomeLock.acquire(paths)
    try:
        with pytest.raises(HomeBusy):
            HomeLock.acquire(paths)
    finally:
        first.release()
    HomeLock.acquire(paths).release()


def test_shared_home(tmp_path: Path) -> None:
    """A directory granting Everyone access cannot store broker secrets."""
    from switchboard.paths import UnsafePathError, ensure_private_dir

    home = ensure_private_dir(tmp_path / "home")
    everyone = "*S-1-1-0"  # by SID, so the name's language doesn't matter
    subprocess.run(["icacls", str(home), "/grant", f"{everyone}:(R)"], check=True, capture_output=True)
    try:
        with pytest.raises(UnsafePathError):
            ensure_private_dir(home)
    finally:
        subprocess.run(["icacls", str(home), "/remove:g", everyone], check=True, capture_output=True)
    ensure_private_dir(home)


# What a Windows child needs to start Python and open sockets, and nothing else: never a SWITCHBOARD_*
# setting, a store URL or a token from the parent (CLAUDE.md, "child_env"; tests/conftest.py's is Unix's).
CHILD_ENV = (
    "SYSTEMROOT",
    "WINDIR",
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "LOCALAPPDATA",
)
STARTUP_S = 60.0  # one deadline for each line the broker prints at startup


def child_env() -> dict[str, str]:
    return {k: v for k in CHILD_ENV if (v := os.environ.get(k))}


def lines_of(proc: subprocess.Popen[bytes]) -> tuple[queue.Queue[str | None], threading.Thread]:
    """Each line the child prints, and None at the end of its output. Windows has no ``select()`` for
    a pipe, so a thread reads the pipe's descriptor with ``os.read``, unbuffered, and the test waits on
    the queue with a deadline. The thread never touches the file object, so closing it can't wait on
    the thread (tests/REVIEW.md); the test still reaps the child first, which ends the read."""
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    q: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        buf = b""
        try:
            while chunk := os.read(fd, 4096):
                *done, buf = (buf + chunk).split(b"\n")
                for line in done:
                    q.put(line.decode("utf-8", "replace"))
        except OSError:
            pass  # the descriptor closed under the read: the output is over either way
        finally:
            q.put(None)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    return q, reader


def next_line(q: queue.Queue[str | None]) -> str:
    try:
        line = q.get(timeout=STARTUP_S)
    except queue.Empty:
        pytest.fail(f"the broker printed nothing for {STARTUP_S:.0f} s")
    if line is None:
        pytest.fail("the broker exited during startup")
    return line


def end(proc: subprocess.Popen[bytes], reader: threading.Thread) -> None:
    """Kill what is left of the child's tree, reap it, let the reader see the end, and only then close
    the pipe. ``Popen.kill`` neither waits nor reaches the tree, and ``Popen.__exit__`` closes stdout
    before it waits, so neither is used."""
    if proc.poll() is None:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)
    proc.wait(timeout=STARTUP_S)
    reader.join(timeout=STARTUP_S)
    assert proc.stdout is not None
    proc.stdout.close()


def test_foreground(tmp_path: Path) -> None:
    """Reach the real web app, redeem the printed link and stop the foreground process."""
    cmd = [sys.executable, "-m", "switchboard", "start", "--foreground", "--port", "0"]
    proc = subprocess.Popen(
        [*cmd, "--home", str(tmp_path / "home")],
        stdout=subprocess.PIPE,
        bufsize=0,
        env=child_env(),
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    out, reader = lines_of(proc)
    try:
        assert "broker pid" in next_line(out)
        link = urlsplit(next_line(out).strip())
        assert link.hostname == "switchboard.localhost"
        with httpx.Client(
            base_url=f"http://127.0.0.1:{link.port}",
            headers={"Host": link.netloc},
            trust_env=False,
        ) as client:
            assert client.get("/healthz").status_code == 200
            assert client.get("/api/agent-tokens").status_code == 401
            assert client.get("/login?" + link.query).status_code == 303
            assert client.get("/api/agent-tokens").status_code == 200
        proc.send_signal(signal.CTRL_BREAK_EVENT)
        proc.wait(timeout=20)
    finally:
        end(proc, reader)


def test_no_socket(capsys: pytest.CaptureFixture[str]) -> None:
    """Unsupported commands explain how to operate the foreground broker."""
    from switchboard.cli import main

    assert main(["start"]) != 0
    assert "--foreground" in capsys.readouterr().err
    assert main(["stop"]) != 0
    assert "Ctrl+C" in capsys.readouterr().err


# ---------------------------------------------------------------- the two-servers bridge (#1178, §49.19)
BRIDGE = Path(__file__).resolve().parents[2] / "plugins" / "codex" / "bin" / "two-servers.py"
THREAD = "00000000-0000-4000-8000-0000000000a1"


class Foreground:
    """A foreground broker on native Windows, signed in as its owner over the web API."""

    def __init__(self, home: Path) -> None:
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "switchboard",
                "start",
                "--foreground",
                "--port",
                "0",
                "--home",
                str(home),
            ],
            stdout=subprocess.PIPE,
            bufsize=0,
            env=child_env(),
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        self.out, self.reader = lines_of(self.proc)
        assert "broker pid" in next_line(self.out)
        link = urlsplit(next_line(self.out).strip())
        self.origin = f"http://{link.netloc}"
        self.client = httpx.Client(
            base_url=f"http://127.0.0.1:{link.port}",
            headers={"Host": link.netloc},
            trust_env=False,
            timeout=30.0,
        )
        assert self.client.get("/login?" + link.query).status_code == 303
        self.write = {"Origin": self.origin, "X-Switchboard": "1"}

    def token(self) -> str:
        r = self.client.post("/api/agent-tokens", json={"device": "laptop"}, headers=self.write)
        assert r.status_code == 200, r.text
        return str(r.json()["token"])

    def room(self, name: str) -> str:
        r = self.client.post("/api/rooms", json={"name": name}, headers=self.write)
        assert r.status_code == 200, r.text
        return str(r.json()["room"]["slug"])

    def say(self, slug: str, text: str) -> None:
        r = self.client.post(f"/api/rooms/{slug}/say", json={"text": text}, headers=self.write)
        assert r.status_code == 200, r.text

    def stop(self) -> None:
        self.client.close()
        try:
            if self.proc.poll() is None:
                self.proc.send_signal(signal.CTRL_BREAK_EVENT)
                self.proc.wait(timeout=20)
        finally:
            end(self.proc, self.reader)


def test_two_servers_bridge(tmp_path: Path) -> None:
    """Two foreground brokers and the bridge on native Windows: ``initialize`` and ``tools/list`` give both
    sets of tool names, and a message waiting on the second server comes back from the Stop, labelled.
    Fails if the bridge needs a POSIX module (``select`` on a pipe), can't start there, or can't reach a
    broker on Windows. It reads the child's pipe through a thread, as ``lines_of`` does.

    The bridge reaches each broker at ``switchboard.localhost:<port>``, the one Host a broker answers, and
    Windows doesn't resolve that name by itself: the CI job adds it to the hosts file, as a person running
    this file must."""
    try:
        socket.getaddrinfo("switchboard.localhost", None)
    except socket.gaierror:
        pytest.fail("switchboard.localhost doesn't resolve: add it to the hosts file as 127.0.0.1")
    first, second = Foreground(tmp_path / "one"), Foreground(tmp_path / "two")
    bridge: subprocess.Popen[bytes] | None = None
    reader: threading.Thread | None = None
    try:
        slug2 = second.room("#reviews")
        first.room("#reviews")
        env = child_env()
        env.update(
            SWITCHBOARD_URL=first.origin,
            SWITCHBOARD_AGENT_TOKEN=first.token(),
            SWITCHBOARD_URL_2=second.origin,
            SWITCHBOARD_AGENT_TOKEN_2=second.token(),
            SWITCHBOARD_LABEL="first",
            SWITCHBOARD_LABEL_2="second",
            NO_PROXY="127.0.0.1,localhost,switchboard.localhost",
        )
        wrap = r"""
import importlib.util, sys, traceback
spec = importlib.util.spec_from_file_location("two_servers", sys.argv[1])
mod = importlib.util.module_from_spec(spec); sys.modules["two_servers"] = mod; spec.loader.exec_module(mod)
orig = mod.Bridge._list
async def _list(up):
    try:
        return await orig(up)
    except BaseException as e:
        print("DIAG bridge _list", up.name, repr(e), "ctx", repr(e.__context__), file=sys.stderr, flush=True)
        if e.__context__ is not None:
            traceback.print_exception(e.__context__, file=sys.stderr)
        raise
mod.Bridge._list = staticmethod(_list)
orig_post = mod.Upstream._post
async def _post(self, body, read_s):
    try:
        return await orig_post(self, body, read_s)
    except BaseException as e:
        print("DIAG bridge _post", self.name, body.get("method"), repr(e), "ctx", repr(e.__context__), file=sys.stderr, flush=True)
        raise
mod.Upstream._post = _post
mod.main()
"""
        errlog = open(tmp_path / "bridge.err", "wb")  # noqa: SIM115
        bridge = subprocess.Popen(
            [sys.executable, "-c", wrap, str(BRIDGE)],
            stdin=subprocess.PIPE,
            stderr=errlog,
            stdout=subprocess.PIPE,
            bufsize=0,
            env=env,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        lines, reader = lines_of(bridge)
        assert bridge.stdin is not None
        ids = iter(range(1, 100))
        # DIAGNOSTIC (temporary, #1182): why tools/list fails on windows-latest
        import urllib.request

        print("DIAG getaddrinfo", socket.getaddrinfo("switchboard.localhost", None))
        print("DIAG proxies", urllib.request.getproxies())
        probe = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "probe"}}}
        for trust in (True, False):
            try:
                r = httpx.post(
                    first.origin + "/mcp", json=probe, trust_env=trust, timeout=10,
                    headers={"Authorization": "Bearer " + env["SWITCHBOARD_AGENT_TOKEN"],
                             "Accept": "application/json, text/event-stream",
                             "MCP-Protocol-Version": "2025-06-18"},
                )
                print("DIAG direct", trust, r.status_code, r.headers.get("content-type"), r.text[:300])
            except Exception as e:  # noqa: BLE001
                print("DIAG direct", trust, type(e).__name__, str(e)[:300])

        def ask(method: str, params: dict[str, object]) -> dict[str, object]:
            rid = next(ids)
            msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
            bridge.stdin.write(json.dumps(msg).encode() + b"\n")  # type: ignore[union-attr]
            while True:
                got = json.loads(next_line(lines))
                if got.get("id") == rid:
                    return got  # type: ignore[no-any-return]

        init = {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "codex-mcp-client"},
        }
        assert "result" in ask("initialize", init)
        probe_code = r"""
import asyncio, importlib.util, os, sys, traceback, httpx
spec = importlib.util.spec_from_file_location("two_servers", sys.argv[1])
mod = importlib.util.module_from_spec(spec); sys.modules["two_servers"] = mod; spec.loader.exec_module(mod)
url = mod.server_url(os.environ["SWITCHBOARD_URL"]); tok = os.environ["SWITCHBOARD_AGENT_TOKEN"]
async def raw():
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(30.0, connect=mod.CONNECT_S)) as c:
            r = await c.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": mod.PROTOCOL, "capabilities": {}, "clientInfo": {"name": "probe"}}},
                headers={"Authorization": "Bearer " + tok, "Accept": "application/json, text/event-stream",
                         "Content-Type": "application/json", "MCP-Protocol-Version": mod.PROTOCOL})
            print("DIAG raw", r.status_code, r.headers.get("content-type"), bool(r.headers.get("mcp-session-id")))
    except BaseException as e:
        print("DIAG raw exc", repr(e)); traceback.print_exc(file=sys.stdout)
async def up():
    u = mod.Upstream("primary", url, tok, "first")
    try:
        r = await u.request("tools/list", {}, 15.0); print("DIAG up ok", len(r.get("tools", [])))
    except BaseException as e:
        print("DIAG up exc", repr(e), repr(e.__context__)); traceback.print_exc(file=sys.stdout)
    finally:
        await u.close()
asyncio.run(raw()); asyncio.run(up())
def show(tag, res):
    for x in res:
        if isinstance(x, BaseException):
            print("DIAG", tag, "exc", repr(x), "ctx", repr(x.__context__), "cause", repr(x.__cause__))
            traceback.print_exception(x, file=sys.stdout)
        else:
            print("DIAG", tag, "ok", len(x))
async def both(a, b):
    try:
        return await asyncio.gather(mod.Bridge._list(a), mod.Bridge._list(b), return_exceptions=True)
    finally:
        await a.close(); await b.close()
a, b = mod.config()
show("outside", asyncio.run(both(a, b)))
async def inside():
    a, b = mod.config()
    return await both(a, b)
show("inside", asyncio.run(inside()))
"""
        for label, penv in (("child_env", env), ("full_env", {**os.environ, **env})):
            got = subprocess.run(
                [sys.executable, "-c", probe_code, str(BRIDGE)], env=penv, capture_output=True, timeout=60
            )
            out = (got.stdout + got.stderr).decode("utf-8", "replace").replace(env["SWITCHBOARD_AGENT_TOKEN"], "T")
            print("DIAG probe", label, got.returncode, out[:3000])
        listed = ask("tools/list", {})
        print("DIAG tools/list", json.dumps(listed)[:600])
        errlog.flush()
        print("DIAG bridge stderr", (tmp_path / "bridge.err").read_text("utf-8", "replace")[:4000])
        names = {t["name"] for t in listed["result"]["tools"]}  # type: ignore[index]
        assert {"join", "say", "second_join", "second_say"} <= names

        def call(tool: str, **arguments: object) -> str:
            params = {"name": tool, "arguments": arguments, "_meta": {"threadId": THREAD}}
            return str(ask("tools/call", params)["result"]["content"][0]["text"])  # type: ignore[index]

        call("second_join", room="#reviews", screen_name="codex-1")
        call("join", room="#reviews", screen_name="codex-1")
        call("second_read", room="#reviews")
        second.say(slug2, "@codex-1 hello from the second server")
        stop = call("hook", session_id=THREAD, event="Stop", wait_s="30")
        reply = json.loads(stop)
        assert reply["decision"] == "block" and "[switchboard server: second]" in reply["reason"]
        assert "hello from the second server" in reply["reason"]
    finally:
        try:
            if bridge is not None and reader is not None:
                if bridge.poll() is None:
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(bridge.pid)], capture_output=True, check=False
                    )
                bridge.wait(timeout=STARTUP_S)
                reader.join(timeout=STARTUP_S)
                for pipe in (bridge.stdin, bridge.stdout):
                    if pipe is not None:
                        pipe.close()
        finally:
            for b in (first, second):
                b.stop()
