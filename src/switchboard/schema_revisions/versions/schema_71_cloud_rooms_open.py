"""Cloud agents may join every room: schema 71 (DESIGN.md §49.16, #1077).

Revision schema_71, after schema_70. A room admits a cloud agent unless a person turned it off, so every
room that is off now is opened: ``rooms.cloud_agents`` was shipped two days earlier (schema 67, #1054) with 0
as its default, so a room that is 0 is off by that default and not by a person's choice. New rooms are
created with 1 by the store's insert; the column's own default stays 0 (SQLite cannot change one without
copying the table, which every other table refers to). The same one ``UPDATE`` runs on both engines. The
admin's switch is untouched, so nothing reaches a room until it is on.

``set_version`` runs last: it moves the version an older switchboard checks, so that release refuses this
database (tests/unit/test_schema.py).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from switchboard.schema_revisions import set_version

revision = "schema_71"
down_revision = "schema_70"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.get_bind().execute(sa.text("UPDATE rooms SET cloud_agents=1 WHERE cloud_agents<>1"))
    set_version(71)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
