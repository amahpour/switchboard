"""An agent's colour and letters: schema 74 (DESIGN.md §29.12, #1281).

Revision schema_74, after schema_73. ``memberships.look`` is the tile an admin gave an agent in a room, as
``<colour>:<letters>``, NULL for none and for every row there is. The CHECK holds the shape only, as
``call_voice``'s does, so another colour is never a migration. The column lands at the end of its table,
where the declaration has it too.

``set_version`` runs last: it moves the version an older switchboard checks, so that release refuses this
database (tests/unit/test_schema.py).
"""

from __future__ import annotations

from alembic import op

from switchboard.schema_revisions import set_version

revision = "schema_74"
down_revision = "schema_73"
branch_labels = None
depends_on = None

SQLITE = (
    "ALTER TABLE memberships ADD COLUMN look TEXT CHECK(look IS NULL OR (instr(look, ':') BETWEEN 2 AND 17"
    " AND substr(look, 1, instr(look, ':') - 1) NOT GLOB '*[^a-z]*'"
    " AND length(substr(look, instr(look, ':') + 1)) BETWEEN 1 AND 2"
    " AND substr(look, instr(look, ':') + 1) NOT GLOB '*[^A-Z0-9]*'))"
)
POSTGRES = (
    "ALTER TABLE memberships ADD COLUMN IF NOT EXISTS look TEXT"
    " CHECK (look IS NULL OR look ~ '^[a-z]{1,16}:[A-Z0-9]{1,2}$')"
)


def upgrade() -> None:
    bind = op.get_bind()
    bind.exec_driver_sql(POSTGRES if bind.dialect.name == "postgresql" else SQLITE)
    set_version(74)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
