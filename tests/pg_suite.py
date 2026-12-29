"""The whole suite on Postgres (DESIGN.md §4.4, #1030): every test home's default store is a Postgres schema
of its own.

``SWITCHBOARD_TEST_STORE=postgres`` (with ``SWITCHBOARD_TEST_POSTGRES_URL``) turns it on, and CI's
``postgres-suite`` job sets both. Then the store URL a home resolves to when its setting is empty (``""``, the
default every test has) is not ``sqlite:///<home>/switchboard.db`` but the test database with a schema of
that home's own: ``...?options=-csearch_path%3Dsbh_<hash>&application_name=sbh_<hash>``. It is the same URL
a self-hoster could set, and it reaches the broker by the product's own path: ``store_engine.resolve`` in
this process (every in-process broker, ``config.load`` and the CLI's commands), and ``SWITCHBOARD_STORE_URL``
in a child's environment (``conftest.child_env``, for a child given ``SWITCHBOARD_HOME``). A test that is
about SQLite's file itself (its pragmas, a migration, a backup) is marked ``sqlite_only`` with its reason, and
is skipped here: it runs in every other job.

A schema is made when its home first resolves, and dropped at the end of a test once its home is gone or
was the test's own ``tmp_path``, and no connection is named for it (``application_name``): a home a module
or session fixture keeps keeps its schema, across its broker's restarts, until the home is removed. What is
left is dropped when the run ends.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    import store_view
except ImportError:  # imported as tests.pg_suite, from the repository's root (scripts/bench_broker.py)
    from tests import store_view

STORE_ENV = "SWITCHBOARD_TEST_STORE"
ON = os.environ.get(STORE_ENV, "").strip().lower() == "postgres"
SCHEMA_PREFIX = "sbh_"

_lock = threading.Lock()
_made: dict[str, Path] = {}  # this process's schemas not dropped yet, and each one's home
_opened: dict[str, Any] = {}  # a home's file -> the StoreURL its broker last opened (in this process)
_admin: Any = None
_base_url = ""


def start(base_url: str) -> None:
    """Patch the default store of every home onto Postgres (called once, from conftest, when ``ON``)."""
    global _base_url
    from switchboard import store_engine

    if not base_url:
        raise RuntimeError(f"{STORE_ENV}=postgres needs SWITCHBOARD_TEST_POSTGRES_URL")
    _base_url = base_url
    real = store_engine.resolve

    def resolve(raw: str, db_path: str | os.PathLike) -> store_engine.StoreURL:
        if raw.strip():
            return real(raw, db_path)
        return real(url_for(db_path), db_path)

    resolve.__wrapped__ = real  # type: ignore[attr-defined]
    store_engine.resolve = resolve  # type: ignore[assignment]

    # the store each in-process broker opened, by its home's file: a test that names its broker's store
    # (a SQLite file, or a schema of its own) has ``home_store`` read that one, not the home's default
    from switchboard import store_open

    real_open = store_open.open_store

    def open_store(raw: str, db_path: str | os.PathLike, clock: Any) -> Any:
        opened = real_open(raw, db_path, clock)
        _opened[str(Path(db_path).resolve())] = opened.url
        opened.store._pg_suite_thread = (
            threading.get_ident()
        )  # the broker's loop: the lifespan opens it there
        return opened

    store_open.open_store = open_store  # type: ignore[assignment]

    # One connection takes one thread: a second thread's statement lands inside the loop's transaction, or
    # finds its marker, and on SQLite one thread's read can take the other's row (#1274). A test's calls on a
    # running broker's ``state.store`` run on its loop (``store_view.py``, #1275). What reaches the
    # connection from another thread anyway (``state.store.sql`` itself, a store a test took from
    # ``state.service``) still needs a lock here: each statement and each whole transaction holds its
    # connection's, so that thread waits for the loop's transaction to end. The broker itself never does this
    # (its store is the loop's alone, and a worker thread has a connection of its own, ``Opened.reader``).
    from contextlib import contextmanager as _cm

    real_init = store_engine.PostgresStatements.__init__
    real_execute = store_engine.PostgresStatements._execute
    real_tx = store_engine.PostgresStatements._tx

    def init(self: Any, engine: Any) -> None:
        real_init(self, engine)
        self._pg_suite_lock = threading.RLock()

    def execute(self: Any, stmt: Any, params: Any) -> Any:
        with self._pg_suite_lock:
            return real_execute(self, stmt, params)

    @_cm
    def tx(self: Any) -> Iterator[None]:
        with self._pg_suite_lock, real_tx(self):
            yield

    store_engine.PostgresStatements.__init__ = init  # type: ignore[method-assign]
    store_engine.PostgresStatements._execute = execute  # type: ignore[method-assign]
    store_engine.PostgresStatements._tx = tx  # type: ignore[method-assign]


def _engine() -> Any:
    global _admin
    if _admin is None:
        from switchboard import store_engine

        _admin = store_engine.postgres_engine(store_engine.StoreURL("postgresql", _psycopg(_base_url)))
    return _admin


def _psycopg(url: str) -> str:
    return (
        url.replace("postgresql://", "postgresql+psycopg://", 1) if url.startswith("postgresql://") else url
    )


def schema_for(db_path: str | os.PathLike) -> str:
    """The schema of a home: a hash of its database's path, so one home is one schema in any process."""
    digest = hashlib.sha256(str(Path(db_path).resolve()).encode()).hexdigest()[:24]
    return SCHEMA_PREFIX + digest


