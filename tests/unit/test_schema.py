"""The schema declared once as MetaData, and its Alembic baseline for both engines (DESIGN.md §4.2, #1025).

Each engine's database is reflected through SQLAlchemy's inspector and brought to one shape (``Shape``):
per table its columns (in order, with the type the engine names, NOT NULL, default and collation), primary
key, foreign keys (with ON DELETE), uniques, indexes (with a partial index's WHERE) and CHECKs; and on
SQLite what only SQLite has (AUTOINCREMENT, WITHOUT ROWID, the search index's objects). The MetaData is
brought to the same shape for that engine, so a column, an index or a CHECK on one side only fails.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from switchboard import db, schema, schema_revisions

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "db"
OLD_HOMES = sorted(FIXTURES.glob("v*.sql"))
# the newest revision, which a fresh or upgraded home records; and the schema a stand-in revision makes next
HEAD = f"schema_{db.SCHEMA_VERSION}"
NEXT_V = db.SCHEMA_VERSION + 1


# ----------------------------------------------------------------------------------- one shape


@dataclass(frozen=True)
class Table:
    columns: tuple[
        tuple[str, str, bool, str | None, str | None], ...
    ]  # name, type, not null, default, collation
    pk: tuple[str, ...]
    fks: frozenset[tuple[tuple[str, ...], str, tuple[str, ...], str]]
    uniques: frozenset[tuple[str, ...]]
    indexes: frozenset[tuple[str, tuple[str, ...], bool, str]]
    checks: Any  # SQLite: the texts (a Counter); Postgres: how many (it rewrites a CHECK's text)
    sqlite_flags: tuple[bool, bool] | None = None  # (AUTOINCREMENT, WITHOUT ROWID)


Shape = dict[str, Table]


def _ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _where(text: str | None) -> str:
    """A partial index's WHERE as both engines report it: Postgres adds casts and parentheses."""
    if text is None:
        return ""
    t = re.sub(r"::[a-z ]+", "", str(getattr(text, "text", text)).lower()).replace("<>", "!=")
    return re.sub(r"[\s()]", "", t)


def _default(raw: Any, pk: bool) -> str | None:
    if raw is None:
        return None
    t = str(getattr(raw, "text", raw)).strip()
    if pk and t.startswith("nextval("):
        return None  # Postgres's sequence behind an integer key: SQLite's rowid
    t = re.sub(r"::[a-z ]+$", "", t)
    m = re.fullmatch(r"'(-?[0-9.]+)'", t)
    return m.group(1) if m else t


def _type(t: sa.types.TypeEngine, dialect: sa.Dialect) -> str:
    plain = t._variant_mapping.get(dialect.name, t)  # with_variant's type for this engine, as created
    if getattr(plain, "collation", None):
        plain = plain.copy()
        plain.collation = None
    return plain.compile(dialect=dialect)


def _collation(t: sa.types.TypeEngine) -> str | None:
    c = getattr(t, "collation", None)
    return c.lower() if c else None


def metadata_shape(dialect: sa.Dialect) -> Shape:
    """``schema.METADATA`` for one engine: what it creates there."""
    out: Shape = {}
    name = dialect.name
    for t in schema.METADATA.sorted_tables:
        pk = tuple(c.name for c in t.primary_key.columns)
        uniques = {
            tuple(c.name for c in u.columns) for u in t.constraints if isinstance(u, sa.UniqueConstraint)
        }
        uniques |= {(c.name,) for c in t.columns if c.unique}
        indexes = set()
        for ix in t.indexes:
            w = ix.dialect_options[name]._non_defaults.get("where")
            indexes.add((ix.name, tuple(c.name for c in ix.columns), bool(ix.unique), _where(w)))
        checks = [_ws(str(c.sqltext)) for c in schema.checks_for(t, name)]
        flags = None
        if name == "sqlite":
            opts = t.dialect_options["sqlite"]
            flags = (bool(opts["autoincrement"]), opts["with_rowid"] is False)
        out[t.name] = Table(
            columns=tuple(
                (
                    c.name,
                    _type(c.type, dialect),
                    not c.nullable or c.primary_key,
                    _default(c.server_default.arg if c.server_default is not None else None, c.primary_key),
                    _collation(c.type),
                )
                for c in t.columns
            ),
            pk=pk,
            fks=frozenset(
                (
                    tuple(e.parent.name for e in fk.elements),
                    fk.referred_table.name,
                    tuple(e.column.name for e in fk.elements),
                    (fk.ondelete or "NO ACTION").upper(),
                )
                for fk in t.foreign_key_constraints
            ),
            uniques=frozenset(uniques),
            indexes=frozenset(indexes),
            checks=Counter(checks) if name == "sqlite" else len(checks),
            sqlite_flags=flags,
        )
    return out


def _sqlite_extras(con: sqlite3.Connection, table: str) -> tuple[dict[str, str], Any, Any, tuple[bool, bool]]:
    """What the inspector leaves out on SQLite: a column's collation, ON DELETE, the uniques a column
    declares, and the table's AUTOINCREMENT and WITHOUT ROWID."""
    sql = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]
    collations = {m[0]: m[1].lower() for m in re.findall(r"\b(\w+) TEXT NOT NULL COLLATE (\w+)", sql)}
    fks = frozenset(
        ((r[3],), r[2], (r[4],), r[6].upper()) for r in con.execute(f"PRAGMA foreign_key_list({table})")
    )
    uniques = frozenset(
        tuple(r[2] for r in con.execute(f"PRAGMA index_info({il[1]})"))
        for il in con.execute(f"PRAGMA index_list({table})").fetchall()
        if il[3] == "u"
    )
    return collations, fks, uniques, ("AUTOINCREMENT" in sql, "WITHOUT ROWID" in sql)


