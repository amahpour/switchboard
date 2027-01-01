"""Schema 74 adds ``memberships.look`` (#1281, DESIGN.md §29.12): NULL for every row there, and a CHECK on
the shape only. It runs on ``schema73_v1_40_2.sql``, a real schema-73 database 1.40.2 wrote
(``tests/fixtures/db/README.md``)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import sqlalchemy as sa
from test_schema import assert_same, metadata_shape, reflected_shape

from switchboard import db, schema_revisions

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/db/schema73_v1_40_2.sql"
GOOD = ("teal:DL", "violet:C", "gold:A1")  # the CHECK holds the shape: a new colour is never a migration
BAD = ("teal", "teal:", ":DL", "teal:DLX", "teal:dl", "Teal:DL", "teal:<b", "teal:D L", "teal:DL ", "")


def rows(con: sqlite3.Connection) -> list[tuple]:
    return [tuple(r) for r in con.execute("SELECT * FROM memberships ORDER BY id")]


def test_a_schema_73_database_gains_looks_and_nothing_else_changes(tmp_path: Path) -> None:
    """A real 1.40.2 database gets the column, empty, after a verified backup; every membership is as it was,
    a look of the right shape is stored and any other refused, and the table is a fresh home's. Fails if the
    step loses a row, sets a look, has no CHECK or one that lists the colours, or runs without a backup."""
    path = tmp_path / "switchboard.db"
    with sqlite3.connect(path) as old:
        old.executescript(FIXTURE.read_text(encoding="utf-8"))
        assert db.schema_version(old) == 73
        before = rows(old)
    assert len(before) == 2
    con = db.open_db(path)
    fresh = db.open_db(tmp_path / "fresh.db")
    try:
        assert db.schema_version(con) == db.SCHEMA_VERSION == 75
        assert rows(con) == [(*r, None, None) for r in before]  # the look, and 75's picture
        columns = "PRAGMA table_info(memberships)"
        assert [tuple(r) for r in con.execute(columns)] == [tuple(r) for r in fresh.execute(columns)]
        for value in GOOD:
            con.execute("UPDATE memberships SET look=?", (value,))
        for value in BAD:
            with pytest.raises(sqlite3.IntegrityError):
                con.execute("UPDATE memberships SET look=?", (value,))
        assert db.integrity_ok(con) is None
    finally:
        con.close()
        fresh.close()
    assert (tmp_path / "switchboard.db.v73.bak").exists()


@pytest.mark.postgres
def test_schema_74_on_postgres_adds_the_column_and_its_check(postgres_engine: sa.Engine) -> None:
    """The same step from 73 on Postgres, to the MetaData's shape, with the same CHECK. Fails if the revision
    runs only on SQLite, or Postgres takes what SQLite refuses."""
    schema_revisions.upgrade_postgres(postgres_engine)
    with postgres_engine.begin() as c:
        c.execute(sa.text("ALTER TABLE memberships DROP COLUMN look"))
        c.execute(sa.text("ALTER TABLE memberships DROP COLUMN picture"))  # 75's, which runs after 74
        c.execute(sa.text("DROP TABLE agent_pictures"))
        c.execute(sa.text("UPDATE meta SET value='73' WHERE key='schema_version'"))
        c.execute(sa.text("UPDATE alembic_version SET version_num='schema_73'"))
    assert schema_revisions.upgrade_postgres(postgres_engine) == 75
    assert_same(reflected_shape(postgres_engine), metadata_shape(postgres_engine.dialect))
    seed = (
        "INSERT INTO rooms(id, name, created_at, created_by, budget_per_hour, budget_remaining,"
        " budget_window_start, hop_limit) VALUES(1, '#build', 1, 'alice', 0, 0, 0, 20)",
        "INSERT INTO participants(id, harness, session_key, created_at) VALUES(1, 'claude', 'k', 1)",
        "INSERT INTO memberships(room_id, participant_id, screen_name, joined_at, join_msg_id)"
        " VALUES(1, 1, 'claude-1', 1, 0)",
    )
    with postgres_engine.begin() as c:
        for statement in seed:
            c.execute(sa.text(statement))
    update = sa.text("UPDATE memberships SET look=:v")
    for value in GOOD:
        with postgres_engine.begin() as c:
            c.execute(update, {"v": value})
    for value in BAD:
        with pytest.raises(sa.exc.IntegrityError), postgres_engine.begin() as c:
            c.execute(update, {"v": value})
