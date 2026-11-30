"""The schema's revisions from 65 on, for both engines, through Alembic (DESIGN.md §4.2, #1018, #1025).

Each revision is a file in ``versions/``, named ``schema_<N>``: the schema version it makes, one more than
the one before it. The baseline, ``schema_65``, is the last of ``db.py``'s steps. Every revision ends with
``set_version(N)``, which moves ``meta.schema_version``, the number an older switchboard checks, so that
release refuses a database a newer one has moved on (``db.migrate``).

**SQLite** (``upgrade_sqlite``, run by ``db.migrate`` once ``db.py``'s steps have the database at 65): a
home at 65 with no revision recorded is stamped at the baseline, its tables untouched; a home behind the
newest revision is backed up first (``db.backup_verified``, the same verified 0600 ``.vN.bak`` the steps
take, unless they just took one this start), then every revision it lacks runs in one ``BEGIN IMMEDIATE``
with the version and the integrity checked before the commit. A revision recorded that disagrees with
``meta.schema_version``, or one newer than this release knows, is refused.

**Postgres** (``upgrade_postgres``): every revision a database lacks runs in one transaction, from the
baseline, which creates the tables of ``schema.METADATA``. A broker on Postgres runs it at start, under the
home lock and before it listens (``store_open``, §4.4).
"""

from __future__ import annotations

import functools
import os
import re
import sqlite3
from pathlib import Path

import sqlalchemy as sa
from alembic import command, op
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

from switchboard import db, schema, store_engine

SCRIPT_LOCATION = Path(__file__).resolve().parent
REVISION_RE = re.compile(r"schema_([1-9][0-9]{1,5})")
BASELINE = f"schema_{schema.SCHEMA_BASELINE}"
# one Postgres transaction-scoped lock for the revisions, so two processes never run them at once
PG_LOCK_KEY = 0x5B_1025


def version_of(revision: str) -> int:
    """The schema version a revision id names: ``schema_66`` is 66. Any other id is refused."""
    m = REVISION_RE.fullmatch(revision)
    if m is None:
        raise db.SchemaError(f"not a switchboard schema revision: {revision[:40]!r}")
    return int(m.group(1))


def set_version(version: int) -> None:
    """The last step of every revision: ``meta.schema_version`` becomes ``version``, the number an older
    switchboard checks (and refuses when it is newer than its own)."""
    meta = schema.META
    op.execute(meta.update().where(meta.c.key == "schema_version").values(value=str(int(version))))


def config(connection: sa.Connection | None = None, location: str | os.PathLike | None = None) -> Config:
    """Alembic's config for these revisions; ``env.py`` runs on ``connection``."""
    cfg = Config()
    cfg.set_main_option("script_location", str(location or SCRIPT_LOCATION))
    cfg.attributes["connection"] = connection
    return cfg


def script(location: str | os.PathLike | None = None) -> ScriptDirectory:
    """The revisions, read once a process for each place: they are files of the installed package."""
    return _script(str(location or SCRIPT_LOCATION))


@functools.lru_cache(maxsize=8)
def _script(location: str) -> ScriptDirectory:
    return ScriptDirectory.from_config(config(location=location))


def head_version(location: str | os.PathLike | None = None) -> int:
    """The schema version of the newest revision: what this release makes (``db.SCHEMA_VERSION``)."""
    heads = script(location).get_heads()
    if len(heads) != 1:
        raise db.SchemaError(f"the schema revisions have {len(heads)} heads, not one")
    return version_of(heads[0])


def _meta_version(c: sa.Connection) -> int | None:
    row = c.execute(sa.select(schema.META.c.value).where(schema.META.c.key == "schema_version")).first()
    return int(row[0]) if row else None


def _recorded(c: sa.Connection) -> str | None:
    """The revision Alembic recorded, or None."""
    return MigrationContext.configure(c).get_current_revision()


def _sqlite_engine(con: sqlite3.Connection) -> sa.Engine:
    """An engine on ``con`` itself, whose transactions are ``BEGIN IMMEDIATE``: the driver is in
    autocommit (``isolation_level=None``), so SQLAlchemy's begin says nothing unless told."""
    engine = store_engine.sqlite_engine(lambda: con)

    @sa.event.listens_for(engine, "begin")
    def _begin(c: sa.Connection) -> None:
        c.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def _check_known(c: sa.Connection, head: int) -> tuple[int, str | None]:
    """The database's schema version and recorded revision, refused when they disagree or are newer
    than this release's revisions."""
    v = _meta_version(c)
    if v is None:
        raise db.SchemaError("the database has no schema version")
    if v > head:
        raise db.SchemaError(f"database schema version {v} is newer than this release's {head}")
    rev = _recorded(c)
    if rev is not None and version_of(rev) != v:
        raise db.SchemaError(f"the database is schema version {v}, but its recorded revision is {rev}")
    return v, rev


