"""Connector sign-in: schema 68 (DESIGN.md §49.10, §49.16, #1055).

Revision schema_68, after schema_67. One nullable column, NULL for every token there:

- ``agent_tokens.signed_in_from``: for a cloud agent's token made by a browser sign-in that answered to an
  ``https`` address an admin allows, that address's host, which Settings lists as where it was signed in from.

On SQLite it is one ``ALTER TABLE ... ADD COLUMN`` with its CHECK. On Postgres the baseline creates the tables
from today's ``schema.METADATA``, which already has it, so a database an older baseline made gets the column
with ``IF NOT EXISTS``. ``set_version`` runs last: it moves the version an older switchboard checks, so that
release refuses this database (tests/unit/test_schema.py).
"""

from __future__ import annotations

from alembic import op

from switchboard.schema_revisions import set_version

revision = "schema_68"
down_revision = "schema_67"
branch_labels = None
depends_on = None

SQLITE_COLUMN = (
    "ALTER TABLE agent_tokens ADD COLUMN signed_in_from TEXT"
    " CHECK(signed_in_from IS NULL OR length(signed_in_from) BETWEEN 1 AND 200)"
)
POSTGRES_COLUMN = (
    "ALTER TABLE agent_tokens ADD COLUMN IF NOT EXISTS signed_in_from TEXT"
    " CHECK (signed_in_from IS NULL OR length(signed_in_from) BETWEEN 1 AND 200)"
)


def upgrade() -> None:
    bind = op.get_bind()
    bind.exec_driver_sql(SQLITE_COLUMN if bind.dialect.name == "sqlite" else POSTGRES_COLUMN)
    set_version(68)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
