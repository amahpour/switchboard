"""How long the broker's event loop stalls on its store, SQLite against Postgres (the spike for #1029).

The broker calls the store synchronously on its one event loop (the delivery engine is synchronous and the
services call the store directly), so every statement's round trip is time the loop serves nobody else.
This measures that, and doesn't change it: an in-process broker (``conftest.InProcBroker``) in a child
process of its own, on SQLite or on a Postgres schema of its own (optionally behind ``delay_proxy.py``),
under a load of fake agents (``tests/fakes/fake_agent.py``) saying, reading and waiting in a few rooms and a
person posting. It reports:

- the loop's lag: a ticker task on the broker's loop sleeps 10 ms over and over, and each late wakeup is
  a stall (p50, p99, max);
- the share of the loop's wall time spent inside ``Store`` methods, and statements a second;
- say, read and wake latency as the agents saw them;
- how many statements (and Postgres transactions) a say, a person's post, a wait() wake and a history
  read run.

Postgres is refused at start until #1018 is done, so the child goes round it, in its own process only: the
broker's config names no store URL (``store_engine.check_start`` sees SQLite and passes), and the app's
``Store`` is swapped for one on ``PostgresStatements`` (its SQLite connection stays, for the few service
paths that still open ``db.tx`` on it, none of them on the paths measured). The child reports the
backend its store runs on, so a broker left on SQLite fails the test. Nothing in ``src/`` changes.

A scenario is ``sqlite``, ``pg`` (the URL as given) or ``pg+<n>ms`` (through ``delay_proxy.py``), and
``:ac`` after a Postgres one sends a lone statement in autocommit. Run (one suite a machine, CLAUDE.md):

    SWITCHBOARD_TEST_POSTGRES_URL=postgresql+psycopg://user:pw@127.0.0.1:5432/db \\
        uv run python tests/perf/loop_stall.py --seconds 20 --trials 9 --out results.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
from contextlib import AsyncExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
ROOT = TESTS.parent
for p in (str(ROOT), str(TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

POSTGRES_URL_ENV = "SWITCHBOARD_TEST_POSTGRES_URL"
AUTOCOMMIT_ENV = "SWITCHBOARD_PERF_AUTOCOMMIT"  # the child's PostgresStatements sends a lone statement alone
TICK_S = 0.010
ROOMS = 3
LISTENERS_PER_ROOM = 2  # wait(); on a wake, read and reply
WORKER_PERIOD_S = 0.1  # one worker a room: say, then read, every 100 ms
PERSON_PERIOD_S = 1.0 / ROOMS  # the person posts in each room once a second, in turn
SETTLE_S = 0.05


def pct(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * q) - 1)]


def summary_ms(values: list[float]) -> dict[str, float]:
    return {
        "n": len(values),
        "p50_ms": round(pct(values, 0.5) * 1000, 3),
        "p99_ms": round(pct(values, 0.99) * 1000, 3),
        "max_ms": round(max(values) * 1000, 3) if values else float("nan"),
    }


# ------------------------------------------------------------------ the broker's side (a child process)


class Probe:
    """What the child counts: the ticker's lag, statements, transactions, time inside ``Store``."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.lags: list[float] = []
        self.statements = 0
        self.transactions = 0
        self.store_calls = 0
        self.store_s = 0.0
        self.store_max_s = 0.0
        self.by_method: dict[str, int] = {}
        self.started = time.perf_counter()

    def snapshot(self) -> dict[str, Any]:
        elapsed = time.perf_counter() - self.started
        return {
            "elapsed_s": elapsed,
            "lag": summary_ms(list(self.lags)),
            "statements": self.statements,
            "transactions": self.transactions,
            "store_calls": self.store_calls,
            "store_s": self.store_s,
            "store_max_ms": round(self.store_max_s * 1000, 3),
            "loop_in_store": self.store_s / elapsed if elapsed else 0.0,
            "by_method": dict(sorted(self.by_method.items(), key=lambda kv: -kv[1])[:12]),
        }


