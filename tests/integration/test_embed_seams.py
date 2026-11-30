"""The seams a host that embeds several apps needs (DESIGN.md §3.3, #1038).

Preparing and releasing a home, an app with no RPC socket, settings that read nothing from the
environment, the claim line's wording, and the password-check queue shared through ``HostPolicy``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import tmp_homes
from conftest import make_tmp_home
from pg_suite import raw_db

from switchboard import db, homelock, store_engine
from switchboard.broker import web
from switchboard.broker.app import create_app
from switchboard.broker.auth import WebOrigin
from switchboard.broker.host import HostPolicy
from switchboard.broker.peer import AllowAllHumans
from switchboard.config import Config
from switchboard.mcp.client import BrokerDown, ping
from switchboard.paths import Paths

ORIGIN = "https://sb.example.com"


@contextlib.asynccontextmanager
async def running(app: Any) -> AsyncIterator[Any]:
    async with app.router.lifespan_context(app):
        yield app.state.broker


def build(home: Path, **kw: Any) -> Any:
    return create_app(
        Paths.from_home(home),
        Config.explicit("alice"),
        AllowAllHumans(),
        True,
        web_origin=WebOrigin.parse(ORIGIN),
        **kw,
    )


@pytest.fixture
def two_homes() -> Any:
    a, b = make_tmp_home(), make_tmp_home()
    try:
        yield a, b
    finally:
        tmp_homes.remove_home(a)
        tmp_homes.remove_home(b)


# ---------------------------------------------------------------- the home's lock and preparation
def test_a_second_prepare_of_a_home_is_refused_until_the_first_is_released(tmp_home: Path) -> None:
    """``prepare`` takes the home's exclusive lock: a second one is ``HomeBusy`` while the first holds
    it, and works once ``release()`` ran. Fails if the lock isn't taken, or release leaves it held."""
    paths = Paths.from_home(tmp_home)
    first = homelock.prepare(paths, "localhost")
    try:
        assert first.lock.held
        if store_engine.resolve("", paths.db).backend == store_engine.SQLITE:
            assert paths.db.exists()  # on Postgres the store is the home's schema, and there is no file
        with pytest.raises(homelock.HomeBusy):
            homelock.prepare(paths, "localhost")
    finally:
        first.release()
    assert not first.lock.held
    first.release()  # twice is harmless
    homelock.prepare(paths, "localhost").release()


@pytest.mark.sqlite_only(
    "a restore applies an archive of SQLite's file (§57); a Postgres store refuses it first"
)
def test_a_restore_is_refused_while_a_prepared_home_is_held(tmp_home: Path) -> None:
    """Backup's restore and ``prepare`` take the one lock: a held home refuses a restore with the
    same words as before, and the lock is free after ``release()``."""
    from switchboard import backup

    paths = Paths.from_home(tmp_home)
    with homelock.prepare(paths, "localhost"):
        with pytest.raises(backup.BackupError, match="stop the broker before restoring"):
            backup.restore(paths, tmp_home / "nothing.tar")
    homelock.HomeLock.acquire(paths).release()


def test_the_lock_does_not_follow_a_planted_link(tmp_home: Path) -> None:
    """``O_NOFOLLOW``, as backup's lock always had: a link in the lock's place is an error, not a
    lock on whatever it points to."""
    paths = Paths.from_home(tmp_home)
    paths.ensure()
    target = tmp_home / "elsewhere"
    target.write_text("")
    paths.lockfile.unlink(missing_ok=True)
    paths.lockfile.symlink_to(target)
    with pytest.raises(OSError):
        homelock.HomeLock.acquire(paths)


def test_prepare_releases_the_lock_when_the_database_is_refused(tmp_home: Path) -> None:
    """A refused database (a newer schema) leaves the lock free, so the next try isn't ``HomeBusy``."""
    paths = Paths.from_home(tmp_home)
    homelock.prepare(paths, "localhost").release()
    con = raw_db(paths.db)  # the home's database, on either engine (tests/pg_suite.py)
    con.execute(f"UPDATE meta SET value='{db.SCHEMA_VERSION + 5}' WHERE key='schema_version'")
    con.commit()
    con.close()
    with pytest.raises(db.SchemaError):
        homelock.prepare(paths, "localhost")
    homelock.HomeLock.acquire(paths).release()