def reflected_shape(engine: sa.Engine, con: sqlite3.Connection | None = None) -> Shape:
    """A database as the inspector (and, on SQLite, ``con``'s pragmas) report it. Alembic's table and
    each engine's own search index are left out: neither is in the MetaData."""
    insp = sa.inspect(engine)
    dialect = engine.dialect
    sqlite = dialect.name == "sqlite"
    out: Shape = {}
    for name in insp.get_table_names():
        if name == schema.ALEMBIC_TABLE or name in (
            schema.SQLITE_ONLY_TABLES if sqlite else schema.POSTGRES_ONLY_TABLES
        ):
            continue
        pk = tuple(insp.get_pk_constraint(name)["constrained_columns"])
        collations: dict[str, str] = {}
        flags = None
        if sqlite:
            assert con is not None
            collations, fks, uniques, flags = _sqlite_extras(con, name)
        else:
            fks = frozenset(
                (
                    tuple(f["constrained_columns"]),
                    f["referred_table"],
                    tuple(f["referred_columns"]),
                    f["options"].get("ondelete", "NO ACTION").upper(),
                )
                for f in insp.get_foreign_keys(name)
            )
            uniques = frozenset(tuple(u["column_names"]) for u in insp.get_unique_constraints(name))
        indexes = frozenset(
            (
                ix["name"],
                tuple(ix["column_names"]),
                bool(ix["unique"]),
                _where(ix.get("dialect_options", {}).get(f"{dialect.name}_where")),
            )
            for ix in insp.get_indexes(name)
            if "duplicates_constraint" not in ix
        )
        checks = [_ws(c["sqltext"]) for c in insp.get_check_constraints(name)]
        out[name] = Table(
            columns=tuple(
                (
                    c["name"],
                    _type(c["type"], dialect),
                    not c["nullable"] or c["name"] in pk,
                    _default(c["default"], c["name"] in pk),
                    collations.get(c["name"]) or _collation(c["type"]),
                )
                for c in insp.get_columns(name)
            ),
            pk=pk,
            fks=fks,
            uniques=uniques,
            indexes=indexes,
            checks=Counter(checks) if sqlite else len(checks),
            sqlite_flags=flags,
        )
    return out


def assert_same(got: Shape, want: Shape) -> None:
    assert sorted(got) == sorted(want), "the tables differ"
    for name in want:
        assert got[name] == want[name], name


def _between(text: str) -> str:
    """``x BETWEEN a AND b`` as ``x >= a AND x <= b``. An old step wrote ``preferences``' two CHECKs the
    second way and a fresh home has the first: the same CHECK, so an upgraded home is compared with it."""
    return re.sub(r"(\w+(?:\(\w+\))?) BETWEEN (-?\w+) AND (-?\w+)", r"\1 >= \2 AND \1 <= \3", text)


def sqlite_objects(con: sqlite3.Connection) -> dict[str, str]:
    """Every object SQLite has, by name, with its text: the search index's view and triggers included."""
    return {
        f"{r[0]} {r[1]}": _ws(r[2] or "")
        for r in con.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name != ?", (schema.ALEMBIC_TABLE,)
        )
    }


def sqlite_engine(path: Path) -> sa.Engine:
    return sa.create_engine(f"sqlite:///{path}")


def recorded(con: sqlite3.Connection) -> list[str]:
    return [r[0] for r in con.execute(f"SELECT version_num FROM {schema.ALEMBIC_TABLE}")]


def home_at_65(path: Path) -> None:
    """A home as release 1.21.0 left it: schema 65 from db.py's statements, and no Alembic table."""
    con = sqlite3.connect(path, isolation_level=None)
    try:
        con.execute("BEGIN")
        for stmt in db.SCHEMA_STATEMENTS:
            con.execute(stmt)
        con.execute("INSERT INTO meta(key, value) VALUES('schema_version', '65')")
        con.execute(
            "INSERT INTO rooms(name, created_at, created_by, budget_per_hour, budget_remaining,"
            " budget_window_start, hop_limit) VALUES('#build', 1, 'alice', 0, 0, 0, 20)"
        )
        con.execute("COMMIT")
    finally:
        con.close()


def dump(path: Path) -> list[str]:
    con = sqlite3.connect(path)
    try:
        return [line for line in con.iterdump() if schema.ALEMBIC_TABLE not in line]
    finally:
        con.close()


# ------------------------------------------------------------------------------------- SQLite


def test_a_fresh_sqlite_home_matches_the_metadata(tmp_path: Path) -> None:
    """db.py's schema 65 and ``schema.METADATA`` are one schema: every table, column (in order, type,
    NOT NULL, default, NOCASE), key, foreign key, unique, index and CHECK. Fails when a column, an
    index or a CHECK is dropped from (or added to) either side alone."""
    path = tmp_path / "switchboard.db"
    con = db.open_db(path)
    engine = sqlite_engine(path)
    try:
        assert_same(reflected_shape(engine, con), metadata_shape(engine.dialect))
        # what is SQLite's alone is there, by name, and it is all the MetaData leaves out
        objects = sqlite_objects(con)
        for kind, names in schema.SQLITE_ONLY.items():
            for n in names:
                assert f"{kind} {n}" in objects, n
        tables = {k.split(" ", 1)[1] for k in objects if k.startswith("table ")}
        assert tables - set(schema.METADATA.tables) == {*schema.SQLITE_ONLY_TABLES, "sqlite_sequence"}
        assert recorded(con) == [HEAD]
    finally:
        engine.dispose()
        con.close()


