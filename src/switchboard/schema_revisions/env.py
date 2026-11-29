"""Alembic's environment for switchboard's schema revisions (DESIGN.md §4.2, #1025).

It runs only on the connection ``schema_revisions`` hands it, inside the transaction that module began,
so a revision and the checks around it commit or roll back together. There is no offline (``--sql``) mode:
a revision runs against a database, after its backup.
"""

from __future__ import annotations

from alembic import context

from switchboard import schema

connection = context.config.attributes.get("connection")
if connection is None or context.is_offline_mode():
    raise RuntimeError(
        "switchboard's schema revisions run through switchboard.schema_revisions, on a connection"
        " it opens (DESIGN.md §4.2)"
    )
context.configure(
    connection=connection,
    target_metadata=schema.METADATA,
    transactional_ddl=True,  # SQLite has it too: a revision is all or nothing on both engines
    render_as_batch=connection.dialect.name == "sqlite",  # SQLite alters most things by a table copy
)
with context.begin_transaction():
    context.run_migrations()
