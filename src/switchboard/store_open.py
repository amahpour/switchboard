"""Opening a home's store on the engine its store URL names (DESIGN.md §4.4, #1030).

SQLite, the default, is exactly what the broker opened before there were two engines: ``db.open_db`` on the
home's switchboard.db, which creates it or migrates an older one after a verified backup (§27.6). Postgres
is a database the self-hoster runs: an engine from the URL (psycopg 3, the ``postgres`` extra), the schema's
revisions brought to head under an advisory lock (``schema_revisions.upgrade_postgres``, §4.2), and a store
whose every statement runs through ``PostgresStatements`` (§4.1, §4.3).

What a Postgres store can't do yet is refused by name, never run against SQLite's file: a backup and a
restore (``backup.refuse_postgres``) and deleting a room (``store.Unsupported``). ``switchboard report``
reads it (``postgres_reader``) and changes nothing.

Nothing here repeats the URL, which can hold a password: an error is the driver's first line (libpq never
quotes a password) under a fixed message.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa

from switchboard import db, store_engine
from switchboard.clock import Clock
from switchboard.store import Store
from switchboard.store_engine import StoreURL, StoreURLError

DRIVER_MISSING = (
    "a Postgres store needs the postgres extra (psycopg 3): install switchboard-chat[postgres],"
    " e.g. pip install 'switchboard-chat[postgres]'"
)
REASON_MAX = 300  # the driver's reason, cut to a line a log or a terminal can hold


def _reason(e: BaseException) -> str:
    """The first line of what the driver said, never the URL: ``sa.exc`` adds the statement and a link."""
    orig = getattr(e, "orig", None) or e
    text = str(orig).strip().splitlines()
    line = text[0] if text else type(orig).__name__
    return line[:REASON_MAX]


def postgres_engine(store: StoreURL) -> sa.Engine:
    """Postgres's engine, with a clear message when the driver isn't installed."""
    try:
        return store_engine.postgres_engine(store)
    except ImportError:
        raise StoreURLError(DRIVER_MISSING) from None


def upgrade(engine: sa.Engine) -> int:
    """The schema's revisions to head (§4.2), with a refusal that names the database's own reason."""
    from switchboard import schema_revisions

    try:
        return schema_revisions.upgrade_postgres(engine)
    except db.SchemaError:
        raise
    except sa.exc.SQLAlchemyError as e:
        raise StoreURLError(f"can't open the Postgres store: {_reason(e)}") from None


def prepare(raw: str, db_path: str | os.PathLike) -> StoreURL:
    """What ``switchboard start`` runs under the home's lock, before anything listens (``daemon``): SQLite's
    file created or migrated (§27.6), or the Postgres database reached and brought to head, so a refusal is
    on stderr and not only in broker.log. Raises ``StoreURLError`` or ``db.SchemaError``."""
    store = store_engine.check_start(raw, db_path)
    if store.backend == store_engine.SQLITE:
        db.open_db(db_path).close()
        return store
    engine = postgres_engine(store)
    try:
        upgrade(engine)
    finally:
        engine.dispose()
    return store


@dataclass
class Opened:
    """A store the broker opened, and what closes it. ``engine`` is Postgres's (None on SQLite)."""

    store: Store
    url: StoreURL
    db_path: str | os.PathLike
    engine: sa.Engine | None = None
    _sql: Any = field(default=None, repr=False)

    @contextmanager
    def reader(self) -> Iterator[Store]:
        """A store on a connection of its own, for a read a worker thread runs off the event loop (the usage
        page, §61): SQLite's file opened read-only, or a second connection from Postgres's pool. It never
        touches the broker's own connection."""
        if self.engine is None:
            con = db.connect(self.db_path, readonly=True)
            try:
                yield Store(con, self.store.clock)
            finally:
                con.close()
            return
        sql = store_engine.PostgresStatements(self.engine)
        try:
            yield Store.on_postgres(sql, self.store.clock)
        finally:
            sql.close()

    def close(self) -> None:
        """SQLite's WAL truncated and its file closed, or Postgres's connection and pool closed."""
        if self.engine is None:
            con: sqlite3.Connection = self.store.con
            try:
                db.checkpoint(con, "TRUNCATE")
            except sqlite3.Error:
                pass
            con.close()
            return
        try:
            self._sql.close()
        finally:
            self.engine.dispose()


def open_store(raw: str, db_path: str | os.PathLike, clock: Clock) -> Opened:
    """The broker's store, on the engine ``raw`` names (``""``: the home's own SQLite file)."""
    url = store_engine.check_start(raw, db_path)
    if url.backend == store_engine.SQLITE:
        con = db.open_db(db_path)  # a version-1 database is migrated here, after a backup (§27.6)
        return Opened(Store(con, clock), url, db_path)
    engine = postgres_engine(url)
    try:
        upgrade(engine)
        sql = store_engine.PostgresStatements(engine)
    except BaseException:
        engine.dispose()
        raise
    return Opened(Store.on_postgres(sql, clock), url, db_path, engine, sql)


@contextmanager
def postgres_reader(store: StoreURL) -> Iterator[Store]:
    """A store on a Postgres database, for a command that only reads (``switchboard report``): its schema is
    checked, never changed (``schema_revisions.check_postgres``), and the engine is closed afterwards."""
    from switchboard import schema_revisions

    engine = postgres_engine(store)
    try:
        try:
            schema_revisions.check_postgres(engine)
            sql = store_engine.PostgresStatements(engine)
        except sa.exc.SQLAlchemyError as e:
            raise StoreURLError(f"can't read the Postgres store: {_reason(e)}") from None
        try:
            yield Store.on_postgres(sql)
        except sa.exc.SQLAlchemyError as e:  # a read that failed says why in a line, as SQLite's does
            raise StoreURLError(f"can't read the Postgres store: {_reason(e)}") from None
        finally:
            sql.close()
    finally:
        engine.dispose()