def test_the_shape_sees_a_dropped_column_index_and_check(tmp_path: Path) -> None:
    """The comparison above is not blind: the same home differs from a copy of the MetaData that lacks
    a column, an index or a CHECK, and from one whose name loses NOCASE."""
    path = tmp_path / "switchboard.db"
    con = db.open_db(path)
    engine = sqlite_engine(path)
    try:
        got = reflected_shape(engine, con)
        want = metadata_shape(engine.dialect)
        t = want["memberships"]
        for broken in (
            Table(t.columns[:-1], t.pk, t.fks, t.uniques, t.indexes, t.checks, t.sqlite_flags),
            Table(
                t.columns, t.pk, t.fks, t.uniques, frozenset(list(t.indexes)[1:]), t.checks, t.sqlite_flags
            ),
            Table(
                t.columns,
                t.pk,
                t.fks,
                t.uniques,
                t.indexes,
                t.checks - Counter(["quiet IN (0, 1)"]),
                t.sqlite_flags,
            ),
            Table(
                tuple(c[:4] + (None,) for c in t.columns),
                t.pk,
                t.fks,
                t.uniques,
                t.indexes,
                t.checks,
                t.sqlite_flags,
            ),
        ):
            assert got["memberships"] != broken
    finally:
        engine.dispose()
        con.close()


@pytest.mark.parametrize("fixture", OLD_HOMES, ids=lambda p: p.stem)
def test_every_old_home_upgrades_to_a_fresh_homes_schema(tmp_path: Path, fixture: Path) -> None:
    """An old release's home (``tests/fixtures/db``) runs db.py's steps to 65 after its verified
    backup, is stamped at the baseline, and ends with exactly a fresh home's schema: the same shape and
    every SQLite object's text, the search index included."""
    fresh = tmp_path / "fresh.db"
    db.open_db(fresh).close()
    old = tmp_path / "switchboard.db"
    con = sqlite3.connect(old)
    con.executescript(fixture.read_text(encoding="utf-8"))
    v = db.schema_version(con)
    con.close()
    assert v is not None and v < schema.SCHEMA_BASELINE
    con = db.open_db(old)
    fcon = db.connect(fresh)
    e_old, e_fresh = sqlite_engine(old), sqlite_engine(fresh)
    try:
        assert (tmp_path / f"switchboard.db.v{v}.bak").is_file()
        assert db.schema_version(con) == db.SCHEMA_VERSION
        assert recorded(con) == [HEAD]
        got, want = reflected_shape(e_old, con), reflected_shape(e_fresh, fcon)
        for shape in (got, want):
            for name, t in shape.items():
                checks = Counter({_between(k): n for k, n in t.checks.items()})
                shape[name] = Table(t.columns, t.pk, t.fks, t.uniques, t.indexes, checks, t.sqlite_flags)
        assert_same(got, want)
        assert {k: _between(v) for k, v in sqlite_objects(con).items()} == {
            k: _between(v) for k, v in sqlite_objects(fcon).items()
        }
    finally:
        e_old.dispose()
        e_fresh.dispose()
        fcon.close()
        con.close()


def test_a_home_at_65_is_stamped_and_schemas_66_to_75_change_only_what_they_add(tmp_path: Path) -> None:
    """A home a release before the baseline left at 65 is stamped, not rebuilt. Schema 66 (Postgres's search
    index, #1028) changes nothing on SQLite but the version, schema 67 (cloud agents, §49.16, #1054) only
    adds ``rooms.cloud_agents`` and ``agent_tokens.cloud``, each off for every row there (schema 71, #1077,
    then opens every room), and ``cloud`` to ``participants.harness``'s CHECK, and schema 68 (connector
    sign-in, #1055) only adds ``agent_tokens.signed_in_from``, NULL for every token, and schema 69 (a routine
    wake, #1060) only adds the empty table ``routine_wakes`` (keyed by a token's named agent, schema 70,
    #1064, which renames no session here, since the home has no cloud agent), and schema 73 (#1259) only adds
    ``preferences.read_aloud``, on for every person, and schema 74 (#1281) only adds ``memberships.look``, and
    schema 75 (#1281) ``memberships.picture``, each NULL for every membership, and the empty table
    ``agent_pictures``: every other table and row is byte for byte what it was, after a verified ``.v65.bak``
    of the home as it was, and a second start does nothing. Fails if a revision touched anything else of
    SQLite's schema or its FTS5 index, turned a room or a token on, or ran without its backup."""
    path = tmp_path / "switchboard.db"
    home_at_65(path)
    before = dump(path)
    con = db.open_db(path)
    try:
        assert recorded(con) == [HEAD]
        assert db.schema_version(con) == 75
        assert [tuple(r) for r in con.execute("SELECT cloud_agents FROM rooms")] == [(1,)]
        assert con.execute("SELECT count(*) FROM routine_wakes").fetchone()[0] == 0
    finally:
        con.close()
    after = dump(path)
    new_tables = [
        line
        for line in after
        if line.startswith("CREATE TABLE routine_wakes ") or line.startswith("CREATE TABLE agent_pictures ")
    ]
    assert len(new_tables) == 2
    after = [line for line in after if line not in new_tables]
    version = [line for line in before if "schema_version" in line]
    added = {
        "rooms": " cloud_agents INTEGER NOT NULL DEFAULT 0 CHECK(cloud_agents IN (0, 1))",
        "agent_tokens": " cloud INTEGER NOT NULL DEFAULT 0 CHECK(cloud IN (0, 1)),"
        " signed_in_from TEXT CHECK(signed_in_from IS NULL OR length(signed_in_from) BETWEEN 1 AND 200)",
        "preferences": " read_aloud INTEGER NOT NULL DEFAULT 1 CHECK(read_aloud IN (0, 1))",
        "memberships": " look TEXT CHECK(look IS NULL OR (instr(look, ':') BETWEEN 2 AND 17"
        " AND substr(look, 1, instr(look, ':') - 1) NOT GLOB '*[^a-z]*'"
        " AND length(substr(look, instr(look, ':') + 1)) BETWEEN 1 AND 2"
        " AND substr(look, instr(look, ':') + 1) NOT GLOB '*[^A-Z0-9]*')),"
        " picture TEXT CHECK(picture IS NULL OR (length(picture) = 32 AND picture NOT GLOB '*[^0-9a-f]*'))",
    }
    want = []
    for line in before:
        if line in version:
            want.append(line.replace("'65'", "'75'"))
        elif any(line.startswith(f"CREATE TABLE {t}(") for t in added):
            table = line.split("(", 1)[0].removeprefix("CREATE TABLE ")
            want.append(line.removesuffix(");") + "," + added[table] + ");")
        elif line.startswith('INSERT INTO "memberships" VALUES('):
            want.append(line.removesuffix(");") + ",NULL,NULL);")  # 74: no look; 75: no picture
        elif line.startswith('INSERT INTO "rooms" VALUES('):
            want.append(line.removesuffix(");") + ",1);")  # 71 opens it
        elif line.startswith("CREATE TABLE participants("):
            want.append(line.replace("'grok','test'", "'grok','antigravity','cloud','test'", 1))
        else:
            want.append(line)
    assert [_ws(x) for x in after] == [_ws(x) for x in want]
    assert [p.name for p in tmp_path.glob("*.bak*")] == ["switchboard.db.v65.bak"]
    assert dump(tmp_path / "switchboard.db.v65.bak") == before
    db.open_db(path).close()
    assert [line for line in dump(path) if line not in new_tables] == after


