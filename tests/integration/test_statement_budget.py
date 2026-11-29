"""Each hot operation runs within a budget of statements, on SQLite and on Postgres (#1029).

On Postgres every statement is a network round trip, and the broker calls its store synchronously on its
one event loop, so a say that sends 100 statements holds the loop for 100 round trips (the spike's numbers
are in #1029). The round trips were cut (a lone statement in autocommit, ``store_engine.PostgresStatements``;
the operation's cache, ``Store.operation``), and this holds them there: an agent's say, read and wait, a
hook, and a person's post, each counted alone in a quiet broker. A change that adds a statement to one of
them fails here, and says by how many; a change that removes some lowers its budget (the numbers only go
down).

What is counted is everything the broker's own thread sends its store while the operation runs, the token
check and the MCP session included: on SQLite the statements (a transaction's ``BEGIN`` and ``COMMIT`` are
in-process, and not counted); on Postgres the round trips, each statement plus the ``BEGIN`` and ``COMMIT``
of each real transaction (a lone statement in autocommit has neither). The broker's background loops (the
engine's tick, maintenance, the webhook notifier) are stopped once the room is set up, so nothing else runs
on the loop during a count. On Postgres the broker runs through the bypass of the spike (``tests/perf`` on
``spike/1029-loop-stall``): the app's ``Store`` is one on ``PostgresStatements``, since the broker still
refuses a Postgres URL at start until #1018 is done; its SQLite file stays for the few service paths that
still open ``db.tx`` on it (join), none of them counted here.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
from conftest import InProcBroker, _need_postgres, _postgres_schema
from fakes import fake_agent
from fakes.fake_agent import FakeAgent

from switchboard import config
from switchboard.broker import agent_tokens

pytestmark = [pytest.mark.postgres]

ROOM = "budget"

# operation -> {engine: its budget}: SQLite's in statements, Postgres's in round trips. Only lower these.
BUDGETS: dict[str, dict[str, int]] = {
    # before #1029: SQLite 96, Postgres 267
    "agent say (nobody waiting)": {"sqlite": 65, "postgres": 80},
    # 14, 42
    "agent read (20 messages)": {"sqlite": 12, "postgres": 12},
    # 76, 202
    "agent wait (a message queued)": {"sqlite": 61, "postgres": 83},
    # 13, 39
    "hook PostToolUse (nothing queued)": {"sqlite": 11, "postgres": 15},
    # 83, 232
    "person post (nobody waiting)": {"sqlite": 54, "postgres": 69},
    # 148, 379
    "person post waking 2 wait()s": {"sqlite": 115, "postgres": 160},
}


class Count:
    """What the broker's thread sent its store: statements, and Postgres's real transactions."""

    def __init__(self) -> None:
        self.thread = 0  # the broker loop's thread, once known
        self.statements = 0
        self.transactions = 0

    def reset(self) -> None:
        self.statements = self.transactions = 0

    def mine(self) -> bool:
        return threading.get_ident() == self.thread

    def sqlite_trace(self, stmt: str) -> None:
        # a statement the store sent, not a trigger's body ("-- TRIGGER ...") or a transaction's own
        # BEGIN and COMMIT, which are in-process on SQLite
        if not self.mine():
            return
        head = stmt.lstrip()[:10].upper()
        if not head.startswith(("--", "BEGIN", "COMMIT", "ROLLBACK", "END", "SAVEPOINT", "RELEASE")):
            self.statements += 1

    def round_trips(self, engine: str) -> int:
        return self.statements + (2 * self.transactions if engine == "postgres" else 0)


@pytest.fixture(params=["sqlite", "postgres"])
def counted(
    request: pytest.FixtureRequest, tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[str, InProcBroker, Count]]:
    """A test-mode broker on each engine, its store's statements counted (``Count``)."""
    count = Count()
    cfg = config.from_dict(
        {
            "human_name": "alice",
            "delivery": {"rate_limit_s": 0, "budget_per_hour": 1_000_000_000, "quiet_s": 0, "max_hold_s": 0},
        }
    )
    if request.param == "sqlite":
        broker = InProcBroker(tmp_home, cfg).start()
        try:
            count.thread = broker.on_loop(threading.get_ident)
            broker.on_loop(lambda: broker.state.store.con.set_trace_callback(count.sqlite_trace))
            yield "sqlite", broker, count
        finally:
            broker.stop()
        return
    _need_postgres()
    import sqlalchemy as sa

    import switchboard.broker.app as app_mod
    from switchboard import schema_revisions, store_engine
    from switchboard.store import Store

    with _postgres_schema() as engine:
        schema_revisions.upgrade_postgres(engine)
        sql = store_engine.PostgresStatements(engine)

        def statement(*_: Any) -> None:
            if count.mine():
                count.statements += 1

        def begin(conn: Any) -> None:
            # a real transaction (tx()): a lone statement's marker in autocommit sends nothing
            if count.mine() and conn.get_execution_options().get("isolation_level") != "AUTOCOMMIT":
                count.transactions += 1

        sa.event.listen(engine, "before_cursor_execute", statement)
        sa.event.listen(engine, "begin", begin)

        class PgStore(Store):
            def __init__(self, con: Any, clock: Any = None, **_: Any) -> None:
                super().__init__(con, clock, sql=sql)

        monkeypatch.setattr(app_mod, "Store", PgStore)
        broker = InProcBroker(tmp_home, cfg).start()
        try:
            assert broker.state.store.sql.backend == "postgresql"  # the bypass took
            count.thread = broker.on_loop(threading.get_ident)
            # the agents' token lives in the broker's store, Postgres here: FakeAgent is handed it
            token = agent_tokens.new_token()
            broker.on_loop(
                lambda: broker.state.store.agent_token_add(None, "budget", agent_tokens.token_hash(token))
            )
            monkeypatch.setitem(fake_agent._TOKENS, (str(broker.paths.home), None), token)
            monkeypatch.setattr(fake_agent, "_live", lambda paths, token: True)
            yield "postgres", broker, count
        finally:
            broker.stop()
            sql.close()


