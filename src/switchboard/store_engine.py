"""The store's engine: one SQLAlchemy 2 Core engine from a store URL, and the seam the store runs
its ported statements through (DESIGN.md §4.1, #1018, #1024).

A home's store URL is ``sqlite:///<home>/switchboard.db`` unless the setting says otherwise
(``store_url`` in config.toml, or ``SWITCHBOARD_STORE_URL``, which wins; ``config.py``). The setting accepts a
Postgres URL, ``postgresql+psycopg://...``, and the broker refuses one at start until the rest of
#1018 has landed: a half-ported store must never be what a person runs. Tests may still open one.

**SQLite is unchanged.** Its engine's connections come from ``db.connect`` (the creator, so the
pragmas, ``isolation_level=None`` and the busy timeout stay in that one place), on a pool of the one
connection that never resets it: the store still runs every statement on that ``sqlite3.Connection``,
in-process, inside ``db.tx``'s ``BEGIN IMMEDIATE``.

**How a statement runs during the port** (the seam, ``Statements``). The store's old statements stay
as they are, ``?`` placeholders on ``Store.con``. A ported one is a SQLAlchemy ``text()`` with named
binds (or a Core construct where the engines differ) and runs through ``Store.sql``:

- on SQLite, ``SQLiteStatements`` compiles it once with SQLite's dialect and executes the compiled
  ``?`` string on the same ``sqlite3.Connection``, so a ported and an unported statement share one
  connection and one transaction, and nothing about SQLite's behaviour or speed moves. SQLAlchemy's
  own ``Connection`` is not used here: its transaction bookkeeping would commit or roll back
  ``db.tx``'s transaction behind its back;
- on Postgres, ``PostgresStatements`` executes it on one SQLAlchemy ``Connection``. ``Store.con``
  there is ``Unported``, which refuses every use by name, so a statement not yet ported fails loudly
  and never runs SQLite's SQL on Postgres.

Both return rows that read by name and by position, as ``sqlite3.Row`` does.

**What a ported statement may use** (#1026): named binds; ``RETURNING`` in place of ``lastrowid``;
``ON CONFLICT ... DO UPDATE`` or ``DO NOTHING`` (both engines, in place of ``INSERT OR IGNORE``); the
time from the store's ``Clock`` as a bind; JSON as text. Where the engines' SQL must differ (SQLite's
``instr`` is Postgres's ``strpos``, its JSON functions are Postgres's ``jsonb`` operators, a ``CROSS
JOIN`` that orders SQLite's plan), the statement is a ``PerEngine``: one text for each, run by whichever
engine the store is on, so SQLite's statement stays exactly what it was. A unique key's violation is
one of ``INTEGRITY_ERRORS`` on either engine.
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, Protocol, cast

import sqlalchemy as sa
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.elements import TextClause

SQLITE = "sqlite"
POSTGRES = "postgresql"
URL_MAX = 2048  # a setting from outside is cut to a length (CLAUDE.md); no real URL is near this
POSTGRES_DRIVER = "postgresql+psycopg"
AUTOCOMMIT = "AUTOCOMMIT"  # a lone statement on Postgres: one round trip (#1029)
TX_LEVEL = "READ COMMITTED"  # a transaction on Postgres: its default level, as before #1029
NOT_SUPPORTED_YET = (
    "a Postgres store is not supported yet (#1018): leave store_url and SWITCHBOARD_STORE_URL"
    " unset to use this home's SQLite file"
)


class StoreURLError(ValueError):
    """A store URL the setting or the start refuses. Its message never holds the URL, which can
    carry a password."""


@dataclass(frozen=True)
class StoreURL:
    """A checked store URL: ``backend`` is ``sqlite`` or ``postgresql``; ``path`` is the SQLite file.
    ``url`` is kept out of ``repr`` so a log of this object can't leak a password."""

    backend: str
    url: str = field(repr=False)
    path: Path | None = None


def default_url(db_path: str | os.PathLike) -> str:
    """The home's own file, exactly today's: ``sqlite:///`` and its absolute path."""
    return f"sqlite:///{Path(db_path).resolve()}"


