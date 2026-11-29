"""What one store statement costs on Postgres, by how it is sent (the spike for #1029).

``PostgresStatements`` runs a statement outside ``tx`` as a transaction of its own, so psycopg sends a
``BEGIN``, the statement and a ``COMMIT``: three round trips for one read. This times one ``meta`` read
(``store.META_GET``) four ways, through the real ``PostgresStatements`` and beside it:

- ``store, alone``: ``PostgresStatements.one``, as the broker runs it today;
- ``store, 10 in one tx``: the same read ten times inside one ``tx()``, per statement;
- ``autocommit``: the same ``text()`` on an ``AUTOCOMMIT`` connection, one round trip;
- ``psycopg, autocommit``: psycopg alone, no SQLAlchemy, to show the driver's floor.

    SWITCHBOARD_TEST_POSTGRES_URL=postgresql+psycopg://... uv run python tests/perf/pg_roundtrips.py \\
        --rtt-ms 0 1 5
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
for p in (str(HERE.parents[1]), str(HERE.parent), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

from loop_stall import POSTGRES_URL_ENV, delay_proxy, summary_ms  # noqa: E402


def timed(fn: Any, n: int, per: int = 1) -> dict[str, float]:
    fn()
    times = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        times.append((time.perf_counter() - t) / per)
    return summary_ms(times)


def measure(url: str, n: int) -> dict[str, Any]:
    import psycopg
    import sqlalchemy as sa

    from switchboard import store_engine
    from switchboard.store import META_GET

    store_url = store_engine.resolve(url, "unused.db")
    engine = store_engine.postgres_engine(store_url)
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)"))
    out: dict[str, Any] = {}
    sql = store_engine.PostgresStatements(engine)
    try:
        out["store, alone"] = timed(lambda: sql.one(META_GET, {"key": "k"}), n)

        def ten() -> None:
            with sql.tx():
                for _ in range(10):
                    sql.one(META_GET, {"key": "k"})

        out["store, 10 in one tx"] = timed(ten, max(1, n // 10), per=10)
    finally:
        sql.close()
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        out["autocommit"] = timed(lambda: c.execute(META_GET, {"key": "k"}).fetchall(), n)
    engine.dispose()
    raw = sa.engine.make_url(url).set(drivername="postgresql")
    with psycopg.connect(raw.render_as_string(hide_password=False), autocommit=True) as pc:
        out["psycopg, autocommit"] = timed(
            lambda: pc.execute("SELECT value FROM meta WHERE key=%s", ("k",)).fetchall(), n
        )
    return out


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--rtt-ms", nargs="+", type=float, default=[0, 1, 5])
    parser.add_argument("-n", type=int, default=300)
    parser.add_argument("--direct", action="store_true", help="also measure without the proxy")
    args = parser.parse_args()
    base = os.environ.get(POSTGRES_URL_ENV, "")
    if not base:
        raise SystemExit(f"{POSTGRES_URL_ENV} is not set")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"}
    rows: dict[str, Any] = {}
    if args.direct:
        with nullcontext(base) as url:
            rows["direct"] = measure(url, args.n)
    for rtt in args.rtt_ms:
        with delay_proxy(base, rtt, env) as url:
            rows[f"+{rtt:g}ms"] = measure(url, args.n)
    print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
