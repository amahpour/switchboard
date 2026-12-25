"""Stand-ins for Antigravity CLI (``agy``) in the tests of its plugin (DESIGN.md §49.20, #1246).

``AgyHome`` is the part of agy's data folder the plugin's script touches: the plugin installed under
``<home>/.gemini/config/plugins/switchboard`` with the values its person entered in
``<home>/.gemini/config/config.json``, the conversations' folders under ``antigravity-cli/brain``, and
``antigravity-cli/history.jsonl``. ``AgyHome.popen`` runs the script as agy does: through ``sh``, with the
plugin's folder as the working directory and ``PLUGIN_ROOT`` and ``PLUGIN_DATA`` in its environment, the
recorded payload on stdin. ``Stub`` is a broker that records what it is sent and answers what the test says.

The payloads are the ones agy 1.6.4 sent (``tests/fixtures/payloads/antigravity/``), with the folders put
where this home is."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from conftest import child_env

from fakes.serving import STOP_POLL_S

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures" / "payloads" / "antigravity"
PLUGIN = ROOT / "plugins" / "antigravity"
SID = "00000000-0000-4000-8000-0000000b1001"
SUB = "00000000-0000-4000-8000-0000000b1002"
SERVER = "switchboard_switchboard"
SECOND = "switchboard-2"  # the entry a person adds with ``agy mcp add`` for a second switchboard (#1252)
COMMAND = (
    "exec python3 lib/hook.py"  # hooks.json's command, as agy runs it (through sh, in the plugin's folder)
)


def recorded(name: str) -> dict[str, Any]:
    """A recorded payload, without the fixture's own ``_`` notes."""
    p = json.loads((FIX / name).read_text())
    return {k: v for k, v in p.items() if not k.startswith("_")}


