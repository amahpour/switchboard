"""Apps built in one process step on nothing of its own (DESIGN.md §3, #1019).

``create_app`` reads no environment and changes nothing about its process; the daemon reads
what a standalone server needs and passes it in. Two apps share only what a ``HostPolicy`` says.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import tmp_homes
from conftest import make_tmp_home

from switchboard.broker.app import RESET_OWNER_ENV, create_app
from switchboard.broker.auth import WebOrigin
from switchboard.broker.host import HostPolicy
from switchboard.broker.peer import AllowAllHumans
from switchboard.config import Config
from switchboard.paths import Paths


@contextlib.asynccontextmanager
async def running(app: Any) -> AsyncIterator[Any]:
    async with app.router.lifespan_context(app):
        yield app.state.broker


@pytest.fixture
def two_homes() -> Any:
    a, b = make_tmp_home(), make_tmp_home()
    try:
        yield a, b
    finally:
        tmp_homes.remove_home(a)
        tmp_homes.remove_home(b)


def test_two_apps_in_one_process_leave_the_process_alone(
    two_homes: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Building and starting two apps with the owner reset and the name set in the environment
    changes no umask, no root-logger handler, no owner and no name. Before #1019 the lifespan set
    the umask and the app read SWITCHBOARD_RESET_OWNER itself, so an embedder's second app reset
    its owner with the first one's variable."""
    monkeypatch.setenv(RESET_OWNER_ENV, "2026-11-29")
    monkeypatch.setenv("SWITCHBOARD_HUMAN_NAME", "mallory")
    sentinel = logging.NullHandler()
    root = logging.getLogger()
    root.addHandler(sentinel)
    handlers = list(root.handlers)
    before_umask = os.umask(0o022)
    claimed: list[str] = []

    async def go() -> list[tuple[str | None, str | None, str | None]]:
        seen = []
        apps = [
            create_app(
                Paths.from_home(h),
                Config(human_name="alice"),
                AllowAllHumans(),
                True,
                web_origin=WebOrigin.parse("https://sb.example.com"),
                claim_out=claimed.append,
            )
            for h in two_homes
        ]
        async with running(apps[0]) as s0, running(apps[1]) as s1:
            for s in (s0, s1):
                seen.append((s.store.reset_owner_applied(), s.cfg.human_name, s.store.owner_name()))
        return seen

    try:
        seen = asyncio.run(go())
        assert os.umask(0o022) == 0o022, "the lifespan changed the process umask"
        assert list(root.handlers) == handlers, "an app changed the root logger's handlers"
    finally:
        os.umask(before_umask)
        root.removeHandler(sentinel)
    assert seen == [(None, "alice", None)] * 2
    # each fresh home is unclaimed: its one-time password went to its own app's callback, not stdout
    assert len(claimed) == 2 and all("one-time password" in line for line in claimed)


