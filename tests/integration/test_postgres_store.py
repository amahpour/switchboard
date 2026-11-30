"""A broker on a Postgres store (DESIGN.md §4.4, #1030): it starts on one, keeps its rooms there across a
restart and never makes SQLite's file, and what a Postgres store can't do yet is refused by name: a backup,
a restore, a pending restore at start, deleting a room. Each refusal is checked to happen before anything is
read or written, so none of them ever runs against the wrong engine (an old switchboard.db left in the home).

The broker cases need a Postgres database (``SWITCHBOARD_TEST_POSTGRES_URL``, the ``postgres_store_url``
fixture) and skip without one; the refusals that only read the setting run everywhere."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import TEST_HUMAN, InProcBroker

from switchboard import backup, cli, db, store_engine
from switchboard.broker.backups import Refused
from switchboard.broker.service import ServiceError
from switchboard.config import Config
from switchboard.paths import Paths
from switchboard.store import NO_ROOM_DELETE_ON_POSTGRES, Store, Unsupported

PG = "postgresql+psycopg://alice:s3cret-pw@db.example.com:5432/switchboard"


@pytest.fixture
def pg_broker(tmp_home: Path, postgres_store_url: str) -> InProcBroker:
    b = InProcBroker(tmp_home, Config(human_name=TEST_HUMAN, store_url=postgres_store_url)).start()
    try:
        yield b  # type: ignore[misc]
    finally:
        b.stop()


@pytest.mark.postgres
def test_a_broker_starts_on_postgres_and_keeps_its_rooms_across_a_restart(pg_broker: InProcBroker) -> None:
    """The start opens the Postgres store and brings its schema to head; a room made over the socket is
    there after a restart; SQLite's file is never made. Fails if the start still refuses a Postgres store,
    or opens the home's SQLite file beside it."""
    assert pg_broker.state.store.backend == store_engine.POSTGRES
    pg_broker.call("room.create", {"name": "#build"})
    pg_broker.call("human.say", {"room": "#build", "text": "hello from postgres"})
    pg_broker.restart()
    assert pg_broker.state.store.backend == store_engine.POSTGRES
    room = pg_broker.on_loop(pg_broker.state.store.get_room, "#build")
    assert room is not None
    texts = [m.text for m in pg_broker.on_loop(pg_broker.state.store.history, room.id)]
    assert "hello from postgres" in texts
    assert not pg_broker.paths.db.exists()


@pytest.mark.postgres
def test_readyz_on_postgres_answers_from_the_server(pg_broker: InProcBroker) -> None:
    """``/readyz`` reads the Postgres server, and 503s once its connection is gone (``DB_ERRORS``): fails
    if a Postgres failure isn't one of the errors it answers 503 for."""
    import httpx

    assert httpx.get(pg_broker.base + "/readyz").status_code == 200
    pg_broker.on_loop(pg_broker.state.opened._sql.conn.close)  # the server's connection, gone
    assert httpx.get(pg_broker.base + "/readyz").status_code == 503


@pytest.mark.postgres
def test_a_backup_and_a_room_delete_are_refused_on_postgres(pg_broker: InProcBroker) -> None:
    """The admin's backup is refused before a job, an event or a note exists, and the page isn't offered
    it (``can_backup``); deleting a room is refused before its plan, so nothing is read for it. Fails if
    either runs on a Postgres store."""
    state = pg_broker.state
    pg_broker.call("room.create", {"name": "#build"})
    pg_broker.call("human.say", {"room": "#build", "text": "x"})
    assert pg_broker.call("human.command", {"room": "#build", "text": "/close"})["ok"]
    events_before = pg_broker.on_loop(lambda: state.store.count_events("backup"))
    who = type("Who", (), {"person_id": None, "name": TEST_HUMAN})()
    with pytest.raises(Refused) as refused:
        pg_broker.on_loop(state.backups.start, who)
    assert refused.value.code == "unsupported" and "Postgres" in refused.value.message
    assert state.backups.task is None and not state.backups.jobs
    with pytest.raises(ServiceError) as e:
        pg_broker.on_loop(
            lambda: state.service.delete_room(
                "#build", dry_run=True, room_id=None, db_path=state.paths.db, chain="test"
            )
        )
    assert str(e.value) == NO_ROOM_DELETE_ON_POSTGRES
    assert pg_broker.on_loop(lambda: state.store.count_events("backup")) == events_before
    c = pg_broker.web_client()
    try:
        assert c.get("/api/me").json()["can_backup"] is False
    finally:
        c.close()


@pytest.mark.postgres
def test_a_room_delete_on_the_store_itself_refuses_on_postgres(store_on: Store) -> None:
    """The store's own guard (``_sqlite_only``): on Postgres both of a delete's methods refuse with
    ``Unsupported`` and never reach ``Store.con``; on SQLite they run as before."""
    room = store_on.create_room("build", "alice", 100, 10)
    if store_on.backend == store_engine.SQLITE:
        assert store_on.room_delete_counts(room.id)["rooms"] == 1
        return
    with pytest.raises(Unsupported, match="deleting a room isn't supported on a Postgres store"):
        store_on.room_delete_counts(room.id)
    with pytest.raises(Unsupported):
        store_on.delete_room(room.id, name=room.name, created_at=room.created_at, expect_counts={}, event={})
    assert store_on.room_by_id(room.id) is not None