def _time_store(store_cls: type, probe: Probe) -> None:
    """Wrap every public ``Store`` method: the outermost call's wall time and the number of calls."""
    depth = threading.local()

    def wrap(fn: Any) -> Any:
        def timed(*a: Any, **kw: Any) -> Any:
            d = getattr(depth, "d", 0)
            depth.d = d + 1
            t = time.perf_counter()
            try:
                return fn(*a, **kw)
            finally:
                depth.d = d
                if d == 0:
                    took = time.perf_counter() - t
                    probe.store_calls += 1
                    probe.by_method[fn.__name__] = probe.by_method.get(fn.__name__, 0) + 1
                    probe.store_s += took
                    probe.store_max_s = max(probe.store_max_s, took)

        timed.__wrapped__ = fn  # type: ignore[attr-defined]
        return timed

    for name, value in list(vars(store_cls).items()):
        if (
            not name.startswith("_")
            and callable(value)
            and not isinstance(value, (classmethod, staticmethod))
        ):
            setattr(store_cls, name, wrap(value))


def _postgres_engine(url: str) -> tuple[Any, Any, str]:
    """An engine on a fresh schema, filled by the schema's revisions; the admin engine; the schema."""
    import uuid

    import sqlalchemy as sa

    from switchboard import schema_revisions, store_engine

    schema = f"sb_perf_{uuid.uuid4().hex[:12]}"
    store = store_engine.resolve(url, "unused.db")
    admin = store_engine.postgres_engine(store)
    with admin.begin() as c:
        c.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
    engine = store_engine.postgres_engine(store, connect_args={"options": f"-csearch_path={schema}"})
    schema_revisions.upgrade_postgres(engine)
    return engine, admin, schema


def _autocommit_statements() -> type:
    """``PostgresStatements`` with a lone statement sent alone (autocommit: one round trip, not BEGIN,
    the statement and COMMIT); ``tx()`` is still a real transaction. The ``:ac`` scenarios measure it."""
    from switchboard import store_engine

    class AutocommitStatements(store_engine.PostgresStatements):
        def __init__(self, engine: Any) -> None:
            super().__init__(engine)
            self.conn.execution_options(isolation_level="AUTOCOMMIT")

        @contextmanager
        def _tx(self) -> Any:
            if self.conn.in_transaction():
                yield
                return
            with self.conn.begin():  # under AUTOCOMMIT a marker only: nothing is sent
                yield

        @contextmanager
        def tx(self) -> Any:
            if self.conn.in_transaction() and self.conn.get_isolation_level() != "AUTOCOMMIT":
                yield
                return
            self.conn.execution_options(isolation_level="READ COMMITTED")
            try:
                with self.conn.begin():
                    yield
            finally:
                self.conn.execution_options(isolation_level="AUTOCOMMIT")

    return AutocommitStatements


def serve(home: Path, pg_url: str | None) -> None:
    """The child: the broker on its loop thread, the ticker on that loop, signals as the control."""
    import sqlalchemy as sa
    from conftest import InProcBroker

    import switchboard.broker.app as app_mod
    from switchboard import config, store_engine
    from switchboard.broker import agent_tokens
    from switchboard.store import Store

    probe = Probe()
    _time_store(Store, probe)
    AutocommitStatements = _autocommit_statements()
    engine = admin = schema = None
    if pg_url:
        engine, admin, schema = _postgres_engine(pg_url)
        sa.event.listen(
            engine, "before_cursor_execute", lambda *a: setattr(probe, "statements", probe.statements + 1)
        )
        sa.event.listen(engine, "begin", lambda *a: setattr(probe, "transactions", probe.transactions + 1))
        pg_sql = (
            AutocommitStatements if os.environ.get(AUTOCOMMIT_ENV) else store_engine.PostgresStatements
        )(engine)

        class PgStore(Store):
            def __init__(self, con: Any, clock: Any = None, **_: Any) -> None:
                super().__init__(con, clock, sql=pg_sql)

        # the bypass, in this process only (the module's docstring)
        app_mod.Store = PgStore  # type: ignore[misc]

    cfg = config.from_dict(
        {"human_name": "alice", "delivery": {"rate_limit_s": 0, "budget_per_hour": 1_000_000_000}}
    )
    broker = InProcBroker(home, cfg).start()

    def count_sqlite(stmt: str) -> None:
        # what Postgres's count sees: a statement the store sends, not a trigger's body ("-- TRIGGER ...")
        # and not the transaction's own BEGIN/COMMIT, which are counted as one transaction
        head = stmt.lstrip()[:10].upper()
        if head.startswith("--"):
            return
        if head.startswith("BEGIN"):
            probe.transactions += 1
        elif not head.startswith(("COMMIT", "ROLLBACK", "END", "SAVEPOINT", "RELEASE")):
            probe.statements += 1

    def setup() -> str:
        if not pg_url:
            broker.state.store.con.set_trace_callback(count_sqlite)
        token = agent_tokens.new_token()
        broker.state.store.agent_token_add(None, "perf", agent_tokens.token_hash(token))
        return token

    token = broker.on_loop(setup)

    async def ticker() -> None:
        while True:
            t = time.perf_counter()
            await asyncio.sleep(TICK_S)
            probe.lags.append(time.perf_counter() - t - TICK_S)

    assert broker.loop is not None
    broker.loop.call_soon_threadsafe(lambda: broker.loop.create_task(ticker()))  # type: ignore[union-attr]

    seq = {"n": 0}

    def ack(name: str, body: dict[str, Any]) -> None:
        seq["n"] += 1
        tmp = home / f".{name}.tmp"
        tmp.write_text(json.dumps({"seq": seq["n"], **body}))
        tmp.replace(home / name)

    signal.signal(signal.SIGUSR1, lambda *_: (probe.reset(), ack("perf-ack.json", {})))
    signal.signal(signal.SIGUSR2, lambda *_: ack("perf-ack.json", probe.snapshot()))
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    (home / "perf-ready.json").write_text(
        json.dumps({"token": token, "pid": os.getpid(), "backend": broker.state.store.sql.backend})
    )
    while not stopping.wait(0.2):
        pass
    broker.stop()
    if engine is not None:
        engine.dispose()
        with admin.begin() as c:
            c.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


