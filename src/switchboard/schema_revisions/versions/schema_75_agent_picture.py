"""An agent's own picture: schema 75 (DESIGN.md §29.12, #1281).

Revision schema_75, after schema_74. ``memberships.picture`` is the id of the picture an admin gave an agent,
32 lower-case hex, NULL for none and for every row there is; the column lands at the end of its table, where
the declaration has it too. ``agent_pictures`` is a new table for the files, empty, created from its one
declaration (``schema.AGENT_PICTURES``) on both engines only where it is not there yet.

``set_version`` runs last: it moves the version an older switchboard checks, so that release refuses this
database (tests/unit/test_schema.py).
"""

from __future__ import annotations

from alembic import op

from switchboard import schema
from switchboard.schema_revisions import set_version

revision = "schema_75"
down_revision = "schema_74"
branch_labels = None
depends_on = None

SQLITE = (
    "ALTER TABLE memberships ADD COLUMN picture TEXT"
    " CHECK(picture IS NULL OR (length(picture) = 32 AND picture NOT GLOB '*[^0-9a-f]*'))"
)
POSTGRES = (
    "ALTER TABLE memberships ADD COLUMN IF NOT EXISTS picture TEXT"
    " CHECK (picture IS NULL OR picture ~ '^[0-9a-f]{32}$')"
)


def upgrade() -> None:
    bind = op.get_bind()
    bind.exec_driver_sql(POSTGRES if bind.dialect.name == "postgresql" else SQLITE)
    schema.AGENT_PICTURES.create(bind, checkfirst=True)
    set_version(75)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