def test_prepare_runs_its_steps_in_the_daemons_order(tmp_home: Path) -> None:
    """ensure, before the lock, the lock, after it: the daemon pins the home's start time first and
    sets logging up under the lock."""
    paths = Paths.from_home(tmp_home)
    seen: list[str] = []

    def before() -> None:
        seen.append(f"before locked={_locked(paths)}")

    def after() -> None:
        seen.append(f"after locked={_locked(paths)}")

    homelock.prepare(paths, "localhost", before_lock=before, after_lock=after).release()
    assert seen == ["before locked=False", "after locked=True"]


def _locked(paths: Paths) -> bool:
    try:
        homelock.HomeLock.acquire(paths).release()
    except homelock.HomeBusy:
        return True
    return False


def test_prepare_async_runs_off_the_loop(tmp_home: Path) -> None:
    """The async twin returns the same thing, from a worker thread."""
    paths = Paths.from_home(tmp_home)
    threads: list[int] = []

    async def go() -> None:
        home = await homelock.prepare_async(
            paths, "localhost", after_lock=lambda: threads.append(threading.get_ident())
        )
        home.release()

    asyncio.run(go())
    assert threads and threads[0] != threading.get_ident()


# ----------------------------------------------------------------------------- no RPC socket
def test_an_app_with_rpc_off_binds_no_socket(tmp_home: Path) -> None:
    """``rpc=False``: nothing listens on ``paths.sock`` and the CLI's ping finds no broker, as when
    none runs. The default binds it, as before."""
    paths = Paths.from_home(tmp_home)

    async def go() -> tuple[bool, Any, bool, Any]:
        async with running(build(tmp_home, rpc=False)) as s:
            off = (paths.sock.exists(), await asyncio.to_thread(ping, paths.sock), s.rpc is None)
        async with running(build(tmp_home)):
            on = (paths.sock.exists(), await asyncio.to_thread(ping, paths.sock))
        return (*off, *on)  # type: ignore[return-value]

    sock_off, answer_off, no_server, sock_on, answer_on = asyncio.run(go())  # type: ignore[misc]
    assert (sock_off, answer_off, no_server) == (False, None, True)
    assert sock_on and answer_on and answer_on["pid"] == os.getpid()
    with pytest.raises(BrokerDown):
        from switchboard.mcp.client import call_sync

        call_sync(paths.sock, "sys.ping", {})


