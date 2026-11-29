"""Rows written straight through ``Store.sql``, for the store tests of an area ported to Postgres (#1018)
that need rows another area writes: an agent's participant and membership, a batch, a membership that
ended. Each helper is the INSERT or UPDATE its store method makes, without that method's checks, so a
test of reviews, usage or the report runs on both engines by itself (``store_on``)."""

from __future__ import annotations

from sqlalchemy import text

from switchboard.models import session_key
from switchboard.store import Store

_PARTICIPANT = text(
    "INSERT INTO participants(harness, session_key, created_at, last_seen, host)"
    " VALUES(:harness, :key, :now, :now, :host) RETURNING id"
)
_PARTICIPANT_OF = text("SELECT id FROM participants WHERE harness=:harness AND session_key=:key")
_MEMBERSHIP = text(
    "INSERT INTO memberships(room_id, participant_id, screen_name, joined_at, join_msg_id)"
    " VALUES(:room, :participant, :name, :now,"
    " (SELECT COALESCE(MAX(id), 0) FROM messages WHERE room_id=:room)) RETURNING id"
)
_BATCH = text(
    "INSERT INTO batches(membership_id, path, kind, created_at, budget_counted)"
    " VALUES(:membership, :path, :kind, :now, :counted) RETURNING id"
)
_LEAVE = text("UPDATE memberships SET left_at=:now, left_reason=:reason WHERE id=:id")
_DELIVERIES = text(
    "SELECT message_id, state FROM deliveries WHERE membership_id=:membership ORDER BY message_id"
)


def member(store: Store, room_id: int, name: str, harness: str = "claude", host: str = "") -> int:
    """An agent ``name`` in the room: its session's participant and an open membership. Its id."""
    now = store.clock.now()
    key = session_key(harness, host, name)
    with store.sql.tx():
        # one participant a session, as upsert_participant keeps it: the same name in two rooms is one session
        found = store.sql.one(_PARTICIPANT_OF, {"harness": harness, "key": key})
        pid = (
            found[0]
            if found
            else store.sql.all(_PARTICIPANT, {"harness": harness, "key": key, "now": now, "host": host})[0][0]
        )
        return int(
            store.sql.all(_MEMBERSHIP, {"room": room_id, "participant": pid, "name": name, "now": now})[0][0]
        )


def batch(
    store: Store, membership_id: int, *, kind: str = "wake", path: str = "wait", counted: bool = True
) -> int:
    """A batch of that kind made now (no items: usage and the report count batches, not what they held)."""
    with store.sql.tx():
        return int(
            store.sql.all(
                _BATCH,
                {
                    "membership": membership_id,
                    "path": path,
                    "kind": kind,
                    "now": store.clock.now(),
                    "counted": int(counted),
                },
            )[0][0]
        )


def leave(store: Store, membership_id: int, reason: str = "leave") -> None:
    with store.sql.tx():
        store.sql.run(_LEAVE, {"now": store.clock.now(), "reason": reason, "id": membership_id})


def deliveries(store: Store, membership_id: int) -> dict[int, str]:
    """A membership's deliveries, message id to state."""
    return {int(r[0]): str(r[1]) for r in store.sql.all(_DELIVERIES, {"membership": membership_id})}
