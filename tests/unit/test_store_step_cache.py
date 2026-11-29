"""Fewer round trips on the store (#1029), on both engines: a lone Postgres statement in autocommit, and
the step's cache of the rows the hot paths read over and over (``Store._cached``), which must give the
same answers as reading the database every time, a second writer's included."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from store_rows import member

from switchboard import db, store_engine
from switchboard.store import CACHED_TABLES, Store

pytestmark = [pytest.mark.postgres]

ROOM_TOUCH = sa.text("UPDATE rooms SET rules_text=:t WHERE id=:id")


class Reads:
    """How many statements a store sent, counted at its seam."""

    def __init__(self, store: Store) -> None:
        self.n = 0
        sql = store.sql
        real = sql._execute  # type: ignore[attr-defined]

        def counted(*a: Any, **kw: Any) -> Any:
            self.n += 1
            return real(*a, **kw)

        sql._execute = counted  # type: ignore[attr-defined]


def _second_writer(store: Store) -> Iterator[Store]:
    """Another store on the same database, on its own connection: a second broker process's, for this."""
    if store.sql.backend == "sqlite":
        path = store.con.execute("PRAGMA database_list").fetchone()[2]
        con = db.connect(path)
        try:
            yield Store(con, store.clock)
        finally:
            con.close()
        return
    pg = store.sql
    assert isinstance(pg, store_engine.PostgresStatements)
    other = store_engine.PostgresStatements(pg.engine)
    try:
        yield Store.on_postgres(other, store.clock)
    finally:
        other.close()


@pytest.fixture
def two(store_on: Store) -> Iterator[tuple[Store, Store, int, int]]:
    """The store, a second writer on its database, a room and an agent's membership in it."""
    room = store_on.create_room("#cache", "alice", 10, 5)
    mid = member(store_on, room.id, "bob")
    gen = _second_writer(store_on)
    other = next(gen)
    yield store_on, other, room.id, mid
    gen.close()


def test_the_cached_tables_are_the_four_hot_lookups() -> None:
    """What the step keeps is named in one place, and only these four lookups use it: a fifth would need its
    own invalidation and its own line in DESIGN.md §4.3. Fails if the list grows without that."""
    assert CACHED_TABLES == ("rooms", "memberships", "participants", "meetings")


def test_outside_a_task_every_read_goes_to_the_database(two: tuple[Store, Store, int, int]) -> None:
    """The store's own tests, the CLI and a worker thread use a store with no task running: nothing is
    kept, and a second writer's change is seen at once. Fails if the cache served a read with no step."""
    store, other, rid, mid = two
    reads = Reads(store)
    store.room_by_id(rid)
    store.room_by_id(rid)
    assert reads.n == 2
    with other.sql.tx():
        other.sql.run(ROOM_TOUCH, {"t": "theirs", "id": rid})
    assert store.room_by_id(rid).rules_text == "theirs"  # type: ignore[union-attr]


def test_a_step_reads_each_row_once_and_a_write_drops_it(two: tuple[Store, Store, int, int]) -> None:
    """Within one task's step, the room, the membership, the agent's participant and the room's open call
    are each read once; a write to a table (here the store's own update of the room's rules) drops that
    table's entries, so the next read sees the write, and the other tables stay kept. Fails if a repeat
    read goes to the database, or if a row is served after its table was written."""
    store, _other, rid, mid = two
    pid = store.get_membership(mid).participant_id  # type: ignore[union-attr]
    reads = Reads(store)

    async def step() -> None:
        for _ in range(3):
            assert store.room_by_id(rid) is not None
            assert store.get_membership(mid) is not None
            assert store.get_participant(pid) is not None
            assert store.open_meeting(rid) is None  # a None is kept too
        assert reads.n == 4
        store.set_room_rules(rid, "ours")  # its write, then its own read of the room
        n = reads.n
        assert store.room_by_id(rid).rules_text == "ours"  # type: ignore[union-attr]
        assert reads.n == n  # set_room_rules's own read after the write is what's kept
        store.get_membership(mid)
        store.get_participant(pid)
        assert reads.n == n  # the other tables were not written

    asyncio.run(step())


def test_the_next_step_sees_a_second_writer(two: tuple[Store, Store, int, int]) -> None:
    """Another broker process (here a second store on its own connection) changes the room between two
    steps of the same task: the second step reads it again and sees the change. Fails if an entry
    outlived its step, which is what would make the cache wrong for a scale-out to several brokers."""
    store, other, rid, _mid = two

    async def main() -> None:
        assert store.room_by_id(rid).rules_text == ""  # type: ignore[union-attr]
        await asyncio.sleep(0)  # the step ends
        with other.sql.tx():
            other.sql.run(ROOM_TOUCH, {"t": "theirs", "id": rid})
        assert store.room_by_id(rid).rules_text == "theirs"  # type: ignore[union-attr]

    asyncio.run(main())


