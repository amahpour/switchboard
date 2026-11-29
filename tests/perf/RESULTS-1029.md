# #1029 spike: the event loop's stall on a Postgres store

Measured on the Postgres branch of #1047 (the whole store on both engines). Nothing in `src/` changed: the
harness starts a Postgres broker through a bypass local to its own child process. The raw numbers are in
[`results-1029.json`](results-1029.json); the harness is [`loop_stall.py`](loop_stall.py), the round-trip
microbenchmark [`pg_roundtrips.py`](pg_roundtrips.py), the delay [`delay_proxy.py`](delay_proxy.py).

## Setup

- One 4-core VM, Python 3.13, PostgreSQL 16 on the same machine. The broker (`conftest.InProcBroker`) runs
  in a child process of its own; the load (`tests/fakes/fake_agent.py` over `/mcp`), Postgres and the
  delay proxy each run in their own processes and share the 4 cores.
- Load: 3 rooms. In each, 2 listeners in `wait()` (on a wake: `read`, then `say`), and 1 worker that
  says and then reads (20 messages) every 100 ms. The person posts in each room once a second
  (`human.say`). Delivery throttles off. 20 s measured window.
- Loop lag: a ticker task on the broker's loop sleeps 10 ms over and over; a late wakeup is a stall.
- "Loop in store": the share of wall time the loop spent inside `Store` methods (outermost call).
- Added latency: `tc netem` is not available in this kernel (no qdisc), so a TCP proxy adds a fixed delay
  each way. Its own cost is visible: through the proxy at +0 ms, `SELECT 1` takes 0.20 ms against 0.11 ms
  direct. The rows say the measured `SELECT 1` round trip: "+1 ms" is 1.8 ms, "+5 ms" is 6.1 ms.
- `:ac`: the same, with a lone statement sent in autocommit (one round trip) instead of
  `BEGIN`, the statement, `COMMIT` (a `PostgresStatements` subclass in the harness; `tx()` unchanged).

## Under load

| scenario | `SELECT 1` RTT ms | loop lag p50 / p99 / max ms | loop in store | say p50 / p99 ms (done in 20 s) | read p50 / p99 ms | wake p50 / p99 ms | person post p50 ms |
|---|---|---|---|---|---|---|---|
| SQLite | - | 0.4 / 11.9 / 123 | 13% | 21 / 69 (591) | 13 / 33 | 11 / 46 | 8 |
| Postgres, local | 0.14 | 35 / 163 / 223 | 87% | 223 / 373 (168) | 110 / 265 | 186 / 334 | 120 |
| Postgres, local, `:ac` | 0.11 | 34 / 171 / 210 | 85% | 192 / 398 (178) | 137 / 351 | 151 / 276 | 101 |
| proxy +0 ms | 0.20 | 113 / 477 / 487 | 95% | 722 / 959 (42) | 713 / 962 | 610 / 1139 | 304 |
| proxy +1 ms | 1.84 | 619 / 2124 / 2124 | 99% | 5165 / 5311 (9) | 3195 / 4450 | 2835 / 3853 | 1607 |
| proxy +1 ms, `:ac` | 1.82 | 364 / 1152 / 1152 | 98% | 2686 / 2853 (15) | 1735 / 2172 | 1572 / 1833 | 670 |
| proxy +5 ms | 6.09 | 1136 / 7608 / 7608 | 100% | 12388 / 12389 (3) | 16625 / 16626 | 12367 / 12514 | 4101 |
| proxy +5 ms, `:ac` | 6.04 | 1017 / 3435 / 3435 | 99% | 5645 / 8006 (6) | 6458 / 6903 | 4795 / 5769 | 2100 |

The offered load is about 30 says, 30 reads and 3 posts a second. SQLite serves all of it with the loop
13% in the store. Postgres on the same machine serves 28% of the says, with the loop 87% in the store;
from a 1.8 ms round trip on, the broker is saturated (98-100%) and serves under 1 say a second.

## Statements per operation

Each operation alone in a quiet broker, the median of 9. The SQLite and local Postgres windows are the
tight ones; in the slow scenarios the 50 ms settle after an operation also catches the engine's
background tick, so their counts run higher (they are in the JSON). Postgres "transactions" counts
SQLAlchemy's `begin`, one per lone statement; each is a `BEGIN` and a `COMMIT` round trip.

| operation | SQLite statements (explicit tx) | Postgres statements (tx) | store calls | store time: SQLite / PG local / +1.8 ms / +1.8 ms `:ac` / +6 ms |
|---|---|---|---|---|
| agent `say` (nobody waiting) | 107 (12) | 106 (86) | 78-81 | 3.2 / 45 / 746 / 359 / 2509 ms |
| agent `read` (20 messages) | 15 (0) | 15 (15) | 15 | 0.8 / 9.5 / 100 / 56 / 293 ms |
| person post (nobody waiting) | 63 (5) | 63-82 (56-75) | 51-70 | 1.8 / 39 / 376 / 158 / 1083 ms |
| person post waking 2 `wait()`s | 128 (20) | 127-148 (96-117) | 83-103 | 3.0 / 71 / 780 / 395 / 2622 ms |
| idle, per second, 6 waits open | 21 (1.3) | 21 (21) | 20 | 1.0 / 13 / 127 / 53 / 268 ms |