# ------------------------------------------------------------------------------- settings
def test_explicit_settings_read_nothing_from_the_environment(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``Config.explicit`` takes its values as given: the environment's name, joinly URL and call cap
    don't reach it, and neither does the login name. ``config.load`` still reads them."""
    from switchboard import config

    monkeypatch.setenv("SWITCHBOARD_HUMAN_NAME", "mallory")
    monkeypatch.setenv("SWITCHBOARD_JOINLY_URL", "http://joinly.invalid:8000")
    monkeypatch.setenv("SWITCHBOARD_MEETING_MAX_CALLS", "9")
    real_name = config.default_human_name
    monkeypatch.setattr(config, "default_human_name", lambda: pytest.fail("read the login name"))
    cfg = config.Config.explicit("alice", port=7500)
    monkeypatch.setattr(config, "default_human_name", real_name)
    assert cfg.human_name == "alice" and not cfg.human_name_from_env and cfg.port == 7500
    assert cfg.meeting == config.MeetingCfg()
    loaded = config.load(Paths.from_home(tmp_home))
    assert loaded.human_name == "mallory" and loaded.human_name_from_env
    assert loaded.meeting.joinly_url == "http://joinly.invalid:8000" and loaded.meeting.max_calls == 9


@pytest.mark.parametrize("bad", ["", "Alice", "9lives", "a b", "x" * 40])
def test_explicit_settings_check_the_name(bad: str) -> None:
    """The name is held to the rule ``config.toml``'s is: a host can't build a person nobody could be."""
    from switchboard.config import ConfigError

    with pytest.raises(ConfigError):
        Config.explicit(bad)


# --------------------------------------------------------------------------- the claim's line
def test_the_claim_line_names_stdout_only_for_the_daemons_printer(
    two_homes: tuple[Path, Path], caplog: pytest.LogCaptureFixture
) -> None:
    """The log says the password is on stdout only when the daemon said it put it there; a host's own
    callback gets a line that says nowhere."""
    caplog.set_level(logging.WARNING, logger="switchboard")
    lines: list[str] = []

    async def go() -> None:
        async with running(build(two_homes[0], claim_out=lines.append)):
            pass
        async with running(build(two_homes[1], claim_out=lines.append, claim_where="on stdout")):
            pass

    asyncio.run(go())
    said = [r.getMessage() for r in caplog.records if "no admin yet" in r.getMessage()]
    assert len(said) == 2 and len(lines) == 2
    assert "on stdout" not in said[0] and "one-time password was announced" in said[0]
    assert "one-time password is on stdout" in said[1]


# ------------------------------------------------------------------ the shared password queue
def test_two_apps_on_one_host_policy_share_the_password_queue(
    two_homes: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strangers' password checks queue once for the host, not once per app: a flood on app A that
    fills the bound makes app B refuse the next stranger with 429 ``busy`` before any scrypt runs.
    Fails with a bound per app, where B would accept a check of its own."""
    gate, entered = threading.Event(), threading.Event()
    real = web.verify_password

    def verify(typed: Any, stored: str) -> bool:
        if typed == "held":
            entered.set()
            gate.wait(20)
        return real(typed, stored)

    monkeypatch.setattr(web, "verify_password", verify)
    host = HostPolicy()

    async def post(client: httpx.AsyncClient, name: str, pw: str) -> httpx.Response:
        return await client.post(
            "/api/signin/password",
            json={"name": name, "password": pw},
            headers={"Origin": ORIGIN, "X-Switchboard": "1"},
        )

    async def go() -> list[int]:
        a, b = build(two_homes[0], host=host, rpc=False), build(two_homes[1], host=host, rpc=False)
        async with running(a), running(b):
            ca = httpx.AsyncClient(transport=httpx.ASGITransport(app=a), base_url=ORIGIN)
            cb = httpx.AsyncClient(transport=httpx.ASGITransport(app=b), base_url=ORIGIN)
            async with ca, cb:
                n = web.OPEN_CHECKS_MAX
                flood = [asyncio.create_task(post(ca, f"absent{i}", "held")) for i in range(n)]

                async def filled() -> None:
                    while host.password_work.open_queued < n:
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(filled(), 15)
                refused = await post(cb, "someoneelse", "held")
                other = await post(ca, "oneovercap", "held")
                gate.set()
                done = await asyncio.gather(*flood)
                return [refused.status_code, other.status_code, *[r.status_code for r in done]]

    try:
        codes = asyncio.run(go())
    finally:
        gate.set()
    assert codes[0] == 429 and codes[1] == 429, codes[:2]
    assert all(c == 403 for c in codes[2:]), set(codes[2:])
    assert host.password_work.open_queued == 0


async def test_a_cancelled_prepare_async_gives_the_home_back(tmp_path: Path) -> None:
    """A host that cancels ``prepare_async`` while its thread still runs (a stop during a long migration)
    gets the home back once the thread finishes. Before, the PreparedHome the thread returned was dropped,
    and the home stayed locked until the process exited: the next prepare was refused with HomeBusy."""
    paths = Paths.from_home(tmp_path / "home")
    entered, go = threading.Event(), threading.Event()

    def hold() -> None:
        entered.set()
        go.wait(10)

    task = asyncio.create_task(homelock.prepare_async(paths, "sb.example.com", after_lock=hold))
    assert await asyncio.to_thread(entered.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(homelock.HomeBusy):  # the thread still holds it
        homelock.prepare(paths, "sb.example.com")
    go.set()
    for _ in range(500):  # the release follows the thread's end: wait for it, never for a set time
        try:
            again = homelock.prepare(paths, "sb.example.com")
        except homelock.HomeBusy:
            await asyncio.sleep(0.01)
            continue
        again.release()
        return
    pytest.fail("the cancelled prepare_async never gave the home back")
