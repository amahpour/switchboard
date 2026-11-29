"""The store's engine (DESIGN.md §4.1, #1024): the store URL, SQLite's connection made through one
SQLAlchemy engine and unchanged by it, the seam ported statements run through, and the start that
refuses a Postgres store until #1018 is done."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from switchboard import db, schema, store_engine
from switchboard.broker import daemon
from switchboard.broker.app import create_app
from switchboard.config import Config
from switchboard.paths import Paths
from switchboard.store import Store

PG = "postgresql+psycopg://alice:s3cret-pw@db.example.com:5432/switchboard"


# ------------------------------------------------------------------ the store URL
def test_the_default_store_url_is_the_homes_own_file(tmp_path: Path) -> None:
    """With nothing set, the store is ``sqlite:///`` and the home's switchboard.db, exactly the file a
    home has always had. Fails if the default names any other file or engine."""
    paths = Paths.from_home(tmp_path)
    store = store_engine.resolve("", paths.db)
    assert store.backend == "sqlite"
    assert store.path == paths.db.resolve()
    assert store.url == f"sqlite:///{paths.db.resolve()}"
    assert store_engine.check_start("", paths.db) == store
    # the same file spelled out is the same store
    assert store_engine.resolve(f"sqlite:///{paths.db}", paths.db) == store


@pytest.mark.parametrize(
    "raw, why",
    [
        ("mysql://alice:s3cret-pw@db.example.com/sb", "must start sqlite:/// or postgresql+psycopg://"),
        ("postgresql+asyncpg://alice:s3cret-pw@db.example.com/sb", "must start"),
        ("not a url", "is not a URL"),
        ("sqlite://", "no host"),
        ("sqlite://host.example.com/x.db", "no host"),
        ("sqlite:///x.db?mode=ro", "no host"),
        ("postgresql+psycopg://alice:s3cret-pw@/sb", "names its host and database"),
        ("postgresql+psycopg://alice:s3cret-pw@db.example.com", "names its host and database"),
        ("postgresql+psycopg://alice:s3cret-pw@db.example.com/" + "x" * 2100, "longer than 2048"),
    ],
)
def test_a_store_url_the_setting_refuses(raw: str, why: str) -> None:
    """Anything but a SQLite file or a Postgres database fails closed, and the message never repeats
    the URL, which can hold a password. Fails if an unknown scheme or driver is let through."""
    with pytest.raises(store_engine.StoreURLError) as e:
        store_engine.check_syntax(raw)
    assert why in str(e.value)
    assert "s3cret" not in str(e.value) and "example.com" not in str(e.value)


def test_a_sqlite_store_is_only_the_homes_own_file(tmp_path: Path) -> None:
    """Backups, restore and ``switchboard report`` read the home's switchboard.db, so a SQLite URL for
    another file is refused rather than leaving them reading an empty one."""
    with pytest.raises(store_engine.StoreURLError, match="this home's own switchboard.db"):
        store_engine.resolve(f"sqlite:///{tmp_path / 'other.db'}", tmp_path / "switchboard.db")


def test_a_postgres_url_is_accepted_by_the_setting_and_refused_at_start(tmp_path: Path) -> None:
    """The setting takes a Postgres URL (``postgresql://`` gets psycopg's driver), and the start refuses
    it with the message: nobody runs a half-ported store. ``repr`` hides the password."""
    assert store_engine.check_syntax(f" {PG} ") == PG
    store = store_engine.resolve(PG.replace("+psycopg", ""), tmp_path / "switchboard.db")
    assert (store.backend, store.url, store.path) == ("postgresql", PG, None)
    assert "s3cret" not in repr(store)
    with pytest.raises(store_engine.StoreURLError) as e:
        store_engine.check_start(PG, tmp_path / "switchboard.db")
    assert str(e.value) == store_engine.NOT_SUPPORTED_YET
    assert "not supported yet (#1018)" in str(e.value)


def test_the_broker_refuses_a_postgres_store_before_it_touches_the_home(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``switchboard start`` with a Postgres store_url stops with the message on stderr (what
    ``start`` shows) and never creates the SQLite file. Fails if the start opens a store anyway."""
    paths = Paths.from_home(tmp_path / "home")
    assert daemon.run_foreground(paths, Config(store_url=PG), port=0, announce=False) == 1
    err = capsys.readouterr().err
    assert store_engine.NOT_SUPPORTED_YET in err
    assert "s3cret" not in err
    assert not paths.db.exists()


def test_an_app_with_a_postgres_store_refuses_to_start(tmp_path: Path) -> None:
    """The app's lifespan checks too (an in-process broker never goes through ``run_foreground``)."""
    paths = Paths.from_home(tmp_path / "home")
    app = create_app(paths, Config(store_url=PG), test_mode=True, port=0)
    with pytest.raises(store_engine.StoreURLError, match="not supported yet"):
        with TestClient(app):
            pass
    assert not paths.db.exists()


# ------------------------------------------------------------------ SQLite, unchanged
def _shape(con: sqlite3.Connection) -> dict[str, object]:
    pragma = {
        p: con.execute(f"PRAGMA {p}").fetchone()[0]
        for p in ("journal_mode", "synchronous", "foreign_keys", "busy_timeout", "query_only")
    }
    funcs = {r[0] for r in con.execute("SELECT name FROM pragma_function_list WHERE builtin=0")}
    return {
        **pragma,
        "isolation_level": con.isolation_level,
        "row_factory": con.row_factory,
        "in_transaction": con.in_transaction,
        "functions": funcs,
        "file": Path(con.execute("PRAGMA database_list").fetchone()[2]),
    }


def test_open_db_through_the_engine_is_the_connection_it_always_was(tmp_path: Path) -> None:
    """``db.open_db`` gets its connection from the engine, and it is exactly ``db.connect``'s: the same
    file, pragmas, autocommit mode and row factory, no function SQLAlchemy's SQLite dialect would add
    (``regexp``, a Python ``floor``), usable from another thread, and no transaction left open.
    Fails if the engine's dialect or pool touches the connection."""
    path = tmp_path / "switchboard.db"
    con = db.open_db(path)
    try:
        plain = db.connect(path)
        try:
            assert _shape(con) == _shape(plain)
        finally:
            plain.close()
        assert _shape(con)["file"] == path.resolve()
        # SQLAlchemy's stock SQLite dialect adds a regexp function and replaces floor with Python's
        assert not {"regexp", "floor"} & _shape(con)["functions"]  # type: ignore[operator]
        out: list[object] = []
        t = threading.Thread(target=lambda: out.append(con.execute("SELECT 1").fetchone()[0]))
        t.start()
        t.join()
        assert out == [1]
    finally:
        con.close()


def test_a_ported_statement_shares_the_unported_ones_transaction(tmp_path: Path) -> None:
    """On SQLite a ported statement runs on the store's own connection: inside ``db.tx`` it commits or
    rolls back with everything else, and its own ``tx`` joins an outer one. Fails if the seam ran on
    a second connection or let SQLAlchemy commit behind ``db.tx``."""
    con = db.open_db(tmp_path / "switchboard.db")
    try:
        store = Store(con)
        with pytest.raises(RuntimeError):
            with db.tx(con):
                con.execute("INSERT INTO meta(key, value) VALUES('unported', '1')")
                store.meta_set("ported", "1")  # its own tx joins the outer one
                assert store.meta_get("unported") == "1"
                raise RuntimeError
        assert store.meta_get("ported") is None and store.meta_get("unported") is None
        with store.sql.tx():
            store.meta_set("ported", "2")
            con.execute("INSERT INTO meta(key, value) VALUES('unported', '2')")
            assert con.in_transaction
        assert not con.in_transaction
        assert (store.meta_get("ported"), store.meta_get("unported")) == ("2", "2")
    finally:
        con.close()


def test_the_seam_compiles_for_sqlite_once_and_converts_typed_binds(tmp_path: Path) -> None:
    """A ``text()`` is compiled to SQLite's ``?`` form once, by its text; a typed bind converts as
    SQLAlchemy would (a JSON bind is its text), a Core construct compiles too, and ``run`` counts rows."""
    con = db.open_db(tmp_path / "switchboard.db")
    try:
        sql = store_engine.SQLiteStatements(con)
        stmt = sa.text("SELECT :doc, :n").bindparams(sa.bindparam("doc", type_=sa.JSON))
        assert tuple(sql.one(stmt, {"doc": {"a": [1]}, "n": 7})) == ('{"a": [1]}', 7)
        assert store_engine._compile_sqlite(stmt) is store_engine._compile_sqlite(
            sa.text(stmt.text).bindparams(sa.bindparam("doc", type_=sa.JSON))
        )
        # the same text with an untyped bind is another statement: its value passes as it is
        plain = sa.text(stmt.text)
        assert store_engine._compile_sqlite(plain) is not store_engine._compile_sqlite(stmt)
        assert tuple(sql.one(plain, {"doc": "x", "n": 1})) == ("x", 1)
        # a bind with a value of its own is never cached with that value
        for v in (1, 2):
            assert sql.one(sa.text("SELECT :v").bindparams(v=v))[0] == v
        with pytest.raises(sa.exc.ArgumentError, match="'n'"):
            sql.one(stmt, {"doc": {}})
        with pytest.raises(TypeError, match="expanding bind"):
            sql.all(
                sa.text("SELECT 1 WHERE 1 IN :xs").bindparams(sa.bindparam("xs", expanding=True)), {"xs": [1]}
            )
        ins = sa.insert(schema.META).values(key=sa.bindparam("k"), value="v")
        assert sql.run(ins, {"k": "a"}) == 1
        rows = sql.all(sa.select(schema.META.c.key, schema.META.c.value).where(schema.META.c.key == "a"))
        assert [(r["key"], r["value"]) for r in rows] == [("a", "v")]
        assert sql.run(sa.text("DELETE FROM meta WHERE key LIKE :p"), {"p": "zz%"}) == 0
    finally:
        con.close()


def test_the_seam_finds_a_statements_plan_by_the_statement_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ported statement's plan is found again by the object (#1026), which the memo holds so its id
    is never another's; one with a value of its own is never kept there, and a full memo starts over.
    Fails if a statement could be handed another's plan, or the memo grows without end."""
    monkeypatch.setattr(store_engine, "_plans_by_stmt", {})
    monkeypatch.setattr(store_engine, "_PLANS_BY_STMT_MAX", 3)
    a, b = sa.text("SELECT :x"), sa.text("SELECT :x, 1")
    plan_a = store_engine._compile_sqlite(a)
    assert store_engine._plans_by_stmt[id(a)] == (a, plan_a)
    assert store_engine._compile_sqlite(a) is plan_a and store_engine._compile_sqlite(b).sql == "SELECT ?, 1"
    store_engine._compile_sqlite(sa.text("SELECT :v").bindparams(v=1))
    assert len(store_engine._plans_by_stmt) == 2  # a value of its own: not kept
    store_engine._compile_sqlite(sa.text("SELECT :y"))
    store_engine._compile_sqlite(sa.text("SELECT :z"))
    assert len(store_engine._plans_by_stmt) == 1  # full: started over
    assert store_engine._compile_sqlite(a) is plan_a  # still found by its text


def test_the_metadata_matches_sqlites_schema(tmp_path: Path) -> None:
    """Each table ``schema.METADATA`` has (every table of schema 65) has SQLite's columns, in
    order, with the same primary key and NOT NULLs. Fails when one side changes alone."""
    con = db.open_db(tmp_path / "switchboard.db")
    try:
        assert schema.METADATA.tables, "nothing ported"
        for name, table in schema.METADATA.tables.items():
            info = con.execute(f"PRAGMA table_info({name})").fetchall()
            sqlite_cols = [(r["name"], bool(r["notnull"]) or bool(r["pk"]), bool(r["pk"])) for r in info]
            meta_cols = [(c.name, not c.nullable, c.primary_key) for c in table.columns]
            assert meta_cols == sqlite_cols, name
    finally:
        con.close()


# ------------------------------------------------------------------ Postgres, until it is ported
def test_an_unported_store_call_on_postgres_fails_by_name() -> None:
    """On Postgres ``Store.con`` refuses every use and says which, so a statement not yet ported
    never runs SQLite's SQL there. Fails if ``Unported`` let a call through."""
    con = store_engine.Unported()
    with pytest.raises(
        NotImplementedError, match=r"not ported to Postgres yet \(#1018\).*Store\.con\.execute"
    ):
        con.execute("SELECT 1")
    with pytest.raises(NotImplementedError, match="in_transaction"):
        with db.tx(con):  # type: ignore[arg-type]
            pass


def test_a_postgres_row_reads_by_name_and_position() -> None:
    row = store_engine.Row((1, "x"), ["id", "name"])
    assert (row[0], row["name"], len(row), row.keys(), tuple(row)) == (1, "x", 2, ["id", "name"], (1, "x"))
    assert row == (1, "x") and hash(row) == hash((1, "x")) and "Row((1, 'x'))" == repr(row)
    with pytest.raises(IndexError):
        row["missing"]


def test_a_postgres_engine_is_only_for_a_postgres_url(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        store_engine.postgres_engine(store_engine.resolve("", tmp_path / "switchboard.db"))


@pytest.mark.postgres
def test_a_postgres_url_makes_a_psycopg_engine(tmp_path: Path) -> None:
    """Making the engine imports psycopg, which only the `postgres` extra installs: the CI job that has
    it runs this (and fails it without the driver, SWITCHBOARD_REQUIRE_POSTGRES=1); elsewhere it skips."""
    if os.environ.get("SWITCHBOARD_REQUIRE_POSTGRES") != "1":
        pytest.importorskip("psycopg")
    engine = store_engine.postgres_engine(store_engine.resolve(PG, tmp_path / "x.db"))
    try:
        assert engine.dialect.name == "postgresql" and engine.dialect.driver == "psycopg"
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_a_per_engine_statement_runs_its_own_engines_text(store_on: Store) -> None:
    """A ``PerEngine`` statement runs the text written for the engine the store is on, and never the
    other's (#1026): SQLite's ``instr`` is not Postgres's, so running the wrong one fails. Fails if the
    seam picks one text for both."""
    both = store_engine.PerEngine(
        sqlite=sa.text("SELECT instr(:s, '~'), 'sqlite'"),
        postgresql=sa.text("SELECT strpos(CAST(:s AS TEXT), '~'), 'postgresql'"),
    )
    assert tuple(store_on.sql.one(both, {"s": "#a~b"})) == (3, store_on.sql.backend)
