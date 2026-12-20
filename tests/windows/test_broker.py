"""Windows foreground regression tests (#1174, DESIGN.md §2).

Before the port, even importing the foreground daemon failed on fcntl.
Run with --confcutdir=tests/windows to exclude the Unix process fixtures.
"""

from __future__ import annotations

import os
import queue
import signal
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
