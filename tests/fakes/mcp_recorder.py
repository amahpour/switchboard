"""A stand-in MCP server over HTTP that records every request (DESIGN.md §49.19, #1178).

``tests/integration/test_codex_two_servers.py`` points the two-servers bridge at these to see exactly
what each origin was sent: which token, which tool, which session it was deleted with. It speaks just enough
of Streamable HTTP for the bridge (``initialize``, ``tools/list``, ``tools/call`` and a ``DELETE``), and can
answer a redirect, or an error status whose body holds a marker the bridge must never repeat.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from fakes.serving import STOP_POLL_S

RAW_MARKER = "RAW-UPSTREAM-TEXT-7f3a"  # the body of a failing answer: it must never reach Codex


class Recorder:
    def __init__(
        self,
        name: str,
        *,
        mode: str = "ok",
        hook_text: str = "{}",
        redirect_to: str = "",
        hook_delay_s: float = 0.0,
    ) -> None:
        self.name = name
        self.mode = mode  # "ok" | "redirect" | an error status, such as "500" (a test may change it mid-run)
        self.hook_text = hook_text  # what the hook tool answers with
        self.redirect_to = redirect_to
        self.hook_delay_s = hook_delay_s  # how long a call of the hook tool takes to answer
        self.closing = threading.Event()  # set on exit, so a delayed answer doesn't hold the server
        self.requests: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.sessions: list[str] = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a: Any) -> None:  # silence
                pass

            def _send(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_DELETE(self) -> None:
                with outer.lock:
                    outer.requests.append(
                        {
                            "method": "DELETE",
                            "path": self.path,
                            "headers": dict(self.headers.items()),
                            "body": None,
                        }
                    )
                    outer.deleted.append(self.headers.get("Mcp-Session-Id", ""))
                self._send(200)

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw) if raw else {}
                with outer.lock:
                    outer.requests.append(
                        {
                            "method": "POST",
                            "path": self.path,
                            "headers": dict(self.headers.items()),
                            "body": body,
                        }
                    )
                if outer.mode.isdigit():
                    self._send(int(outer.mode), RAW_MARKER.encode())
                    return
                if outer.mode == "redirect":
                    self._send(307, b"", {"Location": outer.redirect_to})
                    return
                method, rid = body.get("method"), body.get("id")
                if rid is None:
                    self._send(202)
                    return
                hdrs = {"Content-Type": "application/json"}
                if method == "initialize":
                    sid = f"{outer.name}-session-{len(outer.sessions) + 1}"
                    outer.sessions.append(sid)
                    hdrs["Mcp-Session-Id"] = sid
                    result: dict[str, Any] = {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": outer.name, "version": "1"},
                    }
                elif method == "tools/list":
                    tools = [
                        {"name": n, "description": f"{n} on {outer.name}", "inputSchema": {"type": "object"}}
                        for n in ("say", "read", "hook")
                    ]
                    result = {"tools": tools}
                elif method == "tools/call":
                    params = body.get("params", {})
                    if params.get("name") == "hook" and outer.hook_delay_s:
                        outer.closing.wait(outer.hook_delay_s)
                    text = (
                        outer.hook_text
                        if params.get("name") == "hook"
                        else f"{params.get('name')} done on {outer.name}"
                    )
                    result = {"content": [{"type": "text", "text": text}]}
                else:
                    result = {}
                self._send(200, json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}).encode(), hdrs)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": STOP_POLL_S}, daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "Recorder":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.closing.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(10)

    def posts(self) -> list[dict[str, Any]]:
        with self.lock:
            return [r for r in self.requests if r["method"] == "POST"]

    def calls(self, tool: str) -> list[dict[str, Any]]:
        """The ``tools/call`` bodies for one tool."""
        return [
            r["body"]["params"]
            for r in self.posts()
            if r["body"].get("method") == "tools/call" and r["body"]["params"].get("name") == tool
        ]
