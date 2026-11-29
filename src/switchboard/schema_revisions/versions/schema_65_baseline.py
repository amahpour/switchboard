"""The baseline: schema 65, the last of db.py's steps (DESIGN.md §4.2, #1025).

On Postgres it creates every table of ``schema.METADATA`` (and the ``nocase`` collation they use first),
and writes the schema version. A SQLite home reaches 65 through db.py and is stamped here, never rebuilt;
run on an empty SQLite database, it makes exactly what db.py makes for a new home.
"""

from __future__ import annotations

from alembic import op

from switchboard import db, schema
from switchboard.schema_revisions import set_version

revision = "schema_65"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        for stmt in db.SCHEMA_STATEMENTS:  # db.py's own schema, the FTS5 search index with it (§58)
            bind.exec_driver_sql(stmt)
    else:
        schema.METADATA.create_all(bind)
    op.execute(schema.META.insert().values(key="schema_version", value="0"))
    set_version(schema.SCHEMA_BASELINE)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