def check_syntax(raw: str) -> str:
    """The setting's check (config.toml's ``store_url``, ``SWITCHBOARD_STORE_URL``): ``""`` (the
    default), a ``sqlite:///`` URL, or a Postgres one. Anything else fails closed. Returns it stripped."""
    url = raw.strip()
    if not url:
        return ""
    if len(url) > URL_MAX:
        raise StoreURLError(f"store_url is longer than {URL_MAX} characters")
    try:
        parsed = make_url(url)
    except ArgumentError:
        raise StoreURLError("store_url is not a URL (sqlite:///<path> or postgresql+psycopg://...)") from None
    if parsed.drivername == SQLITE:
        if not parsed.database or parsed.host or parsed.query:
            raise StoreURLError("store_url: a SQLite store is sqlite:///<path to the file>, with no host")
        return url
    if parsed.drivername in (POSTGRES, POSTGRES_DRIVER):
        if not parsed.host or not parsed.database:
            raise StoreURLError("store_url: a Postgres store names its host and database")
        return url
    raise StoreURLError("store_url must start sqlite:/// or postgresql+psycopg://")


def resolve(raw: str, db_path: str | os.PathLike) -> StoreURL:
    """The store URL a home uses: the default when ``raw`` is empty. A SQLite URL must name the home's
    own file, since backups, restore and ``switchboard report`` read that file. A Postgres URL comes
    back as one (``postgresql://`` gets psycopg's driver name); ``refuse_unsupported`` is the start's
    check."""
    url = check_syntax(raw) or default_url(db_path)
    parsed = make_url(url)
    if parsed.drivername == SQLITE:
        path = Path(parsed.database or "").resolve()  # never empty: check_syntax
        if path != Path(db_path).resolve():
            raise StoreURLError("store_url: a SQLite store is this home's own switchboard.db")
        return StoreURL(SQLITE, default_url(path), path)
    return StoreURL(POSTGRES, parsed.set(drivername=POSTGRES_DRIVER).render_as_string(hide_password=False))


def refuse_unsupported(store: StoreURL) -> None:
    """At start: only SQLite, until #1018's last part runs the whole suite on Postgres."""
    if store.backend != SQLITE:
        raise StoreURLError(NOT_SUPPORTED_YET)


class _SQLiteDialect(SQLiteDialect_pysqlite):
    """SQLite's dialect, minus what it does to each new connection: it adds a ``regexp`` function and
    replaces SQLite's own ``floor`` with Python's. A home's connection holds exactly what
    ``db.connect`` made, as it did before there was an engine."""

    supports_statement_cache = True  # what it changes is a connect hook, not how a statement compiles

    def on_connect(self) -> None:  # type: ignore[override]
        return None


registry.register("sqlite.switchboard", __name__, "_SQLiteDialect")


def check_start(raw: str, db_path: str | os.PathLike) -> StoreURL:
    """What the broker checks before it opens its store (``daemon.run_foreground``, the app's lifespan):
    the URL resolved against the home's file, and anything but SQLite refused."""
    store = resolve(raw, db_path)
    refuse_unsupported(store)
    return store


def sqlite_engine(connect: Callable[[], sqlite3.Connection]) -> sa.Engine:
    """SQLite's engine, whose one connection ``connect`` makes (``db.connect``: the pragmas). The
    pool never resets it (no ROLLBACK on return), so a checkout can't end ``db.tx``'s transaction."""
    return sa.create_engine(
        "sqlite+switchboard://", creator=connect, poolclass=StaticPool, pool_reset_on_return=None
    )


def sqlite_connection(engine: sa.Engine) -> sqlite3.Connection:
    """The engine's one ``sqlite3.Connection``, the one the store runs on. The checkout is given back
    at once: the pool keeps the connection open and, never resetting it, never touches it again."""
    checkout = engine.raw_connection()
    con = checkout.driver_connection
    checkout.close()
    return cast(sqlite3.Connection, con)


def postgres_engine(store: StoreURL, **kwargs: Any) -> sa.Engine:
    """Postgres's engine (psycopg 3, the ``postgres`` extra). ``kwargs`` go to ``create_engine``."""
    if store.backend != POSTGRES:
        raise ValueError("not a Postgres store URL")
    url: URL = make_url(store.url)
    return sa.create_engine(url, pool_pre_ping=True, **kwargs)


# --------------------------------------------------------------------------- the seam