# ---------------------------------------------------------------- revisions after the baseline


def test_this_release_is_its_newest_revision() -> None:
    """``db.SCHEMA_VERSION`` is the newest revision's, every revision is ``schema_<N>`` one after the one
    before it from the baseline, and the chain has one head: what makes an old binary's check right."""
    script = schema_revisions.script()
    revs = list(reversed(list(script.walk_revisions())))
    assert revs[0].revision == schema_revisions.BASELINE and revs[0].down_revision is None
    for prev, rev in zip(revs, revs[1:], strict=False):
        assert schema_revisions.version_of(rev.revision) == schema_revisions.version_of(prev.revision) + 1
        assert rev.down_revision == prev.revision
    assert schema_revisions.head_version() == db.SCHEMA_VERSION
    with pytest.raises(db.SchemaError):
        schema_revisions.version_of("ae1027a6acf")


NEXT = '''"""A stand-in for the next revision, in a copy of the revisions (tests/unit/test_schema.py)."""

from alembic import op
import sqlalchemy as sa

from switchboard.schema_revisions import set_version

revision = "schema_{next}"
down_revision = "schema_{head}"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("rooms", sa.Column("topic", sa.Text(), nullable=False, server_default=""))
    {fail}
    set_version({version})


def downgrade() -> None:
    raise NotImplementedError
'''


def revisions_with_next(tmp_path: Path, *, fail: bool = False, version: int = NEXT_V) -> Path:
    """The package's revisions copied, plus the next schema's, which adds ``rooms.topic``."""
    loc = tmp_path / "revisions"
    shutil.copytree(schema_revisions.SCRIPT_LOCATION, loc, ignore=shutil.ignore_patterns("__pycache__"))
    body = (
        NEXT.replace("{fail}", "raise RuntimeError('boom')" if fail else "")
        .replace("{version}", str(version))
        .replace("{next}", str(NEXT_V))
        .replace("{head}", str(db.SCHEMA_VERSION))
    )
    (loc / "versions" / f"schema_{NEXT_V}_topic.py").write_text(body, encoding="utf-8")
    return loc


def test_a_revision_runs_after_a_verified_backup_and_an_old_release_refuses_it(tmp_path: Path) -> None:
    """A home at this release's schema meets the next revision: a verified 0600 ``.v<N>.bak`` first,
    then the revision and its ``set_version`` in one transaction, so ``meta.schema_version`` is the next
    one and an older switchboard (this one) refuses the database. Fails if a revision skipped the backup
    or left the version an old binary checks behind."""
    path = tmp_path / "switchboard.db"
    db.open_db(path).close()
    before = dump(path)
    loc = revisions_with_next(tmp_path)
    con = db.connect(path)
    try:
        bak = tmp_path / f"switchboard.db.v{db.SCHEMA_VERSION}.bak"
        assert schema_revisions.upgrade_sqlite(con, backup_to=bak, location=loc) == NEXT_V
        assert (bak.stat().st_mode & 0o777) == 0o600 and dump(bak) == before
        assert db.schema_version(con) == NEXT_V and recorded(con) == [f"schema_{NEXT_V}"]
        assert "topic" in {r[1] for r in con.execute("PRAGMA table_info(rooms)")}
        # nothing is owed: a second run at the next schema neither backs up nor changes anything
        assert schema_revisions.upgrade_sqlite(con, backup_to=None, location=loc) == NEXT_V
    finally:
        con.close()
    with pytest.raises(db.SchemaError, match=f"schema version {NEXT_V} is not supported"):
        db.open_db(path)


def test_a_revision_needs_a_backup_path(tmp_path: Path) -> None:
    path = tmp_path / "switchboard.db"
    db.open_db(path).close()
    con = db.connect(path)
    try:
        with pytest.raises(db.SchemaError, match="need a backup path"):
            schema_revisions.upgrade_sqlite(con, backup_to=None, location=revisions_with_next(tmp_path))
        assert db.schema_version(con) == db.SCHEMA_VERSION
    finally:
        con.close()


@pytest.mark.parametrize("fail", [True, False], ids=["raises", "forgets set_version"])
def test_a_failed_revision_leaves_the_home_as_it_was(tmp_path: Path, fail: bool) -> None:
    """A revision that raises, or one that forgets ``set_version``, rolls back whole: the home is still
    at this release's schema and revision, with its tables as they were; the backup it took stays."""
    path = tmp_path / "switchboard.db"
    db.open_db(path).close()
    before = dump(path)
    loc = revisions_with_next(tmp_path, fail=fail, version=db.SCHEMA_VERSION)
    bak = tmp_path / f"switchboard.db.v{db.SCHEMA_VERSION}.bak"
    con = db.connect(path)
    try:
        with pytest.raises(db.SchemaError, match=f"still schema version {db.SCHEMA_VERSION}"):
            schema_revisions.upgrade_sqlite(con, backup_to=bak, location=loc)
        assert not con.in_transaction
        assert db.schema_version(con) == db.SCHEMA_VERSION and recorded(con) == [HEAD]
    finally:
        con.close()
    assert dump(path) == before and dump(bak) == before


