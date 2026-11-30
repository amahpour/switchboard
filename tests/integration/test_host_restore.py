"""What a host that runs several homes needs for its operator's commands (DESIGN.md §57.4, §3.3, #1043).

A home prepared without applying its queued archive, a strict restore at prepare, the owner's one-time
login link minted from code, and a fresh claim line through ``claim_out``. The CLI's own paths
(``switchboard login``, the hourly claim rotation, the restore at start) are the same functions, so
their tests (``test_passkeys.py``, ``test_people.py``, ``test_backup.py``) still hold them to what
they did.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeClock, InProcBroker
from test_passkeys import Browser, claim_link, events, hosted_broker, stop, token_of

from switchboard import backup, db, homelock
from switchboard.broker import app as broker_app
from switchboard.broker.auth import LOGIN_TTL_S
from switchboard.broker.passkeys import CLAIM_TTL_S
from switchboard.paths import Paths
from switchboard.store import Store

OLD_DB = Path(__file__).resolve().parents[1] / "fixtures/db/v0_37_2.sql"


def seeded(home: Path, value: str) -> Paths:
    paths = Paths.from_home(home)
    paths.ensure()
    con = db.open_db(paths.db)
    db.ensure_instance_id(con)
    Store(con).meta_set("test_value", value)
    con.close()
    return paths


def value_of(paths: Paths) -> str | None:
    with db.connect(paths.db, readonly=True) as con:
        return Store(con).meta_get("test_value")


# ------------------------------------------------------------ prepare (§3.3)
@pytest.mark.sqlite_only(
    "a host's restore applies an archive of SQLite's file (§57.4); a Postgres store refuses it"
)
def test_prepare_without_applying_leaves_the_archive_and_the_home(tmp_home: Path, tmp_path: Path) -> None:
    """``apply_restore=False`` names the queued archive in ``pending`` and leaves it in ``restore/``, the
    home's data as it was; the next default prepare applies it. Before #1043 prepare always applied it,
    so a host that checks an archive's id first relied on the order of the hooks to refuse one."""
    other = seeded(tmp_path / "other", "theirs")
    paths = seeded(tmp_home, "mine")
    paths.restore_dir.mkdir(mode=0o700)
    queued = backup.create(other, paths.restore_dir / "theirs.tar")
    with homelock.prepare(paths, "localhost", apply_restore=False) as home:
        assert home.pending == queued and home.restored is None
        assert backup.inspect(home.pending).instance_id != backup.current_instance_id(paths)
    assert queued.exists() and value_of(paths) == "mine"
    with homelock.prepare(paths, "localhost", from_another_server=True) as home:
        assert home.restored is not None and home.pending is None
    assert not queued.exists() and value_of(paths) == "theirs"


def test_prepare_without_applying_still_refuses_an_interrupted_restore(tmp_home: Path) -> None:
    """An interrupted restore leaves data nobody can trust: prepare refuses it either way, then frees
    the lock."""
    paths = seeded(tmp_home, "mine")
    paths.restore_marker.write_text("before-restore-x\n")
    with pytest.raises(backup.BackupError, match="interrupted restore"):
        homelock.prepare(paths, "localhost", apply_restore=False)
    homelock.HomeLock.acquire(paths).release()  # the lock was given back


@pytest.mark.sqlite_only(
    "a host's restore applies an archive of SQLite's file (§57.4); a Postgres store refuses it"
)
def test_a_strict_prepare_refuses_an_archive_with_no_id(tmp_home: Path, tmp_path: Path) -> None:
    """``require_instance_id`` reaches the restore at prepare: an archive from before ids is refused, left
    queued, and the home keeps its data and its lock free. The default prepare accepts it (#1021)."""
    old = Paths.from_home(tmp_path / "old")
    old.ensure()
    with sqlite3.connect(old.db) as con:
        con.executescript(OLD_DB.read_text())
    paths = seeded(tmp_home, "mine")
    paths.restore_dir.mkdir(mode=0o700)
    queued = backup.create(old, paths.restore_dir / "old.tar")
    with pytest.raises(backup.BackupError, match="no instance id"):
        homelock.prepare(paths, "localhost", require_instance_id=True)
    assert queued.exists() and value_of(paths) == "mine"
    with homelock.prepare(paths, "localhost") as home:
        assert home.restored is not None and "no instance id" in home.restored.warning


# ------------------------------------------------------------ the owner's login link (§31.2)
@pytest.fixture
def ticking() -> Iterator[tuple[InProcBroker, FakeClock]]:
    clock = FakeClock()
    b = hosted_broker(clock)
    try:
        yield b, clock
    finally:
        stop(b)


