"""Antigravity's hook turns on TCP keepalive on its connection to the broker (DESIGN.md §49.20): the round's
request is otherwise silent, and a NAT or proxy forgets a connection silent for 18 to 38 minutes. A stand-in
socket records ``setsockopt``; a platform without an option is skipped and never breaks the hook."""

from __future__ import annotations

import importlib.util
import socket
from pathlib import Path
from typing import Any

import pytest

PATH = Path(__file__).resolve().parents[2] / "plugins" / "antigravity" / "lib" / "hook.py"
spec = importlib.util.spec_from_file_location("antigravity_hook_under_test", PATH)
assert spec is not None and spec.loader is not None
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)


class Recorder:
    def __init__(self, refuse: tuple[int, ...] = ()) -> None:
        self.set: list[tuple[int, int, Any]] = []
        self.refuse = refuse

    def setsockopt(self, level: int, name: int, value: Any) -> None:
        if name in self.refuse:
            raise OSError("not supported")
        self.set.append((level, name, value))


def test_keepalive_is_on_with_a_first_probe_and_an_interval_of_60_seconds() -> None:
    """Fails if the hook leaves the connection silent: SO_KEEPALIVE on, and, where the platform has them,
    the idle time and the interval at 60 s."""
    sock = Recorder()
    hook.set_keepalive(sock)
    got = {name: value for _l, name, value in sock.set}
    assert got[socket.SO_KEEPALIVE] == 1
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
    if idle is not None:
        assert got[idle] == 60
    if hasattr(socket, "TCP_KEEPINTVL"):
        assert got[socket.TCP_KEEPINTVL] == 60


def test_an_option_the_platform_refuses_is_skipped_and_the_others_are_still_set() -> None:
    """Fails if one refused option stops the rest, or raises into the hook."""
    if not hasattr(socket, "TCP_KEEPIDLE"):
        pytest.skip("no TCP_KEEPIDLE here")
    sock = Recorder(refuse=(socket.TCP_KEEPIDLE,))
    hook.set_keepalive(sock)
    names = [name for _l, name, _v in sock.set]
    assert socket.SO_KEEPALIVE in names and socket.TCP_KEEPIDLE not in names


def test_the_openers_connections_set_keepalive_and_a_round_is_at_most_900_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The opener's http and https handlers use the keepalive connections, and the environment can shorten
    a round but never lengthen it."""
    handlers = {type(h).__name__ for h in hook.opener().handlers}
    assert {"KeepaliveHTTPHandler", "KeepaliveHTTPSHandler"} <= handlers
    monkeypatch.delenv(hook.ROUND_ENV, raising=False)
    assert hook.round_s() == 900
    monkeypatch.setenv(hook.ROUND_ENV, "100000")
    assert hook.round_s() == 900
    monkeypatch.setenv(hook.ROUND_ENV, "10")
    assert hook.round_s() == 10
    monkeypatch.setenv(hook.ROUND_ENV, "nonsense")
    assert hook.round_s() == 900