class AgyHome:
    """agy's data folders in a temp directory, with the plugin installed and turned on."""

    def __init__(self, root: Path, url: str | None, token: str | None = "sbat_" + "a" * 43) -> None:
        self.root = root
        self.gemini = root / "agy-home" / ".gemini"
        self.config_dir = self.gemini / "config"
        self.plugin = self.config_dir / "plugins" / "switchboard"
        self.data = self.gemini / "antigravity-cli"
        self.history = self.data / "history.jsonl"
        self.plugin_data = root / "plugin-data"
        shutil.copytree(PLUGIN, self.plugin, ignore=shutil.ignore_patterns("__pycache__"))
        self.token = token
        if url is not None:
            self.write_config(url, token)

    def write_config(self, url: str, token: str | None) -> None:
        """What agy writes when its person turns the plugin on and fills its variables in."""
        variables = {"SWITCHBOARD_AGENT_TOKEN": token, "SWITCHBOARD_URL": url}
        server = {SERVER: {"variables": variables}}
        text = json.dumps({"plugins": {"switchboard": {"enabled": True, "mcp": server}}})
        (self.config_dir / "config.json").write_text(text)

    def add_second(self, url: str, token: str = "sbat_" + "b" * 43, /, **changes: Any) -> None:
        """What ``agy mcp add --header "Authorization: Bearer <token>" switchboard-2 <url>/mcp`` writes (agy
        1.6.4), with ``changes`` to the entry (a value of None takes the key out)."""
        entry = {
            "disabled": False,
            "headers": {"Authorization": f"Bearer {token}"},
            "serverUrl": f"{url}/mcp",
            **changes,
        }
        entry = {k: v for k, v in entry.items() if v is not None}
        (self.config_dir / "mcp_config.json").write_text(json.dumps({"mcpServers": {SECOND: entry}}))

    def brain(self, sid: str = SID) -> Path:
        return self.data / "brain" / sid

    def messages(self, sid: str = SID) -> Path:
        return self.brain(sid) / ".system_generated" / "messages"

    def payload(self, name: str, **changes: Any) -> dict[str, Any]:
        """A recorded payload with its folders in this home (the conversation's own, whatever its id)."""
        p = recorded(name)
        for key in ("conversationId", "rootConversationId"):
            if key in changes:
                p[key] = changes[key]
        p["artifactDirectoryPath"] = str(self.brain(p["conversationId"]))
        p["transcriptPath"] = str(self.brain(p["conversationId"]) / ".system_generated" / "logs" / "t.jsonl")
        p.update(changes)
        return p

    # ------------------------------------------------------------ what agy writes
    def type_prompt(self, text: str, sid: str = SID, timestamp: int | float | None = None) -> None:
        """A line in history.jsonl, as agy appends when its person submits a prompt."""
        import time

        self.data.mkdir(parents=True, exist_ok=True)
        row = {"conversationId": sid, "display": text, "timestamp": timestamp or int(time.time() * 1000)}
        with open(self.history, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def append_raw(self, raw: str) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        with open(self.history, "a", encoding="utf-8") as f:
            f.write(raw)

    def leave_message(self, sid: str = SID, name: str = "m1.json") -> Path:
        """A marker in the conversation's ``messages/undelivered/`` folder (Alt+M, a subagent's report)."""
        folder = self.messages(sid) / "undelivered"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text("{}")
        return path

    def sent_message(self, sid: str = SID, name: str = "m0.json", sender: str = "user") -> Path:
        """A message agy sent mid-turn: a file in ``messages/`` itself, from the person (``user``), from agy
        (``system``) or from a subagent (its conversation's id)."""
        folder = self.messages(sid)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text(json.dumps({"sender": sender}))
        return path

    def turn_file(self, sid: str = SID) -> Path:
        """Where the script keeps the time this conversation's turn began (PLUGIN_DATA, named by a hash)."""
        return self.plugin_data / "turns" / hashlib.sha256(sid.encode()).hexdigest()[:32]

    # ------------------------------------------------------------ running the script
    def env(self, **extra: str) -> dict[str, str]:
        base = {
            "PLUGIN_ROOT": str(self.plugin),
            "PLUGIN_DATA": str(self.plugin_data),
            "NO_PROXY": "switchboard.localhost,127.0.0.1",
        }
        return child_env(**{**base, **extra})

    def popen(self, p: dict[str, Any], **extra: str) -> subprocess.Popen[str]:
        """The script, started as agy starts a hook: ``sh -c`` of the hook's command, in the plugin's folder,
        with the payload on stdin (written and closed). The caller reads or kills it."""
        proc = subprocess.Popen(
            ["sh", "-c", COMMAND],
            cwd=self.plugin,
            env=self.env(**extra),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(p))
        proc.stdin.close()
        proc.stdin = None  # sent: communicate() on Python 3.13.5 flushes a closed one, and fails
        return proc

    def run(self, p: dict[str, Any], timeout: float = 30, **extra: str) -> str:
        """The script run to its end: what it printed (agy reads this)."""
        proc = self.popen(p, **extra)
        out, err = proc.communicate(timeout=timeout)
        assert proc.returncode == 0 and "Traceback" not in err, err  # nor in one of its threads
        return out


class Stub:
    """A broker that is only a recorder: every POST's path, headers and JSON body are kept, and the answer is
    the next of ``replies`` (a body, and what to say of how a held Stop ended), or ``{}``. A request whose
    body has ``wait_s`` is a held Stop: with ``hold`` set it waits until ``release`` is set (or the client
    goes). With ``hangs`` set every request does."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.replies: list[tuple[Any, str | None]] = []
        self.hold = False
        self.hangs = False
        self.redirect: str | None = None  # answer every request with a 302 to this address
        self.release = threading.Event()
        self.lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return None

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("content-length", 0))
                raw = self.rfile.read(n)
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                with stub.lock:
                    stub.requests.append(
                        {"path": self.path, "headers": dict(self.headers), "body": body, "raw": raw.decode()}
                    )
                    reply, park = stub.replies.pop(0) if stub.replies else ({}, None)
                if stub.hangs or (stub.hold and isinstance(body, dict) and "wait_s" in body):
                    stub.release.wait(30)
                data = json.dumps(reply).encode()
                if stub.redirect is not None:
                    self.send_response(302)
                    self.send_header("location", stub.redirect)
                    self.send_header("content-length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                if park is not None:
                    self.send_header("X-Switchboard-Park", park)
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": STOP_POLL_S}, daemon=True
        )
        self.thread.start()

    def bodies(self) -> list[dict[str, Any]]:
        with self.lock:
            return [r["body"] for r in self.requests]

    def count(self) -> int:
        with self.lock:
            return len(self.requests)

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
