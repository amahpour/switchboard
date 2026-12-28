"""A person's choice about replies read aloud: schema 73 (DESIGN.md §65, #1259).

Revision schema_73, after schema_72. After a person sends a message they spoke (the Talk button), the reply is
read aloud by their browser's voice, unless they turned that off. ``preferences.read_aloud`` keeps the choice
with their other ones: 1, on, for every row there is, so a person who never opened Settings is the same as one
who has. The column lands at the end of its table, where the declaration has it too.

``set_version`` runs last: it moves the version an older switchboard checks, so that release refuses this
database (tests/unit/test_schema.py).
"""

from __future__ import annotations

from alembic import op

from switchboard.schema_revisions import set_version

revision = "schema_73"
down_revision = "schema_72"
branch_labels = None
depends_on = None

SQLITE = (
    "ALTER TABLE preferences ADD COLUMN read_aloud INTEGER NOT NULL DEFAULT 1 CHECK(read_aloud IN (0, 1))"
)
POSTGRES = (
    "ALTER TABLE preferences ADD COLUMN IF NOT EXISTS read_aloud BIGINT NOT NULL DEFAULT 1"
    " CHECK (read_aloud IN (0, 1))"
)


def upgrade() -> None:
    bind = op.get_bind()
    bind.exec_driver_sql(POSTGRES if bind.dialect.name == "postgresql" else SQLITE)
    set_version(73)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
