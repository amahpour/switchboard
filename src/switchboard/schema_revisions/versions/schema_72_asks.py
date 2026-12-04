"""An agent's ask: schema 72 (DESIGN.md §65).

Revision schema_72, after schema_71. One new table, empty: ``asks``, a row for each message an agent posted
with answers its person can click (``say`` with ``options``), open until its owner answers it or the agent
leaves. Nothing changes for a home until an agent asks.

The table and its index are created from their one declaration (``schema.ASKS``) on both engines, only
where they are not there yet. ``set_version`` runs last: it moves the version an older switchboard checks,
so that release refuses this database (tests/unit/test_schema.py).
"""

from __future__ import annotations

from alembic import op

from switchboard import schema
from switchboard.schema_revisions import set_version

revision = "schema_72"
down_revision = "schema_71"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema.ASKS.create(op.get_bind(), checkfirst=True)
    set_version(72)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