def url_for(db_path: str | os.PathLike) -> str:
    """The home's Postgres store URL; its schema is made the first time."""
    import sqlalchemy as sa

    schema = schema_for(db_path)
    with _lock:
        if schema not in _made:
            with _engine().begin() as c:
                c.execute(sa.text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
            _made[schema] = Path(db_path).resolve().parent
    sep = "&" if "?" in _base_url else "?"
    options = quote(f"-csearch_path={schema}", safe="")
    return f"{_psycopg(_base_url)}{sep}options={options}&application_name={schema}"


def drop_idle(local: list[Path]) -> None:
    """At the end of a test: drop this process's schemas whose home is gone (a ``tmp_home`` removed) or lies
    in one of ``local`` (the test's own ``tmp_path``), and that no connection is named for. A home a module or
    session fixture keeps, its broker stopped and started again between tests, keeps its schema and its rows
    until the home is removed."""
    import sqlalchemy as sa

    with _lock:
        done = [
            schema
            for schema, home in _made.items()
            if not home.exists() or any(home == d or d in home.parents for d in local)
        ]
        if not done:
            return
        with _engine().begin() as c:
            busy = {
                r[0]
                for r in c.execute(
                    sa.text(
                        "SELECT application_name FROM pg_stat_activity WHERE application_name LIKE 'sbh_%'"
                    )
                )
            }
            for schema in sorted(set(done) - busy):
                c.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
                del _made[schema]


def finish() -> None:
    """The end of the run: every schema this process made, dropped."""
    global _admin
    import sqlalchemy as sa

    with _lock:
        if _admin is None:
            return
        with _admin.begin() as c:
            for schema in sorted(_made):
                c.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        _made.clear()
        _admin.dispose()
        _admin = None


@contextmanager
def home_store(db_path: str | os.PathLike, *, readonly: bool = False) -> Iterator[Any]:
    """A store on a home's own database, beside its broker, for a test that reads or plants rows from outside
    it (the fake agent's token): SQLite's file on its own connection, or (the Postgres run) the home's schema
    on a connection of its own. Either way it is the store the home's broker opens by default."""
    from switchboard import db, store_engine
    from switchboard.clock import SystemClock
    from switchboard.store import Store

    url = _opened.get(str(Path(db_path).resolve())) or store_engine.resolve("", db_path)
    if url.backend == store_engine.SQLITE:
        con = db.connect(db_path, readonly=readonly)
        try:
            yield Store(con, SystemClock())
        finally:
            con.close()
        return
    engine = store_engine.postgres_engine(url)
    sql = store_engine.PostgresStatements(engine)
    try:
        yield Store.on_postgres(sql, SystemClock())
    finally:
        sql.close()
        engine.dispose()


# ---------------------------------------------------------------- raw SQL beside a broker
def _qmarks(sql: str) -> str:
    """SQLite's ``?`` placeholders as psycopg's ``%s`` (a literal ``%`` doubled), outside quotes."""
    out, quote_ch = [], ""
    for ch in sql:
        if quote_ch:
            out.append("%%" if ch == "%" else ch)
            if ch == quote_ch:
                quote_ch = ""
        elif ch in "'\"":
            quote_ch = ch
            out.append(ch)
        elif ch == "?":
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
    return "".join(out)


class _Cursor:
    """Rows read already, handed out one at a time as SQLite's own cursor does: what a loop left is still
    there for ``fetchone``."""

    def __init__(self, rows: list[Any], rowcount: int, lastrowid: int | None = None):
        self._rows = iter(rows)
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def fetchone(self) -> Any:
        return next(self._rows, None)

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def __iter__(self) -> Iterator[Any]:
        return self

    def __next__(self) -> Any:
        return next(self._rows)


class RawPostgres:
    """What a test used ``sqlite3.Connection.execute`` for beside its broker (a read of a table, a row
    planted), on the home's Postgres schema: ``?`` placeholders, rows by name and position. Autocommit, as
    SQLite's connection is; ``commit`` is a no-op. SQL only SQLite speaks fails here as it should."""

    def __init__(self, engine: Any, *, own: bool):
        self._engine = engine
        self._own = own
        self._raw = engine.raw_connection()
        self._raw.driver_connection.autocommit = True

    def execute(self, sql: str, params: Any = ()) -> _Cursor:
        from switchboard.store_engine import Row

        cur = self._raw.driver_connection.cursor()
        cur.execute(_qmarks(sql), tuple(params) if params else None)  # type: ignore[arg-type]
        if cur.description is None:
            return _Cursor([], cur.rowcount)
        keys = [d.name for d in cur.description]
        return _Cursor([Row(r, keys) for r in cur.fetchall()], cur.rowcount)

    def executemany(self, sql: str, rows: Any) -> None:
        for r in rows:
            self.execute(sql, r)

    def commit(self) -> None:
        pass

    def close(self) -> None:
        self._raw.close()
        if self._own:
            self._engine.dispose()

    def __enter__(self) -> RawPostgres:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def raw_db(db_path: str | os.PathLike, *, readonly: bool = False) -> Any:
    """A connection of its own to a home's database, for raw SQL beside its broker: SQLite's file
    (read-only when asked, as ``file:...?mode=ro`` was), or the home's Postgres schema."""
    import sqlite3

    from switchboard import store_engine

    url = store_engine.resolve("", db_path)
    if url.backend == store_engine.SQLITE:
        if readonly:
            return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        return sqlite3.connect(db_path, timeout=5)
    return RawPostgres(store_engine.postgres_engine(url), own=True)


class _OnStore:
    """Raw SQL on a Postgres store's own connection, from the thread that uses it (the broker's loop): inside
    the store's open transaction when there is one (a row planted beside its own writes sees them, and takes
    no second lock), else as one statement of its own. Every one drops the store's step cache, as a write
    through the store would."""

    def __init__(self, store: Any):
        self._store = store

    def execute(self, sql: str, params: Any = ()) -> _Cursor:
        from switchboard import store_engine
        from switchboard.store_engine import Row

        store = self._store
        store._written(frozenset({store_engine.ALL}))
        conn = store.sql.conn

        def run() -> _Cursor:
            result = conn.exec_driver_sql(_qmarks(sql), tuple(params) if params else ())
            if not result.returns_rows:
                return _Cursor([], result.rowcount)
            keys = list(result.keys())
            return _Cursor([Row(tuple(r), keys) for r in result.fetchall()], result.rowcount)

        with store.sql._pg_suite_lock:
            if store.sql.in_tx():
                return run()
            with conn.begin():
                return run()

    def executemany(self, sql: str, rows: Any) -> None:
        for r in rows:
            self.execute(sql, r)

    def commit(self) -> None:
        pass

    def close(self) -> None:
        pass


class _OnLoop:
    """Raw SQL on a running broker's SQLite connection, asked for from another thread than its loop: each
    statement runs on the loop, and its rows are read there before the cursor comes back (#1275)."""

    def __init__(self, con: Any, on: store_view.Loop):
        self._con = con
        self._on = on

    def execute(self, sql: str, params: Any = ()) -> Any:
        if not self._on.elsewhere():
            return self._con.execute(sql, params)

        def run() -> _Cursor:
            cur = self._con.execute(sql, params)
            return _Cursor(cur.fetchall(), cur.rowcount, cur.lastrowid)

        return self._on.run(run)

    def executemany(self, sql: str, rows: Any) -> None:
        rows = list(rows)
        self._on.run(lambda: self._con.executemany(sql, rows))

    def commit(self) -> None:
        self._on.run(self._con.commit)

    def close(self) -> None:
        pass


def raw(store: Any) -> Any:
    """Raw SQL on a running broker's own store: SQLite's connection itself (``Store.con``), and from another
    thread than the broker's loop, run on the loop; on Postgres the store's own connection when called on the
    thread that opened it (the broker's loop, through ``on_loop``), else a second connection to the same
    database (a read from the test's own thread)."""
    store, on = store_view.parts(store)
    if store.backend == "sqlite":
        return _OnLoop(store.con, on) if on is not None and on.elsewhere() else store.con
    if getattr(store, "_pg_suite_thread", None) == threading.get_ident():
        return _OnStore(store)
    return RawPostgres(store.sql.engine, own=False)


def stored_bytes(db_path: str | os.PathLike) -> bytes:
    """Everything a home's database holds, as bytes, for a test that checks a secret was never stored:
    SQLite's file and its WAL, or every row of every table in the home's Postgres schema, as text."""
    import sqlalchemy as sa

    from switchboard import store_engine

    url = store_engine.resolve("", db_path)
    if url.backend == store_engine.SQLITE:
        path = Path(db_path)
        wal = Path(str(path) + "-wal")
        return path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")
    engine = store_engine.postgres_engine(url)
    try:
        with engine.connect() as c:
            out = []
            for table in sa.inspect(c).get_table_names():
                for (row,) in c.execute(sa.text(f'SELECT t::text FROM "{table}" t')):
                    out.append(row)
            return "\n".join(out).encode()
    finally:
        engine.dispose()


def stored_text(db_path: str | os.PathLike) -> str:
    """Every row a home's database holds, as text, for a test that reads it for a secret: SQLite's
    ``iterdump`` (what these tests read before #1030), or every row of the home's Postgres schema."""
    import sqlite3

    from switchboard import store_engine

    url = store_engine.resolve("", db_path)
    if url.backend == store_engine.SQLITE:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            return "\n".join(con.iterdump())
        finally:
            con.close()
    return stored_bytes(db_path).decode()
