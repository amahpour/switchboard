"""A cloud token's named agents: schema 70 (DESIGN.md §49.16, §49.17, #1064).

Revision schema_70, after schema_69. One cloud token was one agent, whose session key ended ``:token-<id>``;
now a token may be several agents, each its token and the name it joins with (``:token-<id>:<name>``), and a
routine wake belongs to the agent, not the token.

- **Participants.** A cloud session whose key is the token's alone gets the name it is in a room as: its
  newest membership that is still in a room, else its newest one. Its memberships, unread places and settings
  stay its own, so it is the same agent under its name. One that never joined a room has no name, and is left
  as it is: nothing finds it again, as nothing would find a session that ended.
- **``routine_wakes``** gains ``name``, its key ``(token_id, name)``. A wake there moves to its token's one
  agent; one whose token never had an agent in a room had nothing to wake, and goes (its person saves it again
  on the agent). The table is small (one row a token), so its rows are read, the table made again from its one
  declaration (``schema.ROUTINE_WAKES``) and the rows put back, on both engines. A database whose table
  already has ``name`` (a fresh one: schema 69, or Postgres's baseline, made it from today's declaration) is
  left as it is.

``set_version`` runs last: it moves the version an older switchboard checks, so that release refuses this
database (tests/unit/test_schema.py).
"""

from __future__ import annotations

import re
from typing import Any

import sqlalchemy as sa
from alembic import op

from switchboard import schema
from switchboard.schema_revisions import set_version

revision = "schema_70"
down_revision = "schema_69"
branch_labels = None
depends_on = None

# a key of schema 69's: a cloud token's one session, its host and its token's id
OLD_KEY_RE = re.compile(r"cloud@[^:]{1,253}:token-[1-9][0-9]{0,17}")
NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,23}")


def _names(bind: sa.Connection) -> dict[str, str]:
    """Each old cloud session key, and the name its agent goes by now."""
    rows = bind.execute(
        sa.text(
            "SELECT p.session_key AS k, m.screen_name AS name, m.left_at AS left_at, m.id AS mid"
            " FROM participants p JOIN memberships m ON m.participant_id=p.id WHERE p.harness='cloud'"
        )
    ).all()
    best: dict[str, tuple[bool, int, str]] = {}
    for key, name, left_at, mid in rows:
        if not OLD_KEY_RE.fullmatch(str(key)):
            continue
        name = str(name).lower()
        if not NAME_RE.fullmatch(name):
            continue
        rank = (left_at is None, int(mid), name)  # in a room now, then the newest
        if key not in best or rank > best[key]:
            best[key] = rank
    return {k: v[2] for k, v in best.items()}


def _participants(bind: sa.Connection, names: dict[str, str]) -> None:
    for key, name in sorted(names.items()):
        bind.execute(
            sa.text("UPDATE participants SET session_key=:new WHERE harness='cloud' AND session_key=:old"),
            {"new": f"{key}:{name}", "old": key},
        )


def _wakes(bind: sa.Connection, names: dict[str, str]) -> None:
    columns = {c["name"] for c in sa.inspect(bind).get_columns("routine_wakes")}
    if "name" in columns:
        return
    rows = [
        dict(r._mapping)
        for r in bind.execute(
            sa.text(
                "SELECT w.*, t.device AS device FROM routine_wakes w JOIN agent_tokens t ON t.id=w.token_id"
            )
        ).all()
    ]
    bind.execute(sa.text("DROP TABLE routine_wakes"))
    schema.ROUTINE_WAKES.create(bind)
    keep: list[dict[str, Any]] = []
    for row in rows:
        name = names.get(f"cloud@{row.pop('device')}:token-{int(row['token_id'])}")
        if name is not None:
            keep.append({**row, "name": name})
    if keep:
        bind.execute(schema.ROUTINE_WAKES.insert(), keep)


def upgrade() -> None:
    bind = op.get_bind()
    names = _names(bind)
    _participants(bind, names)
    _wakes(bind, names)
    set_version(70)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
