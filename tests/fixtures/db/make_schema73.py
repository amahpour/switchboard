"""Write ``schema73_v1_40_2.sql``: a schema-73 database made by switchboard 1.40.2, dumped as SQL.

Schema 74 (#1281, DESIGN.md §29.12) only adds ``memberships.look``; ``tests/unit/test_agent_look_schema.py``
tests it on this dump. The rows come from 1.40.2's own store: two agents in one room (``claude-1`` and a
``codex-1`` that left), bob as a person, and a chat line from alice and one from each agent. No broker, no
processes, a fixed clock, made-up ids and keys, nobody's data. The name does not start with ``v``: the
``v*.sql`` dumps are homes from before the baseline (65), and this one is after it.

It must run against the 1.40.2 code (schema version 73), not this checkout's:

    git worktree add --detach <tmp>/sb-1402 v1.40.2
    cd <tmp>/sb-1402 && uv sync
    uv run python <this repo>/tests/fixtures/db/make_schema73.py \\
        <this repo>/tests/fixtures/db/schema73_v1_40_2.sql

It imports only the installed ``switchboard`` package, never this repo's tests.
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
from pathlib import Path

from switchboard import db
from switchboard.store import Store

T0 = 1_790_000_000.0


class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def now(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.t

    def advance(self, s: float) -> float:
        self.t += s
        return self.t


def h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def main(out: Path) -> None:
    if db.SCHEMA_VERSION != 73:
        raise SystemExit(f"run this against switchboard 1.40.2 (schema 73), not schema {db.SCHEMA_VERSION}")
    with tempfile.TemporaryDirectory() as td:
        con = db.open_db(Path(td) / "switchboard.db")
        clock = Clock(T0)
        store = Store(con, clock)  # type: ignore[arg-type]
        room = store.create_room("#build", "alice", 60, 15)
        store.person_add("bob", b"\x01" * 16, h("one-time"), 3600.0)
        clock.advance(1.0)
        members = []
        for i, harness in enumerate(("claude", "codex")):
            thread = f"00000000-0000-4000-8000-00000000{i:04x}"
            p = store.upsert_participant(
                harness,
                f"{harness}@laptop:{thread}",
                host="laptop",
                status="idle",
                status_at=clock.now(),
                status_src="hook",
                tier=f"{harness}:https",
                session_id=thread,
            )
            members.append(store.create_membership(room.id, p.id, f"{harness}-1", h(f"code-{harness}")))
            clock.advance(0.5)
        store.insert_message(room.id, sender_name="alice", sender_kind="human", via="web", text="hello")
        for m, harness in zip(members, ("claude", "codex"), strict=True):
            clock.advance(1.0)
            store.insert_message(
                room.id,
                sender_name=f"{harness}-1",
                sender_kind="agent",
                via="mcp",
                text="all green",
                sender_membership_id=m.id,
                sender_harness=harness,
                sender_host="laptop",
            )
        store.end_membership(members[1].id, "left")
        con.commit()
        # see make_v1_14_0.py: the FTS5 table's own rows are left out, its shadow tables hold the index
        lines = (s for s in con.iterdump() if not s.startswith('INSERT INTO "messages_fts" '))
        out.write_text("\n".join(lines) + "\n")
        con.close()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
