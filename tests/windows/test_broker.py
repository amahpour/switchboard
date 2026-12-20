"""Windows foreground regression tests (#1174, DESIGN.md §2).

Before the port, even importing the foreground daemon failed on fcntl.
Run with --confcutdir=tests/windows to exclude the Unix process fixtures.
"""

from __future__ import annotations

import signal
import subprocess
import sys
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
    import win32security as sec

    from switchboard.paths import UnsafePathError, ensure_private_dir

    home = ensure_private_dir(tmp_path / "home")
    info = sec.DACL_SECURITY_INFORMATION
    original = sec.GetFileSecurity(str(home), info)
    shared = sec.GetFileSecurity(str(home), info)
    acl = shared.GetSecurityDescriptorDacl()
    acl.AddAccessAllowedAce(sec.ACL_REVISION, 1, sec.ConvertStringSidToSid("S-1-1-0"))
    shared.SetSecurityDescriptorDacl(True, acl, False)
    try:
        sec.SetFileSecurity(str(home), info, shared)
        with pytest.raises(UnsafePathError):
            ensure_private_dir(home)
    finally:
        sec.SetFileSecurity(str(home), info, original)


def test_foreground(tmp_path: Path) -> None:
    """Reach the real web app, redeem the printed link and stop the foreground process."""
    cmd = [sys.executable, "-m", "switchboard", "start", "--foreground", "--port", "0"]
    with subprocess.Popen(
        [*cmd, "--home", str(tmp_path / "home")],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    ) as proc:
        try:
            assert proc.stdout
            assert "broker pid" in proc.stdout.readline()
            link = urlsplit(proc.stdout.readline().strip())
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
            if proc.poll() is None:
                proc.kill()


def test_no_socket(capsys: pytest.CaptureFixture[str]) -> None:
    """Unsupported commands explain how to operate the foreground broker."""
    from switchboard.cli import main

    assert main(["start"]) != 0
    assert "--foreground" in capsys.readouterr().err
    assert main(["stop"]) != 0
    assert "Ctrl+C" in capsys.readouterr().err