def test_a_login_link_from_code_signs_in_once_and_expires_like_the_clis(
    ticking: tuple[InProcBroker, FakeClock],
) -> None:
    """``state.login_link()`` is ``switchboard login``'s link: it signs in once, lives LOGIN_TTL_S, and is
    recorded as a link event (via ``host``). Before #1043 a link was minted only over the socket, which
    asks for an interactive terminal."""
    b, clock = ticking
    link = b.on_loop(b.state.login_link)
    assert link.expires_in_s == LOGIN_TTL_S
    assert link.url.startswith("https://sb.example.com/login?t=")
    path = link.url.removeprefix("https://sb.example.com")
    br = Browser(b)
    r = br.get(path)
    assert r.status_code == 303 and "switchboard_session" in br.cookies
    assert Browser(b).get(path).status_code == 403  # once
    assert {"what": "link", "via": "host"} in events(b, "link")
    late = b.on_loop(b.state.login_link).url.removeprefix("https://sb.example.com")
    clock.advance(LOGIN_TTL_S)
    assert Browser(b).get(late).status_code == 403  # expired, as the CLI's does
    with pytest.raises(ValueError):
        b.on_loop(lambda: b.state.login_link(via="room"))


# ------------------------------------------------------------ a fresh claim line (§32.4)
ONE_TIME = re.compile(r"/setup#t=([0-9A-Z]{4}(?:-[0-9A-Z]{4}){3})$")


@pytest.fixture
def hosted() -> Iterator[InProcBroker]:
    b = hosted_broker()
    try:
        yield b
    finally:
        stop(b)


def signin(br: Browser, password: str) -> Any:
    return br.post("/api/signin/password", {"name": "admin", "password": password})


def test_a_fresh_claim_line_goes_to_claim_out_and_works_once(hosted: InProcBroker) -> None:
    """``state.fresh_claim()`` sends a new claim line through ``claim_out`` (the old password dies, the new
    one lives CLAIM_TTL_S and works once), and does nothing once the broker is claimed. Before #1043 a
    host had to wait up to an hour for the rotation to make one."""
    old = token_of(claim_link(hosted))
    lines: list[str] = []
    hosted.state.claim_out = lines.append
    assert hosted.on_loop(hosted.state.fresh_claim) is True
    assert len(lines) == 1 and "one-time password" in lines[0]
    m = ONE_TIME.search(lines[0])
    assert m, lines[0]
    new = m.group(1)
    assert new != old and new in lines[0].split(" Or open ")[0]
    assert hosted.state.claim.expires_in_s() == pytest.approx(CLAIM_TTL_S, abs=60)
    assert signin(Browser(hosted), old).status_code == 403
    br = Browser(hosted)
    assert signin(br, new).json()["next"] == "setup"
    assert br.post("/api/setup/password", {"password": "correct horse battery"}).status_code == 200
    assert signin(Browser(hosted), new).status_code == 403  # spent
    assert hosted.on_loop(hosted.state.fresh_claim) is False and len(lines) == 1


def test_a_fresh_claim_starts_the_rotations_hour_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rotation waits a full CLAIM_TTL_S after a host's fresh line, so that line isn't replaced
    before it expires; with no fresh line it rotates as before, and it ends once claimed."""
    announced: list[object] = []
    monkeypatch.setattr(broker_app, "_announce_claim", announced.append)

    class State:
        claim: object | None = object()
        claim_renewed: asyncio.Event

    async def go() -> None:
        st = State()
        st.claim_renewed = asyncio.Event()
        task = asyncio.create_task(broker_app._claim_loop(st))  # type: ignore[arg-type]
        await asyncio.sleep(0)
        st.claim_renewed.set()
        for _ in range(100):
            await asyncio.sleep(0)
            if not st.claim_renewed.is_set():
                break
        assert not st.claim_renewed.is_set() and announced == []  # the hour started again, no rotation
        st.claim = None
        st.claim_renewed.set()
        await asyncio.wait_for(task, 5)  # claimed: the loop ends

        monkeypatch.setattr(broker_app, "CLAIM_TTL_S", 0)  # the hour is up at once
        st.claim = object()
        st.claim_renewed = asyncio.Event()
        task = asyncio.create_task(broker_app._claim_loop(st))  # type: ignore[arg-type]
        for _ in range(100):
            await asyncio.sleep(0)
            if announced:
                break
        assert announced == [st]
        task.cancel()

    asyncio.run(go())