def test_the_app_prints_nothing_unless_given_a_claim_callback(
    tmp_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The admin's one-time password goes to the callback the host supplies; an app with none
    writes nothing to stdout (an embedder's stdout is not the broker's log)."""
    lines: list[str] = []

    async def go(claim_out: Any) -> None:
        app = create_app(
            Paths.from_home(tmp_home),
            Config(human_name="alice"),
            AllowAllHumans(),
            True,
            web_origin=WebOrigin.parse("https://sb.example.com"),
            claim_out=claim_out,
        )
        async with running(app):
            pass

    asyncio.run(go(None))
    assert capsys.readouterr().out == ""
    asyncio.run(go(lines.append))
    assert len(lines) == 1 and "one-time password" in lines[0]
    assert capsys.readouterr().out == ""


def test_apps_given_one_host_policy_share_its_limiter_and_call_count(two_homes: tuple[Path, Path]) -> None:
    """Two apps given one HostPolicy hold one password-hash limiter, and count open calls
    together; two given none each have their own (a standalone server is unchanged)."""
    host = HostPolicy()

    async def go() -> None:
        def build(h: Path, policy: HostPolicy | None) -> Any:
            return create_app(
                Paths.from_home(h), Config(human_name="alice"), AllowAllHumans(), True, host=policy
            )

        a, b = build(two_homes[0], host), build(two_homes[1], host)
        async with running(a) as sa, running(b) as sb:
            assert sa.host is sb.host is host
            assert sa.host.password_work.open_work is sb.host.password_work.open_work
            assert sa.open_calls() == sb.open_calls() == 0
            for s, room in ((sa, "r1"), (sb, "r2")):
                rid = s.store.create_room("#" + room, "alice", 60, 6).id
                s.store.insert_meeting(rid, started_by="alice", platform="zoom")
            assert sa.open_calls() == sb.open_calls() == 2
            assert sa.service.open_calls() == 2
        assert host.calls.total() == 0, "a stopped app left its counter registered"
        c, d = build(two_homes[0], None), build(two_homes[1], None)
        assert c.state.broker.host is not d.state.broker.host
        assert c.state.broker.host.password_work.open_work is not d.state.broker.host.password_work.open_work

    asyncio.run(go())


def test_the_daemon_reads_the_environment_and_hands_it_to_the_app(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """run_foreground is the one place that reads SWITCHBOARD_RESET_OWNER and the OIDC variables, and
    where the admin's one-time password is printed: the app gets them as arguments. The bug it
    guards is the daemon forgetting one now that create_app no longer reads them itself."""
    import socket

    from switchboard.broker import app as app_mod
    from switchboard.broker import daemon

    monkeypatch.setenv(RESET_OWNER_ENV, "2026-11-29")
    monkeypatch.setenv("SWITCHBOARD_OIDC_CLIENT_ID", "id-for-test")
    monkeypatch.setenv("SWITCHBOARD_OIDC_CLIENT_SECRET", "secret-for-test")
    seen: dict[str, Any] = {}

    class Built(Exception):
        pass

    def fake_create_app(paths: Paths, cfg: Config, policy: object, *a: object, **kw: Any) -> None:
        seen.update(kw)
        raise Built

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    monkeypatch.setattr(app_mod, "create_app", fake_create_app)
    monkeypatch.setattr(daemon, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "loopback_listener", lambda port: listener)
    old_umask = os.umask(0o022)
    try:
        with pytest.raises(Built):
            daemon.run_foreground(
                Paths.from_home(tmp_home),
                Config(human_name="alice"),
                port=0,
                public_url="https://sb.example.com",
                test_trust_uds=True,
                announce=False,
            )
        assert os.umask(0o022) == 0o077, "the daemon still sets the umask for its process"
    finally:
        os.umask(old_umask)
        listener.close()
    assert seen["reset_owner"] == "2026-11-29"
    assert seen["oidc_config"] is not None and seen["oidc_config"].client_id == "id-for-test"
    assert seen["claim_where"] == "on stdout"  # the claim's log line says where the daemon printed it
    seen["claim_out"]("one line")
    assert capsys.readouterr().out == "one line\n"


def test_a_failed_start_unregisters_from_the_shared_call_cap(
    two_homes: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start that raises after the app registered its call counter (here in ``attachments.ensure``,
    before the lifespan yields) leaves nothing in the HostPolicy's CallCap. Before the fix only a
    failed ``rpc.start`` unregistered, so the dead app's store kept counting its open calls toward
    every other app's ``[meeting] max_calls`` and kept its connection alive."""
    from switchboard.files import Attachments

    host = HostPolicy()

    def boom(self: Any) -> None:
        raise RuntimeError("start failed")

    monkeypatch.setattr(Attachments, "ensure", boom)

    async def go() -> None:
        app = create_app(
            Paths.from_home(two_homes[0]), Config(human_name="alice"), AllowAllHumans(), True, host=host
        )
        with pytest.raises(RuntimeError, match="start failed"):
            async with running(app):
                pass

    asyncio.run(go())
    assert host.calls.total() == 0
    assert host.calls._counters == {}, "the failed app's counter stayed registered"