@dataclass(frozen=True, slots=True)
class PerEngine:
    """One statement written for each engine, where their SQL must differ: ``Statements`` runs the one
    of the engine the store is on."""

    sqlite: sa.Executable
    postgresql: sa.Executable


# A unique key's or a foreign key's violation, as each engine raises it: SQLite's driver on its seam, and
# SQLAlchemy's wrapper of psycopg's on Postgres
INTEGRITY_ERRORS: tuple[type[Exception], ...] = (sqlite3.IntegrityError, sa.exc.IntegrityError)


class Row(Sequence[Any]):
    """A Postgres row that reads by position and by column name, as ``sqlite3.Row`` does."""

    __slots__ = ("_values", "_keys")

    def __init__(self, values: Sequence[Any], keys: Sequence[str]):
        self._values = tuple(values)
        self._keys = tuple(keys)

    def __getitem__(self, i: Any) -> Any:  # type: ignore[override]
        if isinstance(i, str):
            try:
                return self._values[self._keys.index(i)]
            except ValueError:
                raise IndexError(f"no such column: {i}") from None
        return self._values[i]

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> list[str]:
        return list(self._keys)

    def __eq__(self, other: object) -> bool:
        return tuple(self) == tuple(other) if isinstance(other, (Row, tuple)) else NotImplemented

    def __hash__(self) -> int:
        return hash(self._values)

    def __repr__(self) -> str:
        return f"Row({self._values!r})"


Params = Mapping[str, Any] | None
Stmt = sa.Executable | PerEngine


class Statements(Protocol):
    """What a ported store method runs its statements through. ``all`` returns every row, ``one``
    the first or None, ``run`` the number of rows a write touched; ``tx`` is ``db.tx``'s contract:
    one transaction, rolled back on any exception, a nested one joins the outer."""

    backend: str
    # called before a statement that writes, with the tables it writes (``writes_of``): the store's cache
    on_write: Callable[[frozenset[str]], None] | None

    def all(self, stmt: Stmt, params: Params = None) -> list[Any]: ...

    def one(self, stmt: Stmt, params: Params = None) -> Any | None: ...

    def run(self, stmt: Stmt, params: Params = None) -> int: ...

    def tx(self) -> AbstractContextManager[None]: ...

    def in_tx(self) -> bool:
        """Whether a transaction is open: the store's cache serves no read inside one (``Store._cached``)."""
        ...


_SQLITE = _SQLiteDialect()


class _Plan(NamedTuple):
    """A statement compiled for SQLite: its ``?`` string, the binds in their order, and the processors
    of the typed ones (a JSON bind becomes its text, as SQLAlchemy would send it)."""

    sql: str
    names: tuple[str, ...]
    procs: dict[str, Callable[[Any], Any]]
    compiled: Any


# text() statements compiled for SQLite, by their text and their binds' types: ported statements are
# literals in store.py, so this holds one entry for each and no more
_plans: dict[tuple[str, tuple[tuple[str, str], ...]], _Plan] = {}


def _cache_key(stmt: TextClause) -> tuple[str, tuple[tuple[str, str], ...]] | None:
    """A ``text()``'s text and its typed binds; None (compiled each time) when a bind carries a value
    of its own, which the compiled form would keep."""
    binds = []
    for name, b in sorted(stmt._bindparams.items()):
        if b.value is not None or b.callable is not None:
            return None
        # repr is what tells two typed binds apart (it is slow, so an untyped one skips it)
        binds.append((name, "" if b.type._isnull else repr(b.type)))
    return stmt.text, tuple(binds)


# the same plans by the statement object itself, which holds it so its id can't be reused: a ported
# statement is a module constant, so this finds it without rebuilding its key from its binds each time
# (most of the seam's cost on a statement of many binds). Cleared when full, for a text() made per call.
_plans_by_stmt: dict[int, tuple[sa.Executable, _Plan]] = {}
_PLANS_BY_STMT_MAX = 4096


