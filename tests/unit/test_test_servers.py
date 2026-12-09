"""Every HTTP server a test serves stops at once (tests/fakes/serving.py).

`socketserver.BaseServer.serve_forever` looks for `shutdown()` once per `poll_interval`, 0.5 s by default, and
`shutdown()` blocks until it does. So each test that stopped a server served without one waited up to half a
second in its teardown: about 300 tests, two minutes of a serial run (#1118). These fail when code under
tests/ serves a server, on a thread or directly, without a `poll_interval`.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]


def _passes_poll(call: ast.Call) -> bool:
    return bool(call.args) or any(k.arg == "poll_interval" for k in call.keywords)


def slow_servers(source: str) -> list[int]:
    """The lines that serve a server with serve_forever's default poll: a thread whose target is a
    `serve_forever` with no `poll_interval` in its kwargs, or a direct `serve_forever()` call."""
    slow = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr == "serve_forever":
            if not _passes_poll(node):
                slow.append(node.lineno)
            continue
        target = next((k.value for k in node.keywords if k.arg == "target"), None)
        if not (isinstance(target, ast.Attribute) and target.attr == "serve_forever"):
            continue
        kwargs = next((k.value for k in node.keywords if k.arg == "kwargs"), None)
        keys = kwargs.keys if isinstance(kwargs, ast.Dict) else []
        if not any(isinstance(key, ast.Constant) and key.value == "poll_interval" for key in keys):
            slow.append(node.lineno)
    return slow


def test_the_check_finds_a_server_served_with_the_default_poll() -> None:
    """A thread or a call with no poll_interval is found; one with it is not. Fails if the check misses a
    form, which would let the half-second stop back in unseen."""
    source = """
import threading
threading.Thread(target=srv.serve_forever, daemon=True)
threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
threading.Thread(target=srv.serve_forever, kwargs={"other": 1}, daemon=True)
srv.serve_forever()
srv.serve_forever(poll_interval=0.02)
srv.serve_forever(0.02)
threading.Thread(target=work, daemon=True)
"""
    assert slow_servers(source) == [3, 5, 6]


def test_no_test_serves_a_server_that_takes_half_a_second_to_stop() -> None:
    """Every serve_forever under tests/ polls for its stop with a short interval (fakes.serving.STOP_POLL_S).
    Fails on a new test server started the default way: each of its stops would wait up to 0.5 s."""
    slow = [
        f"{path.relative_to(TESTS)}:{line}"
        for path in sorted(TESTS.rglob("*.py"))
        if path.name != Path(__file__).name
        for line in slow_servers(path.read_text(encoding="utf-8"))
    ]
    assert not slow, f"serve_forever without poll_interval=STOP_POLL_S (tests/fakes/serving.py): {slow}"
