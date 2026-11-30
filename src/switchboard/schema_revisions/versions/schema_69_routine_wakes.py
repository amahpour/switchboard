"""A cloud agent's routine wake: schema 69 (DESIGN.md §49.17, #1060).

Revision schema_69, after schema_68. One new table, empty: ``routine_wakes``, a row a cloud agent's token
whose person gave it a Claude routine to fire (the routine's id, its token, and how the last fire went).
Nothing changes for a home until a person saves one.

The table is created from its one declaration (``schema.ROUTINE_WAKES``) on both engines, only where it is not
there yet, so a Postgres database whose baseline already made it is left as it is. ``set_version`` runs last:
it moves the version an older switchboard checks, so that release refuses this database
(tests/unit/test_schema.py).
"""

from __future__ import annotations

from alembic import op

from switchboard import schema
from switchboard.schema_revisions import set_version

revision = "schema_69"
down_revision = "schema_68"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema.ROUTINE_WAKES.create(op.get_bind(), checkfirst=True)
    set_version(69)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
