"""Run on native Windows with Python 3.13 and the project installed."""

import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

import httpx


@unittest.skipUnless(sys.platform == "win32", "native Windows")
class WindowsBroker(unittest.TestCase):
    def test_lock(self):
        from switchboard.homelock import HomeBusy, HomeLock
        from switchboard.paths import Paths

        with tempfile.TemporaryDirectory() as tmp:
            paths = Paths(Path(tmp) / "home")
            paths.ensure()
            first = HomeLock.acquire(paths)
            try:
                with self.assertRaises(HomeBusy):
                    HomeLock.acquire(paths)
            finally:
                first.release()
            HomeLock.acquire(paths).release()

    def test_foreground(self):
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [sys.executable, "-m", "switchboard", "start", "--foreground", "--port", "0"]
            with subprocess.Popen(
                [*cmd, "--home", str(Path(tmp) / "home")],
                stdout=subprocess.PIPE,
                text=True,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            ) as proc:
                try:
                    assert proc.stdout
                    self.assertIn("broker pid", proc.stdout.readline())
                    link = urlsplit(proc.stdout.readline().strip())
                    self.assertEqual(link.hostname, "switchboard.localhost")
                    with httpx.Client(
                        base_url=f"http://127.0.0.1:{link.port}",
                        headers={"Host": link.netloc},
                        trust_env=False,
                    ) as client:
                        self.assertEqual(client.get("/healthz").status_code, 200)
                        self.assertEqual(client.get("/login?" + link.query).status_code, 303)
                        self.assertEqual(client.get("/api/agent-tokens").status_code, 200)
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                    proc.wait(timeout=20)
                finally:
                    if proc.poll() is None:
                        proc.kill()


if __name__ == "__main__":
    unittest.main()