def test_a_recorded_revision_that_disagrees_with_the_version_is_refused(tmp_path: Path) -> None:
    """``alembic_version`` and ``meta.schema_version`` must name the same schema; when they don't (a
    hand edit, a half-restored file), the home is refused rather than guessed at."""
    path = tmp_path / "switchboard.db"
    db.open_db(path).close()
    con = sqlite3.connect(path, isolation_level=None)
    con.execute(f"UPDATE alembic_version SET version_num='schema_{NEXT_V}'")
    con.close()
    with pytest.raises(db.SchemaError, match=f"recorded revision is schema_{NEXT_V}"):
        db.open_db(path)


# ------------------------------------------------------------------------------------ Postgres


@pytest.mark.postgres
def test_the_baseline_creates_the_metadatas_schema_on_postgres(postgres_engine: sa.Engine) -> None:
    """On an empty Postgres database the revisions create every table of the MetaData, as declared (the
    types Postgres names: BIGINT, DOUBLE PRECISION, TEXT, BYTEA; the nocase collation; every key, index
    and CHECK) and, from schema 66, Postgres's own search index, by name (``POSTGRES_ONLY``), which is all
    the MetaData leaves out; they record the newest revision and write its version; a second upgrade does
    nothing."""
    assert schema_revisions.upgrade_postgres(postgres_engine) == db.SCHEMA_VERSION
    assert_same(reflected_shape(postgres_engine), metadata_shape(postgres_engine.dialect))
    insp = sa.inspect(postgres_engine)
    tables = set(insp.get_table_names())
    assert tables - set(schema.METADATA.tables) == {*schema.POSTGRES_ONLY_TABLES, schema.ALEMBIC_TABLE}
    with postgres_engine.connect() as c:
        assert c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == HEAD
        assert c.execute(sa.text("SELECT value FROM meta WHERE key='schema_version'")).scalar() == str(
            db.SCHEMA_VERSION
        )
        found = {
            "function": {r[0] for r in c.execute(sa.text("SELECT proname FROM pg_proc"))},
            "trigger": {r[0] for r in c.execute(sa.text("SELECT tgname FROM pg_trigger"))},
            "table": tables,
        }
    for kind, names in schema.POSTGRES_ONLY.items():
        assert set(names) <= found[kind], kind
    assert {ix["name"] for ix in insp.get_indexes("messages_search")} == {
        "messages_search_words",
        "messages_search_pending",
    }
    assert schema_revisions.upgrade_postgres(postgres_engine) == db.SCHEMA_VERSION


def _insert(engine: sa.Engine, table: sa.Table, **values: Any) -> bool:
    try:
        with engine.begin() as c:
            c.execute(table.insert().values(**values))
    except sa.exc.IntegrityError:
        return False
    return True


@pytest.mark.postgres
def test_postgres_checks_what_sqlite_checks(postgres_engine: sa.Engine) -> None:
    """The CHECKs written for each engine (SQLite's GLOB, Postgres's regular expression) accept and
    refuse the same values, and NOCASE names collide as on SQLite."""
    schema_revisions.upgrade_postgres(postgres_engine)
    room = dict(
        created_at=1,
        created_by="alice",
        budget_per_hour=0,
        budget_remaining=0,
        budget_window_start=0,
        hop_limit=20,
    )
    assert _insert(postgres_engine, schema.ROOMS, id=1, name="#build", **room)
    file = dict(
        room_id=1, name="a.txt", uploader_name="alice", uploader_kind="human", state="pending", created_at=1
    )
    assert _insert(postgres_engine, schema.FILES, id="0123456789abcdef" * 2, **file)
    assert not _insert(postgres_engine, schema.FILES, id="0123456789ABCDEF" * 2, **file)
    assert not _insert(postgres_engine, schema.FILES, id="g" * 32, **file)
    hook = dict(url="https://example.com/h", quiet_tz="UTC", quiet_always="")
    assert _insert(postgres_engine, schema.WEBHOOKS, person=0, quiet_from="23:59", quiet_to="00:00", **hook)
    for bad in ("24:00", "9:00", "23:60", "23:59\n"):
        assert not _insert(
            postgres_engine, schema.WEBHOOKS, person=1, quiet_from=bad, quiet_to="00:00", **hook
        )
    people = dict(handle=b"h1", created_at=1)
    assert _insert(postgres_engine, schema.PEOPLE, name="Bob", **people)
    assert not _insert(postgres_engine, schema.PEOPLE, name="bob", handle=b"h2", created_at=1)
    with postgres_engine.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM people WHERE name = 'BOB'")).scalar() == 1


# ---------------------------------------------------------------- schema 70: a cloud token's named agents
# schema 69's routine_wakes, as #1060 made it: one row a token
V69_ROUTINE_WAKES = (
    "CREATE TABLE routine_wakes (token_id INTEGER NOT NULL, routine_id TEXT NOT NULL, secret TEXT NOT NULL,"
    " saved_at REAL NOT NULL, fired_through INTEGER DEFAULT 0 NOT NULL, fired_at REAL, last_at REAL,"
    " last_result TEXT, broken TEXT, PRIMARY KEY (token_id),"
    " FOREIGN KEY(token_id) REFERENCES agent_tokens (id) ON DELETE CASCADE)"
)
V69_ROUTINE_WAKES_PG = V69_ROUTINE_WAKES.replace("INTEGER", "BIGINT").replace("REAL", "DOUBLE PRECISION")
WAKE_ROW = (
    "INSERT INTO routine_wakes(token_id, routine_id, secret, saved_at, fired_through)"
    " VALUES(:token, :routine, 'sk-ant-oat01-example', 5, 7)"
)
KEYS = "SELECT id, session_key FROM participants WHERE harness='cloud'"
NAMES = "SELECT screen_name FROM memberships WHERE participant_id=:p"
WAKES = "SELECT token_id, name, routine_id, secret, saved_at, fired_through FROM routine_wakes"


