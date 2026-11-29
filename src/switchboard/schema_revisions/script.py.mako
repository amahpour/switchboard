"""${message}: schema ${up_revision.removeprefix("schema_")} (DESIGN.md §4.2; say which section it serves)

Revision ${up_revision}, after ${down_revision | comma,n}. ``set_version`` must run last: it moves the
version an older switchboard checks, so that release refuses this database (tests/unit/test_schema.py).
"""

from __future__ import annotations

from alembic import op

from switchboard.schema_revisions import set_version

revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = None
depends_on = None


def upgrade() -> None:
    # one change for both engines; where SQLite must differ: if op.get_bind().dialect.name == "sqlite"
    ${upgrades if upgrades else "raise NotImplementedError('write the change, for both engines')"}
    set_version(${up_revision.removeprefix("schema_")})


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