def test_another_task_never_sees_a_steps_entries(two: tuple[Store, Store, int, int]) -> None:
    """Two tasks whose steps run back to back, the second before the first's clear: the second reads the
    database, not the first's entries. Fails if the cache were the loop's rather than the step's."""
    store, other, rid, _mid = two
    seen: list[str] = []

    async def first() -> None:
        seen.append(store.room_by_id(rid).rules_text)  # type: ignore[union-attr]
        with other.sql.tx():
            other.sql.run(ROOM_TOUCH, {"t": "theirs", "id": rid})

    async def second() -> None:
        seen.append(store.room_by_id(rid).rules_text)  # type: ignore[union-attr]

    async def main() -> None:
        # both ready at once: the loop runs first's step, then second's, then first's clear
        await asyncio.gather(first(), second())

    asyncio.run(main())
    assert seen == ["", "theirs"]


def test_a_transaction_reads_the_database(two: tuple[Store, Store, int, int]) -> None:
    """A read inside a transaction is never served from the step, and never fills it: a read-then-write
    keeps its guarantee, and a row read inside a transaction that rolls back is not kept. Fails if a
    transaction's read were cached."""
    store, other, rid, _mid = two
    rolled = sa.text("UPDATE rooms SET rules_text='rolled back' WHERE id=:id")

    async def step() -> None:
        assert store.room_by_id(rid).rules_text == ""  # type: ignore[union-attr]
        with other.sql.tx():
            other.sql.run(ROOM_TOUCH, {"t": "theirs", "id": rid})
        with store.sql.tx():
            assert store.room_by_id(rid).rules_text == "theirs"  # type: ignore[union-attr]
        with pytest.raises(RuntimeError):
            with store.sql.tx():
                store.sql.run(rolled, {"id": rid})
                assert store.room_by_id(rid).rules_text == "rolled back"  # type: ignore[union-attr]
                raise RuntimeError("roll it back")
        assert store.room_by_id(rid).rules_text == "theirs"  # type: ignore[union-attr]

    asyncio.run(step())


def test_a_timers_step_keeps_its_reads_until_it_returns(two: tuple[Store, Store, int, int]) -> None:
    """``Store.step()`` is the cache for a loop callback outside a task (the hub's members frame): its reads
    are kept inside and dropped when it returns. Fails if they were kept past it."""
    store, other, rid, _mid = two
    reads = Reads(store)
    with store.step():
        store.room_by_id(rid)
        store.room_by_id(rid)
        with store.step():  # a nested one joins it
            store.room_by_id(rid)
    assert reads.n == 1
    with other.sql.tx():
        other.sql.run(ROOM_TOUCH, {"t": "theirs", "id": rid})
    with store.step():
        assert store.room_by_id(rid).rules_text == "theirs"  # type: ignore[union-attr]
    assert reads.n == 2


@pytest.mark.parametrize(
    "sql, tables",
    [
        ("SELECT * FROM rooms WHERE id=:id", set()),
        ("  with x AS (SELECT 1) SELECT * FROM x", set()),
        ("UPDATE rooms SET name=:n WHERE id=:id", {"rooms"}),
        ("update OR ignore memberships SET held=1", {"memberships"}),
        (
            "INSERT INTO participants(harness) VALUES(:h) ON CONFLICT(harness) DO UPDATE SET x=1",
            {"participants"},
        ),
        ("INSERT OR REPLACE INTO meetings(id) VALUES(1)", {"meetings"}),
        ('DELETE FROM "rooms" WHERE id=:id', {"rooms"}),
        ("REPLACE INTO meta(key) VALUES('k')", {"meta"}),
        ("WITH d AS (DELETE FROM deliveries RETURNING *) UPDATE batches SET n=1", {"deliveries", "batches"}),
        ("SELECT * FROM rooms FOR UPDATE", set()),
        ("PRAGMA foreign_keys=ON", {store_engine.ALL}),
        ("CREATE TABLE t(x)", {store_engine.ALL}),
    ],
)
def test_what_a_statement_writes(sql: str, tables: set[str]) -> None:
    """The tables a statement writes, which drop the step's entries of those tables: a read writes none,
    a write names its table wherever it stands (a CTE's included), and anything the pattern can't name
    counts as every table. Fails if a write to a cached table could go unseen."""
    assert store_engine.writes_of_text(sql) == tables
    assert store_engine.writes_of(sa.text(sql)) == tables


def test_a_core_statement_names_its_table() -> None:
    """A Core construct (an upsert, a select) says what it writes from its own table, not its text."""
    t = sa.table("rooms", sa.column("id"))
    assert store_engine.writes_of(sa.select(t)) == set()
    assert store_engine.writes_of(sa.update(t).values(id=1)) == {"rooms"}
    assert store_engine.writes_of(sa.insert(t).values(id=1)) == {"rooms"}