def plant_cloud_agents(store: Any) -> dict[str, int]:
    """What #1060's schema 69 had for cloud agents: a cloud token ``phone`` that is one agent, its session key
    the token's alone, in #build as ``helper`` (and earlier in #ops as ``old``, since left); a cloud token
    ``tablet`` with no agent ever in a room; and a cloud session that never joined. The wakes are the
    caller's, in schema 69's table."""
    phone = store.agent_token_add(None, "phone", "a" * 64, cloud=True)
    tablet = store.agent_token_add(None, "tablet", "b" * 64, cloud=True)
    idle = store.agent_token_add(None, "idle", "c" * 64, cloud=True)
    assert phone is not None and tablet is not None and idle is not None
    build, ops = (store.create_room(n, "alice", 0, 20) for n in ("#build", "#ops"))
    p = store.upsert_participant("cloud", f"cloud@phone:token-{phone.id}", host="phone", status="idle")
    left = store.create_membership(ops.id, p.id, "old")
    store.end_membership(left.id, "left")
    store.create_membership(build.id, p.id, "helper")
    store.upsert_participant("cloud", f"cloud@idle:token-{idle.id}", host="idle", status="idle")
    return {"phone": phone.id, "tablet": tablet.id, "idle": idle.id, "p": p.id}


def back_to_69(run: Any, ids: dict[str, int], table: str) -> None:
    """Schema 69's ``routine_wakes`` again, a wake on each of ``phone`` and ``tablet``, and the version 69."""
    run("DROP TABLE routine_wakes", {})
    run(table, {})
    for tid, routine in ((ids["phone"], "trig_01Phone"), (ids["tablet"], "trig_01Tablet")):
        run(WAKE_ROW, {"token": tid, "routine": routine})
    run("ALTER TABLE preferences DROP COLUMN read_aloud", {})  # schema 73's
    run("ALTER TABLE memberships DROP COLUMN look", {})  # schema 74's
    run("ALTER TABLE memberships DROP COLUMN picture", {})  # schema 75's
    run("DROP TABLE agent_pictures", {})
    run("UPDATE meta SET value='69' WHERE key='schema_version'", {})
    run("UPDATE alembic_version SET version_num='schema_69'", {})


def assert_named(keys: dict[int, str], names: set[str], wakes: list[tuple], ids: dict[str, int]) -> None:
    """After schema 70: phone's agent is ``helper``, with both its memberships; the idle session's key is as
    it was; phone's wake is helper's, with everything it had, and tablet's is gone."""
    assert keys[ids["p"]] == f"cloud@phone:token-{ids['phone']}:helper"
    assert f"cloud@idle:token-{ids['idle']}" in keys.values()
    assert names == {"helper", "old"}
    assert wakes == [(ids["phone"], "helper", "trig_01Phone", "sk-ant-oat01-example", 5, 7)]


def test_schema_70_names_a_cloud_tokens_one_agent_and_moves_its_wake_to_it(tmp_path: Path) -> None:
    """A home at 69 meets schema 70 (#1064): the cloud session keyed by its token alone gets the name it is in
    a room as (its membership in a room now, not an older one it left), with its memberships still its own;
    its token's wake moves to that agent with everything it had; a wake whose token never had an agent in a
    room goes; a session that never joined keeps its key. Afterwards the table is the fresh home's, after a
    backup. Fails if an existing cloud agent loses its identity or its wake, or the table keeps one row a
    token."""
    from conftest import FakeClock

    from switchboard.store import Store

    path = tmp_path / "switchboard.db"
    con = db.open_db(path)
    ids = plant_cloud_agents(Store(con, FakeClock()))
    back_to_69(con.execute, ids, V69_ROUTINE_WAKES)
    con.commit()
    con.close()
    con = db.open_db(path)
    try:
        assert db.schema_version(con) == 75 and recorded(con) == [HEAD]
        keys = dict(con.execute(KEYS).fetchall())
        names = {r[0] for r in con.execute(NAMES, {"p": ids["p"]})}
        assert_named(keys, names, [tuple(r) for r in con.execute(WAKES)], ids)
    finally:
        con.close()
    fresh = tmp_path / "fresh.db"
    db.open_db(fresh).close()
    assert [x for x in dump(path) if x.startswith("CREATE TABLE routine_wakes")] == [
        x for x in dump(fresh) if x.startswith("CREATE TABLE routine_wakes")
    ]
    assert (tmp_path / "switchboard.db.v69.bak").exists()


@pytest.mark.postgres
def test_schema_70_names_a_cloud_tokens_one_agent_on_postgres(postgres_engine: sa.Engine) -> None:
    """The same upgrade from 69 on Postgres: the one agent named, its wake moved, the other gone, and the
    database at 70 the MetaData's shape. Fails if the revision runs only on SQLite."""
    from conftest import FakeClock

    from switchboard import store_engine
    from switchboard.store import Store

    schema_revisions.upgrade_postgres(postgres_engine)
    sql = store_engine.PostgresStatements(postgres_engine)
    try:
        ids = plant_cloud_agents(Store.on_postgres(sql, FakeClock()))
    finally:
        sql.close()
    with postgres_engine.begin() as c:
        back_to_69(lambda q, p: c.execute(sa.text(q), p), ids, V69_ROUTINE_WAKES_PG)
    assert schema_revisions.upgrade_postgres(postgres_engine) == 75
    with postgres_engine.connect() as c:
        keys = {r[0]: r[1] for r in c.execute(sa.text(KEYS))}
        names = {r[0] for r in c.execute(sa.text(NAMES), {"p": ids["p"]})}
        assert_named(keys, names, [tuple(r) for r in c.execute(sa.text(WAKES))], ids)
    assert_same(reflected_shape(postgres_engine), metadata_shape(postgres_engine.dialect))


