"""Cloud agents: schema 67 (DESIGN.md §49.16, #1054).

Revision schema_67, after schema_66. Nothing changes for a home until a person turns something on:

- ``rooms.cloud_agents``: whether a cloud agent may join the room (a person's room setting), 0 for every room;
- ``agent_tokens.cloud``: whether the token is a cloud agent's (chosen when it is made, never changed), 0 for
  every token there;
- ``participants.harness``'s CHECK gains ``cloud``, a cloud agent's sessions. No row is touched.

On SQLite each column is one ``ALTER TABLE ... ADD COLUMN`` with its CHECK, as ``db.py``'s steps added the
room's other flags: a table copy of ``rooms`` would have to drop a table every other table refers to. The
CHECK is the schema-text edit ``db.py`` made for Grok Build (v60 -> v61): the whole list replaced in
``participants``' text alone, checked to be there afterwards (or the revision fails and rolls back), and the
schema cookie moved; the revision runner checks integrity before the commit. On Postgres the baseline creates
the tables from today's ``schema.METADATA``, which already has all three, so a database an older baseline
made gets the columns (``IF NOT EXISTS``) and the CHECK replaced only where it lacks ``cloud``.
``set_version`` must run last: it moves the version an older switchboard checks, so that release refuses
this database (tests/unit/test_schema.py).
"""

from __future__ import annotations

from alembic import op

from switchboard import db
from switchboard.schema_revisions import set_version

revision = "schema_67"
down_revision = "schema_66"
branch_labels = None
depends_on = None

OLD = "'claude','codex','cursor','devin','opencode','grok','test','unknown'"
NEW = "'claude','codex','cursor','devin','opencode','grok','cloud','test','unknown'"

SQLITE_COLUMNS = (
    "ALTER TABLE rooms ADD COLUMN cloud_agents INTEGER NOT NULL DEFAULT 0 CHECK(cloud_agents IN (0, 1))",
    "ALTER TABLE agent_tokens ADD COLUMN cloud INTEGER NOT NULL DEFAULT 0 CHECK(cloud IN (0, 1))",
)
POSTGRES_COLUMNS = (
    "ALTER TABLE rooms ADD COLUMN IF NOT EXISTS cloud_agents BIGINT NOT NULL DEFAULT 0"
    " CHECK (cloud_agents IN (0, 1))",
    "ALTER TABLE agent_tokens ADD COLUMN IF NOT EXISTS cloud BIGINT NOT NULL DEFAULT 0"
    " CHECK (cloud IN (0, 1))",
)


def _sqlite(bind: object) -> None:
    run = bind.exec_driver_sql  # type: ignore[attr-defined]
    for stmt in SQLITE_COLUMNS:
        run(stmt)
    cookie = int(run("PRAGMA schema_version").scalar())
    run("PRAGMA writable_schema=ON")
    try:
        run(
            "UPDATE sqlite_master SET sql=replace(sql, ?, ?) WHERE type='table' AND name='participants'",
            (OLD, NEW),
        )
        text = run("SELECT sql FROM sqlite_master WHERE type='table' AND name='participants'").scalar()
        if not isinstance(text, str) or NEW not in text:
            raise db.SchemaError("schema edit of participants did not add the cloud harness")
        run(f"PRAGMA schema_version={cookie + 1}")
    finally:
        run("PRAGMA writable_schema=RESET")


def _postgres(bind: object) -> None:
    run = bind.exec_driver_sql  # type: ignore[attr-defined]
    for stmt in POSTGRES_COLUMNS:
        run(stmt)
    rows = run(
        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conrelid = 'participants'::regclass AND contype = 'c'"
    ).all()
    harness = [(name, text) for name, text in rows if "harness" in text]
    if len(harness) != 1:
        raise db.SchemaError(f"participants has {len(harness)} CHECKs on harness, not one")
    name, text = harness[0]
    if "'cloud'" not in text:
        run(f'ALTER TABLE participants DROP CONSTRAINT "{name}"')
        run(f'ALTER TABLE participants ADD CONSTRAINT "{name}" CHECK (harness IN ({NEW}))')


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        _sqlite(bind)
    else:
        _postgres(bind)
    set_version(67)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