def _compile_sqlite(stmt: sa.Executable) -> _Plan:
    hit = _plans_by_stmt.get(id(stmt))
    if hit is not None and hit[0] is stmt:
        return hit[1]
    key = _cache_key(stmt) if isinstance(stmt, TextClause) else None
    plan = _plans.get(key) if key is not None else None
    if plan is None:
        compiled = stmt.compile(dialect=_SQLITE)  # type: ignore[attr-defined]
        if compiled.post_compile_params:
            # an expanding bind (an IN list) needs its values at compile time; the port adds it when an
            # area needs one, rather than this guessing
            raise TypeError("an expanding bind isn't supported on SQLite's seam yet")
        if compiled.positiontup is None:  # pragma: no cover - SQLite's dialect is always qmark
            raise TypeError("expected a positional compile for SQLite")
        procs = dict(compiled._bind_processors)
        plan = _Plan(str(compiled), tuple(compiled.positiontup), procs, None if key else compiled)
        if key is not None:
            _plans[key] = plan
    if key is not None:
        if len(_plans_by_stmt) >= _PLANS_BY_STMT_MAX:
            _plans_by_stmt.clear()
        _plans_by_stmt[id(stmt)] = (stmt, plan)
    return plan


# What a statement writes (#1029): the tables named after INSERT INTO, UPDATE, DELETE FROM or REPLACE INTO
# anywhere in its text (a CTE's write included). A statement that reads only writes nothing; one that is
# neither a read nor a write the pattern sees (a PRAGMA, a CREATE) counts as writing every table, ALL.
ALL = "*"
_WRITE_TARGET = re.compile(
    r"\b(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM|REPLACE\s+INTO)\s+\"?(\w+)",
    re.IGNORECASE,
)
_READ_HEAD = re.compile(r"\s*(?:SELECT|WITH|VALUES)\b", re.IGNORECASE)
_NO_WRITES: frozenset[str] = frozenset()
_writes_by_stmt: dict[int, tuple[sa.Executable, frozenset[str]]] = {}


def writes_of_text(sql: str) -> frozenset[str]:
    """The tables a statement's text writes, lower case; ``{ALL}`` when it can't say."""
    # DO UPDATE SET, FOR UPDATE: an upsert's own table is named by its INSERT, and a lock writes nothing
    found = {
        t.lower() for t in _WRITE_TARGET.findall(sql) if t.upper() not in ("SET", "OF", "SKIP", "NOWAIT")
    }
    if found:
        return frozenset(found)
    return _NO_WRITES if _READ_HEAD.match(sql) else frozenset({ALL})


def writes_of(stmt: sa.Executable) -> frozenset[str]:
    """``writes_of_text`` of a statement, kept by the statement itself (a ported one is a constant)."""
    hit = _writes_by_stmt.get(id(stmt))
    if hit is not None and hit[0] is stmt:
        return hit[1]
    if isinstance(stmt, TextClause):
        tables = writes_of_text(stmt.text)
    elif getattr(stmt, "is_select", False):
        tables = _NO_WRITES
    elif getattr(stmt, "is_dml", False) and getattr(stmt, "table", None) is not None:
        tables = frozenset({str(stmt.table.name).lower()})  # type: ignore[attr-defined]
    else:
        tables = frozenset({ALL})
    if len(_writes_by_stmt) >= _PLANS_BY_STMT_MAX:
        _writes_by_stmt.clear()
    _writes_by_stmt[id(stmt)] = (stmt, tables)
    return tables


class SQLiteStatements:
    """A ported statement on SQLite: compiled to SQLite's ``?`` form and run on the store's own
    ``sqlite3.Connection``, in the same transaction as every unported statement (``db.tx``)."""

    backend = SQLITE
    on_write: Callable[[frozenset[str]], None] | None = None

    def __init__(self, con: sqlite3.Connection):
        self.con = con

    def in_tx(self) -> bool:
        return self.con.in_transaction

    def _execute(self, stmt: Stmt, params: Params) -> sqlite3.Cursor:
        one = stmt.sqlite if isinstance(stmt, PerEngine) else stmt
        plan = _compile_sqlite(one)
        if self.on_write is not None:
            tables = writes_of(one)
            if tables:
                self.on_write(tables)
        given = params or {}
        # a cached text() has no values of its own, so the caller's are all there is; any other
        # statement may carry some (a Core insert's .values()), which construct_params merges in
        values = given if plan.compiled is None else plan.compiled.construct_params(dict(given))
        args = []
        for name in plan.names:
            try:
                v = values[name]
            except KeyError:
                raise sa.exc.ArgumentError(f"a value is required for bind parameter {name!r}") from None
            p = plan.procs.get(name)
            args.append(p(v) if p is not None and v is not None else v)
        return self.con.execute(plan.sql, args)

    def all(self, stmt: Stmt, params: Params = None) -> list[Any]:
        return self._execute(stmt, params).fetchall()

    def one(self, stmt: Stmt, params: Params = None) -> Any | None:
        return self._execute(stmt, params).fetchone()

    def run(self, stmt: Stmt, params: Params = None) -> int:
        return self._execute(stmt, params).rowcount

    def tx(self) -> AbstractContextManager[None]:
        from switchboard import db  # db imports this module

        # db.tx itself, not a wrapper of it: one generator a transaction, as the unported statements have
        return cast(AbstractContextManager[None], db.tx(self.con))