# ---------------------------------------------------------------- schema 71: every room admits cloud agents
def plant_closed_rooms(store: Any) -> None:
    """Rooms as schema 70 had them: each made off by the old default, one of them private."""
    for name in ("#build", "#ops"):
        store.create_room(name, "alice", 0, 20)
    store.create_room("#quiet", "alice", 0, 20, private_for=0)


def back_to_70(run: Any) -> None:
    """Every room off again, and the version 70."""
    run("UPDATE rooms SET cloud_agents=0", {})
    run("ALTER TABLE preferences DROP COLUMN read_aloud", {})  # schema 73's
    run("ALTER TABLE memberships DROP COLUMN look", {})  # schema 74's
    run("ALTER TABLE memberships DROP COLUMN picture", {})  # schema 75's
    run("DROP TABLE agent_pictures", {})
    run("UPDATE meta SET value='70' WHERE key='schema_version'", {})
    run("UPDATE alembic_version SET version_num='schema_70'", {})


def test_schema_71_opens_every_existing_room_to_cloud_agents(tmp_path: Path) -> None:
    """A home at 70 has every room off, by the default of the two days the flag existed (#1077): schema 71
    opens them all, a private one too (the admin's switch and a private room's own rule still gate who joins),
    after a backup, and a second start changes nothing. A room made afterwards is open, as a store creates
    it. Fails if an existing room stays closed, or the revision touches anything but the flag."""
    from conftest import FakeClock

    from switchboard.store import Store

    path = tmp_path / "switchboard.db"
    con = db.open_db(path)
    store = Store(con, FakeClock())
    plant_closed_rooms(store)
    back_to_70(con.execute)
    con.commit()
    con.close()
    con = db.open_db(path)
    try:
        assert db.schema_version(con) == 75 and recorded(con) == [HEAD]
        assert [tuple(r) for r in con.execute("SELECT cloud_agents FROM rooms ORDER BY id")] == [(1,)] * 3
        made = Store(con, FakeClock()).create_room("#new", "alice", 0, 20)
        assert made.cloud_agents is True
    finally:
        con.close()
    assert (tmp_path / "switchboard.db.v70.bak").exists()


@pytest.mark.postgres
def test_schema_71_opens_every_existing_room_on_postgres(postgres_engine: sa.Engine) -> None:
    """The same upgrade from 70 on Postgres: every room off before is open after, and a new room is open.
    Fails if the revision runs only on SQLite or a Postgres room is created closed."""
    from conftest import FakeClock

    from switchboard import store_engine
    from switchboard.store import Store

    schema_revisions.upgrade_postgres(postgres_engine)
    sql = store_engine.PostgresStatements(postgres_engine)
    try:
        plant_closed_rooms(Store.on_postgres(sql, FakeClock()))
    finally:
        sql.close()
    with postgres_engine.begin() as c:
        back_to_70(lambda q, p: c.execute(sa.text(q), p))
        assert c.execute(sa.text("SELECT count(*) FROM rooms WHERE cloud_agents=0")).scalar() == 3
    assert schema_revisions.upgrade_postgres(postgres_engine) == 75
    with postgres_engine.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM rooms WHERE cloud_agents=1")).scalar() == 3
    sql = store_engine.PostgresStatements(postgres_engine)
    try:
        assert Store.on_postgres(sql, FakeClock()).create_room("#new", "alice", 0, 20).cloud_agents is True
    finally:
        sql.close()


# ---------------------------------------------------------------- schema 72: Antigravity CLI is a harness
OLD_HARNESSES = "'claude','codex','cursor','devin','opencode','grok','cloud','test','unknown'"
NEW_HARNESSES = "'claude','codex','cursor','devin','opencode','grok','antigravity','cloud','test','unknown'"


def back_to_71_sqlite(con: sqlite3.Connection) -> None:
    """A home at 71: ``participants``' CHECK without ``antigravity`` (the same schema-text edit the revision
    makes, the other way), and the version 71."""
    cookie = con.execute("PRAGMA schema_version").fetchone()[0]
    con.execute("PRAGMA writable_schema=ON")
    con.execute(
        "UPDATE sqlite_master SET sql=replace(sql, ?, ?) WHERE type='table' AND name='participants'",
        (NEW_HARNESSES, OLD_HARNESSES),
    )
    con.execute(f"PRAGMA schema_version={cookie + 1}")
    con.execute("PRAGMA writable_schema=RESET")
    con.execute("ALTER TABLE preferences DROP COLUMN read_aloud")  # schema 73's
    con.execute("ALTER TABLE memberships DROP COLUMN look")  # schema 74's
    con.execute("ALTER TABLE memberships DROP COLUMN picture")  # schema 75's
    con.execute("DROP TABLE agent_pictures")
    con.execute("UPDATE meta SET value='71' WHERE key='schema_version'")
    con.execute("UPDATE alembic_version SET version_num='schema_71'")
    con.commit()