# ------------------------------------------------------------------ the load's side (the parent)


class Child:
    """The broker child: start, reset and read its probe (a signal, then its acknowledgement)."""

    def __init__(self, home: Path, pg_url: str | None, env: dict[str, str]):
        self.home = home
        self.last = 0
        cmd = [sys.executable, str(Path(__file__)), "--serve", str(home)]
        if pg_url:
            cmd += ["--pg-url", pg_url]
        self.log = (home / "child.log").open("w+")
        self.proc = subprocess.Popen(cmd, env=env, stdout=self.log, stderr=self.log, stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + 90
        while not (home / "perf-ready.json").exists():
            if self.proc.poll() is not None or time.monotonic() > deadline:
                self.log.seek(0)
                raise RuntimeError("broker child did not start:\n" + self.log.read()[-4000:])
            time.sleep(0.02)  # polls for the ready file; not a wait meaning "by now"
        ready = json.loads((home / "perf-ready.json").read_text())
        self.token = ready["token"]
        self.backend = ready["backend"]

    async def _signal(self, sig: int) -> dict[str, Any]:
        self.proc.send_signal(sig)
        path = self.home / "perf-ack.json"
        deadline = time.monotonic() + 120
        while True:
            try:
                body = json.loads(path.read_text())
                if body["seq"] > self.last:
                    self.last = body["seq"]
                    return body
            except (FileNotFoundError, json.JSONDecodeError):
                pass
            if time.monotonic() > deadline:
                raise RuntimeError("broker child did not acknowledge")
            await asyncio.sleep(0.001)

    async def reset(self) -> None:
        await self._signal(signal.SIGUSR1)

    async def snapshot(self) -> dict[str, Any]:
        return await self._signal(signal.SIGUSR2)

    def stop(self, failed: bool = False) -> None:
        if failed:
            self.log.seek(0)
            print("---- broker child's log (tail)\n" + self.log.read()[-6000:], file=sys.stderr)
        self.proc.terminate()
        try:
            self.proc.wait(30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(5)
        self.log.close()


def room_name(i: int) -> str:
    return f"perf-{i}"


async def human_say(home: Path, room: str, text: str) -> None:
    from switchboard.mcp.client import call_sync
    from switchboard.paths import Paths

    await asyncio.to_thread(call_sync, Paths.from_home(home).sock, "human.say", {"room": room, "text": text})


async def wait_idle(home: Path, room: str, names: set[str]) -> None:
    """Until each named agent's wait() is open (its status is idle), through the real socket."""
    from switchboard.mcp.client import call_sync
    from switchboard.paths import Paths

    deadline = time.monotonic() + 180
    while True:
        who = await asyncio.to_thread(call_sync, Paths.from_home(home).sock, "room.who", {"room": room})
        idle = {m["name"] for m in who["members"] if m["status"] == "idle"}
        if names <= idle:
            return
        if time.monotonic() > deadline:
            raise RuntimeError(f"agents never opened wait(): {names - idle}: {who['members']}")
        await asyncio.sleep(0.005)


async def open_waits(home: Path, agents: list[Any], room: str) -> list[asyncio.Task[dict[str, Any]]]:
    """Each agent in wait(), with nothing queued: a wait() that returns early (a chatter batch delivered
    late) is opened again, until every one is open (idle) at once and none has returned."""
    from switchboard.mcp.client import call_sync
    from switchboard.paths import Paths

    tasks: dict[int, asyncio.Task[dict[str, Any]]] = {}
    deadline = time.monotonic() + 300
    while True:
        for i, a in enumerate(agents):
            t = tasks.get(i)
            if t is None or t.done():
                if t is not None:
                    t.result()
                    a.calls.clear()
                tasks[i] = a.wait_task(room, timeout_s=60)
        who = await asyncio.to_thread(call_sync, Paths.from_home(home).sock, "room.who", {"room": room})
        idle = {m["name"] for m in who["members"] if m["status"] == "idle" and m["queued"] == 0}
        if {a.name for a in agents} <= idle and not any(t.done() for t in tasks.values()):
            return list(tasks.values())
        if time.monotonic() > deadline:
            raise RuntimeError(f"agents never opened wait(): {who['members']}")
        await asyncio.sleep(0.01)


async def count_ops(
    child: Child, home: Path, worker: Any, listeners: list[Any], trials: int
) -> dict[str, Any]:
    """Statements per operation: each one alone, in a quiet broker, the median of ``trials``."""
    room = room_name(0)
    out: dict[str, list[dict[str, Any]]] = {}

    async def measured(name: str, op: Any) -> None:
        await child.reset()
        await op()
        await asyncio.sleep(SETTLE_S)  # lets a delivery the op scheduled finish inside the window
        snap = await child.snapshot()
        out.setdefault(name, []).append(snap)

    for i in range(25):
        await worker.say(room, f"seed {i}")
    for _ in range(trials):
        await measured("agent say (nobody waiting)", lambda: worker.say(room, "count me"))
        await measured("agent read (20 messages)", lambda: worker.read(room, limit=20))
        await measured("person post (nobody waiting)", lambda: human_say(home, room, "count me"))
        await worker.read(room, limit=20)
        tasks = await open_waits(home, listeners, room)

        async def post_and_wake(tasks: list[asyncio.Task[dict[str, Any]]] = tasks) -> None:
            await human_say(home, room, "wake up")
            await asyncio.gather(*tasks)

        await measured(f"person post waking {len(listeners)} wait()s", post_and_wake)
        for lst in listeners:
            lst.calls.clear()
    idle_tasks = await open_waits(home, listeners, room)
    await child.reset()
    await asyncio.sleep(3.0)  # the idle window measured: background ticks with waits open
    idle = await child.snapshot()
    await human_say(home, room, "done idling")
    await asyncio.gather(*idle_tasks)

    def med(rows: list[dict[str, Any]], key: str) -> float:
        return statistics.median(r[key] for r in rows)

    counts = {
        k: {
            "statements": med(v, "statements"),
            "transactions": med(v, "transactions"),
            "store_calls": med(v, "store_calls"),
            "store_ms": round(med(v, "store_s") * 1000, 3),
            "by_method": v[len(v) // 2]["by_method"],
        }
        for k, v in out.items()
    }
    counts["idle, per second (waits open)"] = {
        "statements": round(idle["statements"] / idle["elapsed_s"], 2),
        "transactions": round(idle["transactions"] / idle["elapsed_s"], 2),
        "store_calls": round(idle["store_calls"] / idle["elapsed_s"], 2),
        "store_ms": round(idle["store_s"] * 1000 / idle["elapsed_s"], 3),
    }
    return counts


async def load(child: Child, home: Path, rooms: dict[int, dict[str, Any]], seconds: float) -> dict[str, Any]:
    """The load: listeners in wait(), a worker a room saying and reading, the person posting."""
    stop = asyncio.Event()
    lat: dict[str, list[float]] = {"say": [], "read": [], "wake": [], "person post": []}
    posted: dict[int, tuple[float, str]] = {}  # a room's latest post by the person: when, and its text
    wakes = {"all": 0, "by the person": 0}

    async def worker(i: int, agent: Any) -> None:
        while not stop.is_set():
            t0 = time.perf_counter()
            await agent.say(room_name(i), "working on it")
            t1 = time.perf_counter()
            await agent.read(room_name(i), limit=20)
            t2 = time.perf_counter()
            lat["say"].append(t1 - t0)
            lat["read"].append(t2 - t1)
            agent.calls.clear()
            await asyncio.sleep(max(0.0, WORKER_PERIOD_S - (t2 - t0)))

    async def listener(i: int, agent: Any) -> None:
        while not stop.is_set():
            got = await agent.wait(room_name(i), timeout_s=30)
            woke = time.perf_counter()
            if got["status"] == "timeout" or stop.is_set():
                continue
            wakes["all"] += 1
            if i in posted and f'"{posted[i][1]}"' in got.get("text", ""):
                wakes["by the person"] += 1
                lat["wake"].append(woke - posted[i][0])
            await agent.read(room_name(i), limit=20)
            await agent.say(room_name(i), "on it")
            agent.calls.clear()

    async def person() -> None:
        n = 0
        while not stop.is_set():
            i = n % ROOMS
            t = time.perf_counter()
            text = f"next thing {n}"
            posted[i] = (t, text)
            await human_say(home, room_name(i), text)
            lat["person post"].append(time.perf_counter() - t)
            n += 1
            await asyncio.sleep(max(0.0, PERSON_PERIOD_S - (time.perf_counter() - t)))

    tasks = [asyncio.create_task(listener(i, a)) for i, r in rooms.items() for a in r["listeners"]]
    for i, r in rooms.items():
        await wait_idle(home, room_name(i), {a.name for a in r["listeners"]})
    await child.reset()
    tasks += [asyncio.create_task(worker(i, r["worker"])) for i, r in rooms.items()]
    tasks.append(asyncio.create_task(person()))
    await asyncio.sleep(seconds)  # the measured window
    stop.set()
    snap = await child.snapshot()
    for i in rooms:
        await human_say(home, room_name(i), "stop")
    done, pending = await asyncio.wait(tasks, timeout=300)
    for t in pending:
        t.cancel()
    for t in done:
        t.result()
    return {
        "broker": {
            "lag": snap["lag"],
            "loop_in_store": round(snap["loop_in_store"], 4),
            "store_max_ms": snap["store_max_ms"],
            "statements_s": round(snap["statements"] / snap["elapsed_s"], 1),
            "store_calls_s": round(snap["store_calls"] / snap["elapsed_s"], 1),
        },
        "latency": {k: summary_ms(v) for k, v in lat.items()},
        "wakes": wakes,
    }


def rtt_probe(pg_url: str, n: int = 300) -> dict[str, float]:
    """``SELECT 1`` round trips through the URL, to say what a scenario's database really costs."""
    import sqlalchemy as sa

    from switchboard import store_engine

    engine = store_engine.postgres_engine(store_engine.resolve(pg_url, "unused.db"))
    try:
        with engine.connect() as c:
            c.execute(sa.text("SELECT 1"))
            times = []
            for _ in range(n):
                t = time.perf_counter()
                c.execute(sa.text("SELECT 1")).scalar()
                times.append(time.perf_counter() - t)
    finally:
        engine.dispose()
    return summary_ms(times)


@contextmanager
def delay_proxy(target_url: str, rtt_ms: float, env: dict[str, str]) -> Any:
    """``target_url`` reached through ``delay_proxy.py`` adding ``rtt_ms``: the URL to use instead."""
    from sqlalchemy.engine import make_url

    url = make_url(target_url)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(
        [
            sys.executable,
            str(HERE / "delay_proxy.py"),
            "--listen",
            str(port),
            "--target",
            f"{url.host or '127.0.0.1'}:{url.port or 5432}",
            "--rtt-ms",
            str(rtt_ms),
        ],
        env=env,
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.01)  # polls for the proxy's port
        yield url.set(host="127.0.0.1", port=port).render_as_string(hide_password=False)
    finally:
        proc.terminate()
        proc.wait(10)


async def scenario(
    home: Path, pg_url: str | None, seconds: float, trials: int, env: dict[str, str]
) -> dict[str, Any]:
    from fakes import fake_agent
    from fakes.fake_agent import FakeAgent

    from switchboard.mcp.client import call_sync
    from switchboard.paths import Paths

    child = Child(home, pg_url, env)
    try:
        # the token lives in the broker's store, which may be Postgres: hand FakeAgent the child's
        fake_agent._TOKENS[(str(Paths.from_home(home).home), None)] = child.token
        fake_agent._live = lambda paths, token: True  # type: ignore[assignment]
        async with AsyncExitStack() as stack:
            rooms: dict[int, dict[str, Any]] = {}
            for i in range(ROOMS):
                await asyncio.to_thread(
                    call_sync, Paths.from_home(home).sock, "room.create", {"name": room_name(i)}
                )
                w = await stack.enter_async_context(FakeAgent(home, f"w{i}", ack="immediate"))
                await w.join(room_name(i), f"worker-{i}")
                w.name = f"worker-{i}"
                ls = []
                for j in range(LISTENERS_PER_ROOM):
                    a = await stack.enter_async_context(FakeAgent(home, f"l{i}{j}", ack="immediate"))
                    await a.join(room_name(i), f"listener-{i}-{j}")
                    a.name = f"listener-{i}-{j}"
                    ls.append(a)
                rooms[i] = {"worker": w, "listeners": ls}
            for r in rooms.values():
                for a in [r["worker"], *r["listeners"]]:
                    await a.read(room_name(list(rooms.values()).index(r)), limit=20)
                    a.calls.clear()
            counts = await count_ops(child, home, rooms[0]["worker"], rooms[0]["listeners"], trials)
            result = await load(child, home, rooms, seconds)
            result["counts"] = counts
            result["backend"] = child.backend
            return result
    except BaseException:
        child.stop(failed=True)
        raise
    else:  # pragma: no cover
        raise AssertionError
    finally:
        if child.proc.poll() is None:
            child.stop()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--serve", help=argparse.SUPPRESS)
    parser.add_argument("--pg-url", help=argparse.SUPPRESS)
    parser.add_argument(
        "--scenarios",
        nargs="+",
        default=["sqlite", "pg", "pg:ac", "pg+0ms", "pg+1ms", "pg+1ms:ac", "pg+5ms", "pg+5ms:ac"],
    )
    parser.add_argument("--seconds", type=float, default=20.0)
    parser.add_argument("--trials", type=int, default=15)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.serve:
        serve(Path(args.serve), args.pg_url)
        return

    import tmp_homes
    from conftest import child_env, make_tmp_home

    base = os.environ.get(POSTGRES_URL_ENV, "")
    results: dict[str, Any] = {
        "config": {
            "rooms": ROOMS,
            "listeners_per_room": LISTENERS_PER_ROOM,
            "worker_period_s": WORKER_PERIOD_S,
            "person_period_s": round(PERSON_PERIOD_S, 3),
            "tick_s": TICK_S,
            "seconds": args.seconds,
            "trials": args.trials,
            "cpus": os.cpu_count(),
            "python": sys.version.split()[0],
        },
        "scenarios": {},
    }
    for name in args.scenarios:
        home = make_tmp_home()
        env = child_env(home)
        env["NO_PROXY"] = "switchboard.localhost,127.0.0.1," + env.get("NO_PROXY", "")
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT), str(TESTS)])
        try:
            engine_name, _, variant = name.partition(":")
            if variant == "ac":
                env[AUTOCOMMIT_ENV] = "1"
            elif variant:
                raise SystemExit(f"unknown variant {variant!r} (only :ac)")
            if engine_name == "sqlite":
                url_cm: Any = nullcontext(None)
            elif engine_name == "pg":
                url_cm = nullcontext(base)
            else:
                rtt = float(engine_name.split("+", 1)[1].removesuffix("ms"))
                url_cm = delay_proxy(base, rtt, env)
            if engine_name != "sqlite" and not base:
                raise SystemExit(f"{POSTGRES_URL_ENV} is not set")
            with url_cm as url:
                row: dict[str, Any] = {}
                if url:
                    row["select1_rtt"] = rtt_probe(url)
                row.update(asyncio.run(scenario(home, url, args.seconds, args.trials, env)))
            results["scenarios"][name] = row
            if args.out:
                args.out.write_text(json.dumps(results, indent=2) + "\n")
            print(name, json.dumps(row["broker"]), json.dumps(row["latency"]), flush=True)
        finally:
            tmp_homes.remove_home(home)
    text = json.dumps(results, indent=2)
    if args.out:
        args.out.write_text(text + "\n")
    else:
        print(text)


if __name__ == "__main__":
    main()
