"""The Codex plugin's Windows approval hook, run the way Codex runs it (#1206, DESIGN.md §49.9, §11 item 2).

Codex runs a hook's ``commandWindows`` as ``%COMSPEC% /C "<command>"`` with ``PLUGIN_ROOT`` set.
This test runs that exact string through real cmd.exe and Windows PowerShell 5.1 against a local server that
answers with an allow decision. Only the ``Windows foreground broker`` CI job runs it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows")

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugins" / "codex"
TOKEN = "sbat_" + "a1" * 20
ALLOW = {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}}


class Allow(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        self.server.seen.append(  # type: ignore[attr-defined]
            {"path": self.path, "body": body, "auth": self.headers.get("authorization", "")}
        )
        data = json.dumps(ALLOW).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


def test_the_windows_approval_hook_reports_and_prints_nothing() -> None:
    """cmd.exe /C with hooks.json's ``commandWindows`` (one more pair of quotes around it, as Codex does)
    sends exactly one report with the bearer token, and prints nothing whatever the server's allow says.
    Fails if the .cmd or the script is not found, prints, exits non-zero, or sends more than the session."""
    hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())
    [hook] = hooks["hooks"]["PermissionRequest"][0]["hooks"]
    payload = json.loads(
        (ROOT / "tests" / "fixtures" / "payloads" / "codex" / "PermissionRequest.json").read_text()
    )
    payload = {k: v for k, v in payload.items() if not k.startswith("_")}
    server = ThreadingHTTPServer(("127.0.0.1", 0), Allow)
    server.seen = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    env = {
        **os.environ,
        "PLUGIN_ROOT": str(PLUGIN),
        "SWITCHBOARD_URL": f"http://127.0.0.1:{server.server_address[1]}/",
        "SWITCHBOARD_AGENT_TOKEN": TOKEN,
    }
    try:
        # a raw command line, not an argument list: Python would re-quote the inner quotes
        r = subprocess.run(
            'cmd.exe /C "' + hook["commandWindows"] + '"',
            input=json.dumps(payload).encode(),
            capture_output=True,
            timeout=60,
            env=env,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(10)
    assert (r.returncode, r.stdout, r.stderr) == (0, b"", b"")
    [seen] = server.seen  # type: ignore[attr-defined]
    assert seen["path"] == "/mcp/event" and seen["auth"] == f"Bearer {TOKEN}"
    assert json.loads(seen["body"]) == {
        "harness": "codex",
        "event": "PermissionRequest",
        "session_id": payload["session_id"],
    }