def test_schema_72_lets_a_participant_be_an_antigravity_session(tmp_path: Path) -> None:
    """A home at 71 refuses a participant whose harness is ``antigravity`` (the CHECK lists the six harnesses
    and the cloud agent); schema 72 adds it to that CHECK alone, after a backup, keeps every row, and still
    refuses a harness it doesn't list. Fails if the revision doesn't add the word, or edits more than the
    one table's text (a fresh home and this one must have the same schema)."""
    from conftest import FakeClock

    from switchboard.store import Store

    path = tmp_path / "switchboard.db"
    con = db.open_db(path)
    store = Store(con, FakeClock())
    store.upsert_participant("grok", "grok@dev:s1", host="dev", status="idle")
    back_to_71_sqlite(con)
    with pytest.raises(sqlite3.IntegrityError):
        store.upsert_participant("antigravity", "antigravity@dev:c1", host="dev", status="idle")
    con.rollback()
    con.close()
    con = db.open_db(path)
    try:
        assert db.schema_version(con) == 75 and recorded(con) == [HEAD]
        store = Store(con, FakeClock())
        store.upsert_participant("antigravity", "antigravity@dev:c1", host="dev", status="idle")
        assert sorted(r[0] for r in con.execute("SELECT harness FROM participants")) == [
            "antigravity",
            "grok",
        ]
        with pytest.raises(sqlite3.IntegrityError):
            store.upsert_participant("gemini", "gemini@dev:c1", host="dev", status="idle")
    finally:
        con.close()
    assert (tmp_path / "switchboard.db.v71.bak").exists()
    fresh = tmp_path / "fresh.db"
    db.open_db(fresh).close()
    assert [x for x in dump(path) if x.startswith("CREATE TABLE participants")] == [
        x for x in dump(fresh) if x.startswith("CREATE TABLE participants")
    ]


@pytest.mark.postgres
def test_schema_72_lets_a_participant_be_an_antigravity_session_on_postgres(
    postgres_engine: sa.Engine,
) -> None:
    """The same upgrade from 71 on Postgres: the one CHECK on ``participants.harness`` is replaced with the
    list that has ``antigravity``, and the database is the MetaData's shape. Fails if the revision runs only
    on SQLite or leaves the old CHECK."""
    schema_revisions.upgrade_postgres(postgres_engine)
    with postgres_engine.begin() as c:
        rows = c.execute(
            sa.text(
                "SELECT conname FROM pg_constraint WHERE conrelid = 'participants'::regclass"
                " AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%harness%'"
            )
        ).all()
        assert len(rows) == 1
        name = rows[0][0]
        c.execute(sa.text(f'ALTER TABLE participants DROP CONSTRAINT "{name}"'))
        c.execute(
            sa.text(f'ALTER TABLE participants ADD CONSTRAINT "{name}" CHECK (harness IN ({OLD_HARNESSES}))')
        )
        c.execute(sa.text("UPDATE meta SET value='71' WHERE key='schema_version'"))
        c.execute(sa.text("UPDATE alembic_version SET version_num='schema_71'"))
    assert schema_revisions.upgrade_postgres(postgres_engine) == 75
    with postgres_engine.connect() as c:
        text = c.execute(
            sa.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE conrelid = 'participants'::regclass"
                " AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%harness%'"
            )
        ).scalar()
    assert "'antigravity'" in text
    assert_same(reflected_shape(postgres_engine), metadata_shape(postgres_engine.dialect))


# ---------------------------------------------------------------- schema 73: replies read aloud, or not
def test_schema_73_turns_reading_aloud_on_for_everyone_there(tmp_path: Path) -> None:
    """A home at 72 has preferences with no word on replies read aloud (§65, #1259): schema 73 adds the
    column, on, keeps what each person had chosen, after a backup, and refuses anything but 0 and 1. Fails if
    a row is lost, comes out off, or the upgraded table differs from a fresh one."""
    from conftest import FakeClock

    from switchboard.store import Store

    path = tmp_path / "switchboard.db"
    con = db.open_db(path)
    Store(con, FakeClock()).set_preferences(None, {"theme": "dark"})
    con.execute("ALTER TABLE preferences DROP COLUMN read_aloud")
    con.execute("ALTER TABLE memberships DROP COLUMN look")  # schema 74's
    con.execute("ALTER TABLE memberships DROP COLUMN picture")  # schema 75's
    con.execute("DROP TABLE agent_pictures")
    con.execute("UPDATE meta SET value='72' WHERE key='schema_version'")
    con.execute("UPDATE alembic_version SET version_num='schema_72'")
    con.commit()
    con.close()
    con = db.open_db(path)
    try:
        assert db.schema_version(con) == 75 and recorded(con) == [HEAD]
        prefs = Store(con, FakeClock()).preferences(None)
        assert prefs["theme"] == "dark" and prefs["read_aloud"] is True
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE preferences SET read_aloud=2")
    finally:
        con.close()
    assert (tmp_path / "switchboard.db.v72.bak").exists()
    fresh = tmp_path / "fresh.db"
    db.open_db(fresh).close()
    assert [_ws(x) for x in dump(path) if x.startswith("CREATE TABLE preferences")] == [
        _ws(x) for x in dump(fresh) if x.startswith("CREATE TABLE preferences")
    ]


@pytest.mark.postgres
def test_schema_73_turns_reading_aloud_on_for_everyone_on_postgres(postgres_engine: sa.Engine) -> None:
    """The same upgrade from 72 on Postgres, to the MetaData's shape. Fails if the revision runs only on
    SQLite."""
    schema_revisions.upgrade_postgres(postgres_engine)
    with postgres_engine.begin() as c:
        c.execute(sa.text("ALTER TABLE preferences DROP COLUMN read_aloud"))
        c.execute(sa.text("INSERT INTO preferences(person_id, theme) VALUES(3, 'dark')"))
        c.execute(sa.text("UPDATE meta SET value='72' WHERE key='schema_version'"))
        c.execute(sa.text("UPDATE alembic_version SET version_num='schema_72'"))
    assert schema_revisions.upgrade_postgres(postgres_engine) == 75
    with postgres_engine.connect() as c:
        assert [tuple(r) for r in c.execute(sa.text("SELECT theme, read_aloud FROM preferences"))] == [
            ("dark", 1)
        ]
    assert_same(reflected_shape(postgres_engine), metadata_shape(postgres_engine.dialect))