# ------------------------------------------------------------------ autocommit on Postgres
@pytest.fixture
def pg(postgres_engine: sa.Engine) -> Iterator[tuple[store_engine.PostgresStatements, list[str]]]:
    """``PostgresStatements`` on an empty schema with a table, and what its connection sent: each statement,
    and a ``BEGIN`` for each real transaction (the ``begin`` of a level that isn't autocommit)."""
    with postgres_engine.begin() as c:
        c.execute(sa.text("CREATE TABLE t(x INTEGER PRIMARY KEY)"))
    sent: list[str] = []
    sql = store_engine.PostgresStatements(postgres_engine)

    def begin(conn: Any) -> None:
        if conn.get_execution_options().get("isolation_level") != store_engine.AUTOCOMMIT:
            sent.append("BEGIN")

    sa.event.listen(postgres_engine, "before_cursor_execute", lambda *a: sent.append(a[2].split()[0]))
    sa.event.listen(postgres_engine, "begin", begin)
    try:
        yield sql, sent
    finally:
        sql.close()


def test_a_lone_statement_is_one_round_trip(pg: tuple[store_engine.PostgresStatements, list[str]]) -> None:
    """Outside ``tx`` a statement is sent alone in autocommit, and still commits on its own: another
    connection sees it at once. Fails if a lone statement opened a transaction (BEGIN, it, COMMIT)."""
    sql, sent = pg
    assert sql.run(sa.text("INSERT INTO t(x) VALUES(1)")) == 1
    assert sql.one(sa.text("SELECT x FROM t"))[0] == 1  # type: ignore[index]
    assert sent == ["INSERT", "SELECT"]
    assert not sql.conn.in_transaction() and not sql.in_tx()
    with sql.engine.connect() as other:
        assert other.execute(sa.text("SELECT count(*) FROM t")).scalar() == 1


def test_a_transaction_is_still_one_and_rolls_back(
    pg: tuple[store_engine.PostgresStatements, list[str]],
) -> None:
    """``tx`` is a real transaction at READ COMMITTED, as before: its statements commit together, an
    exception rolls back all of them, a nested one joins the outer, and the connection is back in
    autocommit after it. Fails if autocommit leaked into a transaction (a half-written one survives)."""
    sql, sent = pg
    with pytest.raises(RuntimeError):
        with sql.tx():
            assert sql.in_tx()
            sql.run(sa.text("INSERT INTO t(x) VALUES(1)"))
            with sql.tx():
                sql.run(sa.text("INSERT INTO t(x) VALUES(2)"))
            raise RuntimeError("roll it back")
    assert sql.one(sa.text("SELECT count(*) FROM t"))[0] == 0  # type: ignore[index]
    assert sent == ["BEGIN", "INSERT", "INSERT", "SELECT"]
    with sql.tx():
        assert sql.conn.get_execution_options()["isolation_level"] == store_engine.TX_LEVEL
        sql.run(sa.text("INSERT INTO t(x) VALUES(3)"))
    assert sql.conn.get_execution_options()["isolation_level"] == store_engine.AUTOCOMMIT
    assert not sql.in_tx()
    assert sql.one(sa.text("SELECT x FROM t"))[0] == 3  # type: ignore[index]


def test_a_failed_lone_statement_leaves_the_connection_usable(
    pg: tuple[store_engine.PostgresStatements, list[str]],
) -> None:
    """A lone statement that fails (a unique key) has no transaction to abort, so the next one runs, and
    the next transaction too. Fails if a failure left the connection in an aborted transaction."""
    sql, _sent = pg
    sql.run(sa.text("INSERT INTO t(x) VALUES(1)"))
    with pytest.raises(store_engine.INTEGRITY_ERRORS):
        sql.run(sa.text("INSERT INTO t(x) VALUES(1)"))
    sql.run(sa.text("INSERT INTO t(x) VALUES(2)"))
    with sql.tx():
        sql.run(sa.text("INSERT INTO t(x) VALUES(3)"))
    assert sql.one(sa.text("SELECT count(*) FROM t"))[0] == 3  # type: ignore[index]


def test_sqlite_says_whether_a_transaction_is_open(tmp_path: Any) -> None:
    """SQLite's seam answers ``in_tx`` from its connection: inside ``db.tx``, and only there."""
    con: sqlite3.Connection = db.open_db(tmp_path / "switchboard.db")
    try:
        sql = store_engine.SQLiteStatements(con)
        assert not sql.in_tx()
        with sql.tx():
            assert sql.in_tx()
        assert not sql.in_tx()
    finally:
        con.close()