@pytest.mark.postgres
def test_ping_and_checkpoint_on_either_engine(store_on: Store) -> None:
    """``ping`` reads the database on both engines; ``checkpoint`` is SQLite's WAL and nothing on
    Postgres (it would fail on ``Store.con`` there)."""
    store_on.ping()
    store_on.checkpoint()
    store_on.checkpoint("TRUNCATE")


def _old_sqlite_home(tmp_path: Path) -> Paths:
    """A home that once ran on SQLite: its old switchboard.db is still there."""
    paths = Paths.from_home(tmp_path / "home")
    paths.ensure()
    db.open_db(paths.db).close()
    return paths


def test_a_backup_of_a_postgres_store_is_refused_and_never_archives_the_old_file(tmp_path: Path) -> None:
    """``switchboard backup`` (and the admin's) on a Postgres store says so, and the old SQLite file a
    home kept is never archived as if it were the data. Fails if the backup reads the file."""
    paths = _old_sqlite_home(tmp_path)
    with pytest.raises(backup.BackupError, match="a backup isn't supported on a Postgres store yet") as e:
        backup.create(paths, tmp_path / "saved.tar", store_url=PG)
    assert "s3cret" not in str(e.value)
    assert not (tmp_path / "saved.tar").exists()


def test_a_restore_onto_a_postgres_store_is_refused_and_leaves_the_home_alone(tmp_path: Path) -> None:
    """A restore (by hand, or waiting in restore/ at start) on a Postgres store is refused before the home
    is locked or the archive read, and the pending archive stays where it was. Fails if it restores the
    SQLite file the Postgres broker would never read."""
    paths = _old_sqlite_home(tmp_path)
    # a SQLite home's own archive, its file named (the Postgres run moves only the default)
    archive = backup.create(paths, tmp_path / "saved.tar", store_url=f"sqlite:///{paths.db}")
    before = paths.db.read_bytes()
    with pytest.raises(backup.BackupError, match="a restore isn't supported on a Postgres store yet"):
        backup.restore(paths, archive, store_url=PG)
    paths.restore_dir.mkdir(mode=0o700)
    pending = paths.restore_dir / "saved.tar"
    archive.rename(pending)
    with pytest.raises(backup.BackupError, match="the restore waiting in restore/ isn't supported"):
        backup.restore_pending(paths, "switchboard.localhost", store_url=PG)
    assert pending.exists() and paths.db.read_bytes() == before


def test_the_cli_refuses_a_backup_of_a_postgres_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``switchboard backup`` reads the home's setting (the environment's ``SWITCHBOARD_STORE_URL`` here,
    as a deployment sets it) and refuses, exit 1, with the reason on stderr and no password."""
    paths = _old_sqlite_home(tmp_path)
    monkeypatch.setenv("SWITCHBOARD_STORE_URL", PG)
    assert cli.main(["--home", str(paths.home), "backup", str(tmp_path / "saved.tar")]) == cli.EXIT_ERR
    err = capsys.readouterr().err
    assert "isn't supported on a Postgres store yet" in err and "s3cret" not in err
    assert not (tmp_path / "saved.tar").exists()


@pytest.mark.postgres
def test_the_report_reads_a_postgres_store(
    pg_broker: InProcBroker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``switchboard report`` reads the room from the Postgres store the home is set to, not the SQLite
    file (which doesn't exist). Fails if the report still opens switchboard.db."""
    pg_broker.call("room.create", {"name": "#build"})
    pg_broker.call("human.say", {"room": "#build", "text": "a line to report"})
    monkeypatch.setenv("SWITCHBOARD_STORE_URL", pg_broker.cfg.store_url)
    assert (
        cli.main(["--home", str(pg_broker.paths.home), "report", "--room", "#build", "--json"]) == cli.EXIT_OK
    )
    out = capsys.readouterr().out
    assert '"room"' in out and "build" in out
    assert not pg_broker.paths.db.exists()


@pytest.mark.postgres
def test_a_report_whose_read_fails_on_postgres_says_why_in_a_line(
    pg_broker: InProcBroker, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A read that fails partway through the report (the server going away, say) ends with one line that says
    so, as SQLite's "can't read the switchboard database" does: never a traceback, the statement or the URL.
    Fails if the error escapes ``switchboard report`` (#1057's review)."""
    import sqlalchemy as sa

    from switchboard import report

    pg_broker.call("room.create", {"name": "#build"})

    def gone(*_args: object, **_kw: object) -> None:
        raise sa.exc.OperationalError("SELECT 1", {}, Exception("server closed the connection unexpectedly"))

    monkeypatch.setattr(report, "build", gone)
    monkeypatch.setenv("SWITCHBOARD_STORE_URL", pg_broker.cfg.store_url)
    assert cli.main(["--home", str(pg_broker.paths.home), "report", "--room", "#build"]) == cli.EXIT_ERR
    err = capsys.readouterr().err
    want = "switchboard: can't read the Postgres store: server closed the connection unexpectedly"
    assert err.strip() == want
    assert "SELECT" not in err and "postgresql" not in err