class PostgresStatements:
    """A ported statement on Postgres, on one SQLAlchemy ``Connection``. Outside ``tx`` each
    statement commits on its own, as on SQLite's autocommit connection.

    **A lone statement runs in autocommit** (#1029): the connection's isolation level is ``AUTOCOMMIT``,
    so a statement outside ``tx`` is one round trip, not three (``BEGIN``, the statement, ``COMMIT``), and
    still commits on its own as before. ``tx`` sets ``READ COMMITTED`` (Postgres's default, what every
    transaction ran at before) for its one transaction and puts autocommit back after it, so a
    transaction's ``BEGIN``, rollback on any exception and ``COMMIT`` are as they were. Neither switch is
    a round trip: psycopg sends the level with the ``BEGIN``."""

    backend = POSTGRES
    on_write: Callable[[frozenset[str]], None] | None = None

    def __init__(self, engine: sa.Engine):
        self.engine = engine
        self.conn = engine.connect()
        self.conn.execution_options(isolation_level=AUTOCOMMIT)
        self._depth = 0  # how deep in tx(): a nested one joins the outer

    def _execute(self, stmt: Stmt, params: Params) -> tuple[list[Row], int]:
        """The rows and the rowcount."""
        if isinstance(stmt, PerEngine):
            stmt = stmt.postgresql
        if self.on_write is not None:
            tables = writes_of(stmt)
            if tables:
                self.on_write(tables)
        if self._depth:
            result = self.conn.execute(stmt, dict(params or {}))
            return self._rows(result)
        # SQLAlchemy marks a transaction even in autocommit; nothing of it is sent, and closing it at once
        # leaves the connection free for tx() to change its level
        with self.conn.begin():
            result = self.conn.execute(stmt, dict(params or {}))
            return self._rows(result)

    @staticmethod
    def _rows(result: sa.CursorResult[Any]) -> tuple[list[Row], int]:
        if not result.returns_rows:
            return [], int(result.rowcount)
        keys = list(result.keys())
        return [Row(tuple(r), keys) for r in result.fetchall()], int(result.rowcount)

    def all(self, stmt: Stmt, params: Params = None) -> list[Any]:
        return self._execute(stmt, params)[0]

    def one(self, stmt: Stmt, params: Params = None) -> Any | None:
        rows = self.all(stmt, params)
        return rows[0] if rows else None

    def run(self, stmt: Stmt, params: Params = None) -> int:
        return self._execute(stmt, params)[1]

    def in_tx(self) -> bool:
        return self._depth > 0

    @contextmanager
    def _tx(self) -> Iterator[None]:
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        self.conn.execution_options(isolation_level=TX_LEVEL)
        self._depth = 1
        try:
            with self.conn.begin():
                yield
        finally:
            self._depth = 0
            self.conn.execution_options(isolation_level=AUTOCOMMIT)

    def tx(self) -> AbstractContextManager[None]:
        return self._tx()

    def close(self) -> None:
        self.conn.close()


class Unported:
    """``Store.con`` on Postgres: every use is refused by name, so a store method whose statements
    aren't ported yet fails loudly instead of running SQLite's SQL on Postgres (#1018)."""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):  # copy, pickle and the like probe for these; they are just absent
            raise AttributeError(name)
        raise NotImplementedError(
            f"this store call is not ported to Postgres yet (#1018): it used Store.con.{name}"
        )
