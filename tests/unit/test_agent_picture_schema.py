"""Schema 75 adds ``memberships.picture`` and the table ``agent_pictures`` (#1281, DESIGN.md §29.12): NULL and
empty for a home there, with ``agent_icons``' CHECKs and the id's shape. It runs on ``schema74_v1_41_1.sql``,
a real schema-74 database 1.41.1 wrote (``tests/fixtures/db/README.md``)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from test_schema import assert_same, metadata_shape, reflected_shape

from switchboard import db, schema_revisions

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/db/schema74_v1_41_1.sql"
ID = "0123456789abcdef" * 2
BAD_IDS = ("", "abc", ID[:-1], ID + "0", ID.upper(), ID[:-1] + "g", ID[:-1] + " ", ID[:-1] + "'")
ROW = {
    "picture": ID,
    "scheme": "light",
    "mime": "image/png",
    "data": b"x",
    "width": 1,
    "height": 1,
    "sha256": "0" * 64,
    "updated_at": 1.0,
}
# one value each that agent_icons' CHECKs refuse, and the id's own
BAD_ROWS = (
    *({"picture": p} for p in BAD_IDS),
    {"scheme": "sepia"},
    {"mime": "image/svg+xml"},
    {"data": b""},
    {"data": b"x" * (256 * 1024 + 1)},
    {"width": 0},
    {"width": 513},
    {"height": 0},
    {"height": 513},
    {"sha256": "0" * 63},
)
INSERT = (
    "INSERT INTO agent_pictures(picture, scheme, mime, data, width, height, sha256, updated_at)"
    " VALUES(:picture, :scheme, :mime, :data, :width, :height, :sha256, :updated_at)"
)
TABLES = ("memberships", "agent_icons", "participants", "messages")


def rows(con: sqlite3.Connection, table: str) -> list[tuple]:
    return [tuple(r) for r in con.execute(f"SELECT * FROM {table} ORDER BY 1")]


def test_a_schema_74_database_gains_pictures_and_nothing_else_changes(tmp_path: Path) -> None:
    """A real 1.41.1 database gets the column, empty, and the empty table, after a verified backup; every row
    is as it was (the agent's colour and letters too), an id of 32 lower-case hex is stored and anything else
    refused, and both tables are a fresh home's. Fails if the step loses a row, sets a picture, leaves out a
    CHECK of agent_icons' or runs without a backup."""
    path = tmp_path / "switchboard.db"
    with sqlite3.connect(path) as old:
        old.executescript(FIXTURE.read_text(encoding="utf-8"))
        assert db.schema_version(old) == 74
        before = {t: rows(old, t) for t in TABLES}
    assert len(before["memberships"]) == 2 and before["memberships"][0][-1] == "teal:DL"
    assert len(before["agent_icons"]) == 1
    con = db.open_db(path)
    fresh = db.open_db(tmp_path / "fresh.db")
    try:
        assert db.schema_version(con) == db.SCHEMA_VERSION == 75
        assert rows(con, "memberships") == [(*r, None) for r in before["memberships"]]
        for table in TABLES[1:]:
            assert rows(con, table) == before[table], table
        assert rows(con, "agent_pictures") == []
        for table in ("memberships", "agent_pictures"):
            info = f"PRAGMA table_info({table})"
            assert [tuple(r) for r in con.execute(info)] == [tuple(r) for r in fresh.execute(info)]
        con.execute("UPDATE memberships SET picture=?", (ID,))
        for value in BAD_IDS:
            with pytest.raises(sqlite3.IntegrityError):
                con.execute("UPDATE memberships SET picture=?", (value,))
        con.execute(INSERT, ROW)
        for bad in BAD_ROWS:
            with pytest.raises(sqlite3.IntegrityError):
                con.execute(INSERT, {**ROW, "scheme": "dark", **bad})
        with pytest.raises(sqlite3.IntegrityError):  # one row per id and scheme
            con.execute(INSERT, ROW)
        assert db.integrity_ok(con) is None
    finally:
        con.close()
        fresh.close()
    assert (tmp_path / "switchboard.db.v74.bak").exists()


@pytest.mark.postgres
def test_schema_75_on_postgres_adds_the_column_the_table_and_their_checks(postgres_engine: sa.Engine) -> None:
    """The same step from 74 on Postgres, to the MetaData's shape, with the same CHECKs. Fails if the
    revision runs only on SQLite, or Postgres takes what SQLite refuses."""
    schema_revisions.upgrade_postgres(postgres_engine)
    with postgres_engine.begin() as c:
        c.execute(sa.text("ALTER TABLE memberships DROP COLUMN picture"))
        c.execute(sa.text("DROP TABLE agent_pictures"))
        c.execute(sa.text("UPDATE meta SET value='74' WHERE key='schema_version'"))
        c.execute(sa.text("UPDATE alembic_version SET version_num='schema_74'"))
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

    def run(statement: str, params: dict[str, Any]) -> None:
        with postgres_engine.begin() as c:
            c.execute(sa.text(statement), params)

    update = "UPDATE memberships SET picture=:v"
    run(update, {"v": ID})
    for value in BAD_IDS:
        with pytest.raises(sa.exc.IntegrityError):
            run(update, {"v": value})
    run(INSERT, ROW)
    for bad in BAD_ROWS:
        with pytest.raises(sa.exc.IntegrityError):
            run(INSERT, {**ROW, "scheme": "dark", **bad})
    with pytest.raises(sa.exc.IntegrityError):
        run(INSERT, ROW)
