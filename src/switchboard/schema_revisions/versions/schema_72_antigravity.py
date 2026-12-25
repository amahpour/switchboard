"""Antigravity CLI as a harness: schema 72 (DESIGN.md §49.20, #1246).

Revision schema_72, after schema_71. Only ``participants.harness``'s CHECK gains ``antigravity``, the
seventh harness over HTTPS; no row is touched. It is written as schema 67 added ``cloud``: on SQLite the
schema-text edit ``db.py`` made for Grok Build (v60 -> v61), the whole list replaced in ``participants``'
text alone, checked to be there afterwards (or the revision fails and rolls back), and the schema cookie
moved; on Postgres, whose baseline creates the tables from today's ``schema.METADATA``, the CHECK is
replaced only where it lacks ``antigravity``. ``set_version`` runs last: it moves the version an older
switchboard checks, so that release refuses this database (tests/unit/test_schema.py).
"""

from __future__ import annotations

from alembic import op

from switchboard import db
from switchboard.schema_revisions import set_version

revision = "schema_72"
down_revision = "schema_71"
branch_labels = None
depends_on = None

OLD = "'claude','codex','cursor','devin','opencode','grok','cloud','test','unknown'"
NEW = "'claude','codex','cursor','devin','opencode','grok','antigravity','cloud','test','unknown'"


def _sqlite(bind: object) -> None:
    run = bind.exec_driver_sql  # type: ignore[attr-defined]
    cookie = int(run("PRAGMA schema_version").scalar())
    run("PRAGMA writable_schema=ON")
    try:
        run(
            "UPDATE sqlite_master SET sql=replace(sql, ?, ?) WHERE type='table' AND name='participants'",
            (OLD, NEW),
        )
        text = run("SELECT sql FROM sqlite_master WHERE type='table' AND name='participants'").scalar()
        if not isinstance(text, str) or NEW not in text:
            raise db.SchemaError("schema edit of participants did not add the antigravity harness")
        run(f"PRAGMA schema_version={cookie + 1}")
    finally:
        run("PRAGMA writable_schema=RESET")


def _postgres(bind: object) -> None:
    run = bind.exec_driver_sql  # type: ignore[attr-defined]
    rows = run(
        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conrelid = 'participants'::regclass AND contype = 'c'"
    ).all()
    harness = [(name, text) for name, text in rows if "harness" in text]
    if len(harness) != 1:
        raise db.SchemaError(f"participants has {len(harness)} CHECKs on harness, not one")
    name, text = harness[0]
    if "'antigravity'" not in text:
        run(f'ALTER TABLE participants DROP CONSTRAINT "{name}"')
        run(f'ALTER TABLE participants ADD CONSTRAINT "{name}" CHECK (harness IN ({NEW}))')


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        _sqlite(bind)
    else:
        _postgres(bind)
    set_version(72)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