def upgrade_sqlite(
    con: sqlite3.Connection,
    *,
    backup_to: str | os.PathLike | None,
    backed_up: bool = False,
    location: str | os.PathLike | None = None,
) -> int:
    """A SQLite home that ``db.py``'s steps have at the baseline or later: stamp it at the baseline when
    no revision is recorded (its tables untouched), then, if it is behind, back it up to ``backup_to``
    (verified, 0600, never overwriting; skipped when ``backed_up``: ``db.py``'s steps just took this
    start's backup, or the database is new) and run every revision it lacks in one transaction.
    Returns the schema version it is at."""
    if con.in_transaction:
        raise db.SchemaError("the schema revisions run outside a transaction")
    head = head_version(location)
    engine = _sqlite_engine(con)
    with engine.connect() as c:
        with c.begin():
            v, rev = _check_known(c, head)
            if rev is None:
                if v != schema.SCHEMA_BASELINE:
                    raise db.SchemaError(f"schema version {v} has no revision recorded")
                MigrationContext.configure(c).stamp(script(location), BASELINE)  # one row, no revision run
        if v == head:
            return v
        tables = db.tables_of(v)
        counts = db.row_counts(con, tables)
        if not backed_up:
            if backup_to is None:
                raise db.SchemaError(
                    f"schema version {v} needs the revisions to {head}, and they need a backup path"
                )
            dest, counts = db.backup_verified(con, backup_to, tables=tables)
            db.log.warning("schema revisions %d -> %d: backup written to %s", v, head, dest.name)
        try:
            with c.begin():
                if _check_known(c, head)[0] != v or db.row_counts(con, tables) != counts:
                    raise db.SchemaError("the database changed while its backup was made; start again")
                command.upgrade(config(c, location), "head")
                if _meta_version(c) != head or _recorded(c) != f"schema_{head}":
                    raise db.SchemaError(f"the revisions did not set schema version {head}")
                bad = db.integrity_ok(con)
                if bad is not None:
                    raise db.SchemaError(f"integrity check failed after the revisions: {bad}")
        except db.SchemaError as e:
            raise db.SchemaError(f"{e} (the database is unchanged, still schema version {v})") from None
        except Exception as e:  # a revision's own bug, or the database's: rolled back all the same
            raise db.SchemaError(
                f"the revisions to schema version {head} failed: {e} (the database is unchanged,"
                f" still schema version {v})"
            ) from e
    db.log.warning("schema revisions %d -> %d done", v, head)
    return head


def upgrade_postgres(engine: sa.Engine, location: str | os.PathLike | None = None) -> int:
    """Every revision a Postgres database lacks, from the baseline (which creates the tables) on, in one
    transaction under an advisory lock. Returns the schema version it is at."""
    head = head_version(location)
    with engine.connect() as c, c.begin():
        c.execute(sa.text("SELECT pg_advisory_xact_lock(:k)"), {"k": PG_LOCK_KEY})
        rev = _recorded(c)
        if rev is not None:
            _check_known(c, head)
        command.upgrade(config(c, location), "head")
        if _meta_version(c) != head or _recorded(c) != f"schema_{head}":
            raise db.SchemaError(f"the revisions did not set schema version {head}")
    return head


def check_postgres(engine: sa.Engine, location: str | os.PathLike | None = None) -> int:
    """A Postgres database a reader opens (``switchboard report``, §4.4): at this release's head, and never
    changed. Refused when it has no schema yet, is older (the broker brings it up at start) or is newer."""
    head = head_version(location)
    with engine.connect() as c:
        if not sa.inspect(c).has_table(schema.META.name):
            raise db.SchemaError(
                "the Postgres store has no switchboard schema yet (has the broker run on it?)"
            )
        v, _ = _check_known(c, head)
    if v != head:
        raise db.SchemaError(
            f"the Postgres store is at schema version {v}; start the broker once to bring it to {head}"
        )
    return v
