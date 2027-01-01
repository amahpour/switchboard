"""The two-servers bridge as a real child process, driven over stdio the way Codex does (DESIGN.md §49.19).

``initialize``, ``tools/list``, tool calls and the hook tool's calls, one JSON-RPC message a line. The child's
pipe is read with ``select`` and ``os.read`` under a deadline, never a buffered read in a thread, and
the child is killed and reaped before its pipes close (tests/REVIEW.md). The bridge runs from the checkout
with the test interpreter, which has httpx: ``uv run --script`` would need the network.
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

BRIDGE = Path(__file__).resolve().parents[2] / "plugins" / "codex" / "bin" / "two-servers.py"
READ_S = 60.0  # a ceiling for a loaded runner, not a wait: reads return when the line is there


class Bridge:
    def __init__(self, env: dict[str, str], log: Path, parent: tuple[str, ...] = ()) -> None:
        """``parent`` is the command that runs the bridge as its child, such as a stand-in Codex's."""
        self.log = log
        self.errfile = log.open("wb")
        self.proc = subprocess.Popen(
            [*parent, sys.executable, str(BRIDGE)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.errfile,
            env=env,
            start_new_session=True,
        )
        self.fd = self.proc.stdout.fileno()  # type: ignore[union-attr]
        self.buf = b""
        self.ids = 0
        self.got: dict[int, dict[str, Any]] = {}
        self.raw_out: list[bytes] = []

    def send(self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False) -> int:
        self.ids += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            msg["id"] = self.ids
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg).encode() + b"\n")
        self.proc.stdin.flush()
        return self.ids

    def _line(self, deadline: float) -> bytes:
        while b"\n" not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("the bridge said nothing before the deadline")
            ready, _, _ = select.select([self.fd], [], [], left)
            if ready:
                chunk = os.read(self.fd, 65536)
                if not chunk:
                    raise EOFError("the bridge closed its output")
                self.buf += chunk
        line, _, self.buf = self.buf.partition(b"\n")
        self.raw_out.append(line)
        return line

    def result(self, rid: int, timeout: float = READ_S) -> dict[str, Any]:
        """The response to request ``rid`` (others that arrive first are kept for their own ``result``)."""
        deadline = time.monotonic() + timeout
        while rid not in self.got:
            msg = json.loads(self._line(deadline))
            if "id" in msg:
                self.got[msg["id"]] = msg
        return self.got.pop(rid)

    def first_result(self, rids: list[int], timeout: float = READ_S) -> int:
        """Which of these requests is answered first; its ``result`` then has the answer."""
        deadline = time.monotonic() + timeout
        while not any(rid in self.got for rid in rids):
            msg = json.loads(self._line(deadline))
            if "id" in msg:
                self.got[msg["id"]] = msg
        return next(rid for rid in rids if rid in self.got)

    def request(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = READ_S
    ) -> dict[str, Any]:
        return self.result(self.send(method, params), timeout)

    def initialize(self) -> dict[str, Any]:
        res = self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "codex-mcp-client", "title": "Codex", "version": "0.158.0"},
            },
        )
        self.send("notifications/initialized", notify=True)
        return res

    def tools(self) -> list[str]:
        res = self.request("tools/list")
        return sorted(t["name"] for t in res["result"]["tools"])

    @staticmethod
    def meta(thread: str) -> dict[str, Any]:
        return {"threadId": thread, "sessionId": thread, "progressToken": 1}

    def send_call(self, tool: str, thread: str | None, **arguments: Any) -> int:
        params: dict[str, Any] = {"name": tool, "arguments": arguments}
        if thread is not None:
            params["_meta"] = self.meta(thread)
        return self.send("tools/call", params)

    def call(
        self, tool: str, thread: str | None, timeout: float = READ_S, **arguments: Any
    ) -> dict[str, Any]:
        """The tool result of a call: its text, or the error."""
        res = self.result(self.send_call(tool, thread, **arguments), timeout)
        return res["result"]

    @staticmethod
    def text(result: dict[str, Any]) -> str:
        return str(result["content"][0]["text"])

    def hook(self, thread: str, timeout: float = READ_S, **arguments: Any) -> str:
        return self.text(self.call("hook", thread, timeout, session_id=thread, **arguments))

    def stderr(self) -> str:
        self.errfile.flush()
        return self.log.read_text(errors="replace")

    def finish(self, wait_s: float = READ_S) -> int:
        """End as Codex does: close stdin and wait for the exit. Kills the child if it doesn't."""
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.close()
            try:
                return self.proc.wait(wait_s)
            except subprocess.TimeoutExpired:
                return -999
        finally:
            self.close()

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        self.proc.wait(30)
        for f in (self.proc.stdin, self.proc.stdout, self.errfile):
            try:
                if f is not None:
                    f.close()
            except OSError:
                pass