async def _idle(broker: InProcBroker, names: set[str]) -> None:
    """Until each named agent's wait() is open (its status idle, nothing queued): an event, polled."""
    while True:
        who = await asyncio.to_thread(broker.call, "room.who", {"room": ROOM})
        idle = {m["name"] for m in who["members"] if m["status"] == "idle" and m["queued"] == 0}
        if names <= idle:
            return
        await asyncio.sleep(0.005)


async def _frames_sent(broker: InProcBroker) -> None:
    """Until the hub has no members or settings frame waiting to be sent: an event, polled."""
    hub = broker.state.hub
    while await asyncio.to_thread(
        broker.on_loop, lambda: bool(hub._members_pending or hub._settings_pending)
    ):
        await asyncio.sleep(0.01)


async def _measure(broker: InProcBroker, count: Count, op: Any) -> int:
    """The store's statements (and Postgres's transactions) while ``op`` runs, the room's members and
    settings frames it schedules (200 ms later, ``broker/hub.py``) included: any pending from before are
    sent first, so each op counts its own."""
    await _frames_sent(broker)
    await asyncio.to_thread(broker.on_loop, count.reset)
    await op()
    await _frames_sent(broker)
    return count.statements, count.transactions  # type: ignore[return-value]


async def test_hot_operations_stay_within_their_statement_budget(
    counted: tuple[str, InProcBroker, Count],
) -> None:
    """A say, a read, a wait, a hook and a person's post, each alone, send no more than their budget: on
    Postgres a lone statement is one round trip (autocommit, not BEGIN, the statement and COMMIT), and the
    rooms, memberships, participants and calls an operation reads again come from its cache. Without
    autocommit a read's 15 statements are 45 round trips; without the cache a say reads its room 14 times."""
    engine, broker, count = counted
    got: dict[str, tuple[int, int]] = {}
    await asyncio.to_thread(broker.call, "room.create", {"name": ROOM})
    async with AsyncExitStack() as stack:
        worker = await stack.enter_async_context(FakeAgent(broker.home, "w", ack="immediate"))
        await worker.join(ROOM, "worker")
        listeners = []
        for i in range(2):
            a = await stack.enter_async_context(FakeAgent(broker.home, f"l{i}", ack="immediate"))
            await a.join(ROOM, f"listener-{i}")
            listeners.append(a)
        for i in range(25):
            await worker.say(ROOM, f"seed {i}")
        for a in (worker, *listeners):
            await a.read(ROOM, limit=20)
        # quiet: the background loops stopped (the module's docstring); the lifespan's shutdown awaits them
        await asyncio.to_thread(broker.on_loop, lambda: [t.cancel() for t in broker.state.tasks])

        got["agent say (nobody waiting)"] = await _measure(
            broker, count, lambda: worker.say(ROOM, "count me")
        )
        got["agent read (20 messages)"] = await _measure(broker, count, lambda: worker.read(ROOM, limit=20))

        def post(text: str) -> Any:
            return asyncio.to_thread(broker.call, "human.say", {"room": ROOM, "text": text})

        got["person post (nobody waiting)"] = await _measure(broker, count, lambda: post("count me"))
        got["agent wait (a message queued)"] = await _measure(
            broker, count, lambda: worker.wait(ROOM, timeout_s=5)
        )
        await listeners[0].read(ROOM, limit=20)
        got["hook PostToolUse (nothing queued)"] = await _measure(
            broker, count, lambda: listeners[0].hook("PostToolUse")
        )
        for a in listeners:
            await a.read(ROOM, limit=20)
        waits = [a.wait_task(ROOM, timeout_s=60) for a in listeners]
        await _idle(broker, {"listener-0", "listener-1"})

        async def post_and_wake() -> None:
            await post("wake up")
            res = await asyncio.gather(*waits)
            assert all(r["status"] == "messages" for r in res), res

        got["person post waking 2 wait()s"] = await _measure(broker, count, post_and_wake)

    trips = {op: s + (2 * t if engine == "postgres" else 0) for op, (s, t) in got.items()}
    print(engine, {op: (trips[op], *got[op]) for op in got})
    over = {op: (n, BUDGETS[op][engine]) for op, n in trips.items() if n > BUDGETS[op][engine]}
    assert not over, f"over budget on {engine} (sent, budget): {over}"