A `wait()` wake costs about 32 statements a waiter on top of the post. Four lookups are about half of a
say's store calls: `room_by_id` 14, `get_membership` 9, `get_participant` 8, `open_meeting` 7, of 81.
The engine's tick alone keeps 13% of the loop busy at a 1.8 ms round trip, and 27% at 6 ms, with nobody
talking.

## One statement, by how it is sent (`pg_roundtrips.py`, p50 ms)

| | direct | +0 ms proxy | +1 ms proxy | +5 ms proxy |
|---|---|---|---|---|
| `PostgresStatements.one`, alone (BEGIN, stmt, COMMIT) | 0.24 | 0.53 | 5.32 | 18.0 |
| the same, 10 in one `tx()`, per statement | 0.13 | 0.53 | 2.25 | 7.4 |
| SQLAlchemy, autocommit | 0.11 | 0.38 | 1.87 | 6.1 |
| psycopg alone, autocommit | 0.07 | 0.21 | 1.71 | 5.9 |

A lone statement is three round trips today. Locally the cost per statement is mostly CPU in the
driver and SQLAlchemy (0.24 ms against SQLite's 0.03 ms); across a network it is the round trips.

## Options

**(a) Keep sync calls, accept the stall, for a database near the broker.** No work. But "near" isn't
enough: on the same machine (0.14 ms) the loop is 87% in the store under a modest load, lag p99 163 ms,
say p50 10x SQLite's. At a 1.8 ms round trip a say holds the loop for 0.75 s. Only viable for a lightly
used broker beside its database.

**(b) The core (service, engine, store) on one dedicated thread, requests handed to it.** Keeps the loop
responsive (HTTP, WebSockets, the hub) and keeps the engine synchronous and its tests. It costs a hop at
every entry (MCP tools, hooks, REST, RPC, the runner's tick, timers) and a hop back for every fan-out,
which is a large mechanical change. It does not add capacity: the core thread does the same serial
round trips, so at 1.8 ms it still serves about 1.3 says a second, and every request queues behind it.

**(c) An async store API, with awaits at every call site.** About 400 store methods and every caller,
the synchronous engine included, lose their synchronous shape. Each await is a point where another
request can change a row between a read and the write that depends on it, which the design rules out
today, so each one needs a transaction or a lock. Each request still runs 100+ sequential statements,
so at 1.8 ms a say still takes ~0.2-0.7 s; only concurrency across requests improves, with a pool. The
highest cost and risk for a partial gain.

**(d) Cut the round trips per operation, then decide on (b).** The stall is round trips times
statements, and the statements are what can be cut:

1. A lone statement in autocommit: one round trip instead of three. Measured above: a say's store time
   at 1.8 ms falls from 746 to 359 ms, a post's from 376 to 158 ms. A small change in
   `store_engine.PostgresStatements`, no change at any call site.
2. A cache in the store of the rows read again and again within a request and between them (rooms,
   memberships, participants, the open meeting): about half of a say's calls. Written through by the
   store's own writes, which see every change while one broker process owns the database. A later
   scale-out to more processes needs `LISTEN`/`NOTIFY` invalidation or no cache.
3. The repeated per-request reads (`pending_items`, `refill_budget`, `inflight_offer`) read once a
   request, and a request's writes in one transaction.
4. A statement budget per operation as a guard: an integration test counts statements for say, read,
   post and wake (as this harness does), and only lowers.

Target: about 15 round trips a say and 5 a read. At 1 ms that is ~15 ms of loop a say, close to
today's SQLite p50 path.

## Recommendation

(d), keeping the synchronous design. Drop the worker pool from #1029: it can't help synchronous
callers, and the numbers show the cost is the count of round trips, not where they run. Land
autocommit first (measured 2x), then the cache and the per-request reads, re-measuring with this harness
after each. Document Postgres as for a database on the same host or in the same zone (well under 1 ms)
until the say budget is met. Revisit (b) only if the loop's lag at the target RTT is still over budget
after (d); (c) is not worth its cost.

## Caveats

- One shared 4-core VM: the load, Postgres and the proxy compete with the broker for CPU, which raises
  every Postgres row a little. The comparisons between rows hold; the absolute numbers are this machine's.
- The proxy adds about 0.1 ms and some jitter a round trip; the rows give the measured `SELECT 1` time.
- The few service paths that still open `db.tx` on SQLite's connection (join, rename, close) stay on SQLite
  in the harness; none is on the paths measured.
