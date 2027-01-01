"""The schema, declared once as SQLAlchemy MetaData: every table of SQLite's schema 65 (DESIGN.md §4.2,
#1018, #1025).

``METADATA`` is the one declaration of every table, column, type, default, primary key, foreign key,
unique, CHECK and index, in portable types: an integer is ``BIGINT`` on Postgres and SQLite's own
``INTEGER`` (so an ``INTEGER PRIMARY KEY`` stays the rowid), a time is ``DOUBLE PRECISION`` and SQLite's
``REAL``. Where the engines differ it says both: the four CHECKs written with SQLite's ``GLOB`` are a
regular expression on Postgres (``per_engine``), and a name that compares without case (``COLLATE
NOCASE`` on SQLite) uses the ``nocase`` collation the baseline creates on Postgres, an ICU one that
ignores case (``NOCASE_COLLATION``).

SQLite's schema up to 65 is still made by ``db.py``'s statements and migrations, which are its history;
this declaration is held to them table by table (``tests/unit/test_schema.py``). From 65 on, the schema
moves by Alembic revisions for both engines (``schema_revisions``). Some pieces are SQLite's alone and are
not declared here, by name in ``SQLITE_ONLY``: the FTS5 search index (its virtual table, the view it
reads and the triggers that keep it current, §58), and the pragmas ``db.connect`` sets. Postgres has its
own search index, also by name, in ``POSTGRES_ONLY`` (schema 66, §58.7, #1028).
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa

# The schema version this declaration is (db.py's last step): the Alembic baseline (schema_revisions)
SCHEMA_BASELINE = 65

METADATA = sa.MetaData()

# A whole number: SQLite's INTEGER (64 bits, and an INTEGER PRIMARY KEY is the rowid), Postgres's BIGINT
INT: sa.types.TypeEngine[int] = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
# A time or a duration in seconds: SQLite's REAL, Postgres's DOUBLE PRECISION (its REAL is 4 bytes)
REAL: sa.types.TypeEngine[float] = sa.Double().with_variant(sa.REAL(), "sqlite")
TEXT = sa.Text()
BLOB = sa.LargeBinary()
# A name that compares without case: SQLite's NOCASE; on Postgres an ICU collation of that name, made by
# the baseline before the tables (nondeterministic, so equality and a unique index ignore case, as on SQLite)
NOCASE = sa.Text(collation="nocase")
NOCASE_COLLATION = (
    "CREATE COLLATION IF NOT EXISTS nocase"
    " (provider = icu, locale = 'und-u-ks-level2', deterministic = false)"
)

# What SQLite has that this declaration leaves out, by name: the search index (§58) and its shadow tables
SQLITE_ONLY_TABLES = (
    "messages_fts",
    "messages_fts_config",
    "messages_fts_data",
    "messages_fts_docsize",
    "messages_fts_idx",
)
SQLITE_ONLY = {
    "table": SQLITE_ONLY_TABLES,
    "view": ("search_source",),
    "trigger": ("messages_fts_ai", "messages_fts_ad", "messages_fts_au"),
}
# What Postgres has that this declaration leaves out, by name: its search index (schema 66, §58.7), the
# trigger that marks the lines it holds and that trigger's function
POSTGRES_ONLY_TABLES = ("messages_search",)
POSTGRES_ONLY = {
    "table": POSTGRES_ONLY_TABLES,
    "function": ("messages_search_mark",),
    "trigger": ("messages_search_ai", "messages_search_au"),
}
# Alembic's own table, which records the revision a database is at (on both engines)
ALEMBIC_TABLE = "alembic_version"


def check(sqltext: str) -> sa.CheckConstraint:
    """A CHECK both engines run as written."""
    return sa.CheckConstraint(sqltext)


def per_engine(*, sqlite: str, postgresql: str) -> tuple[sa.CheckConstraint, sa.CheckConstraint]:
    """One CHECK, written once for each engine (SQLite's ``GLOB`` is a regular expression on Postgres).
    Each is created only on its own engine, and says which in ``info``."""
    return (
        sa.CheckConstraint(sqlite, info={"dialect": "sqlite"}).ddl_if(dialect="sqlite"),
        sa.CheckConstraint(postgresql, info={"dialect": "postgresql"}).ddl_if(dialect="postgresql"),
    )


def where(sqltext: str) -> dict[str, Any]:
    """A partial index's WHERE, the same on both engines."""
    return {"sqlite_where": sa.text(sqltext), "postgresql_where": sa.text(sqltext)}


def checks_for(table: sa.Table, dialect: str) -> list[sa.CheckConstraint]:
    """The table's CHECKs that ``dialect`` creates (every portable one, and its own of ``per_engine``)."""
    return [
        c
        for c in table.constraints
        if isinstance(c, sa.CheckConstraint) and c.info.get("dialect", dialect) == dialect
    ]


sa.event.listen(METADATA, "before_create", sa.DDL(NOCASE_COLLATION).execute_if(dialect="postgresql"))


META = sa.Table(
    "meta",
    METADATA,
    sa.Column("key", TEXT, primary_key=True),
    sa.Column("value", TEXT, nullable=False),
)

ROOMS = sa.Table(
    "rooms",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("name", TEXT, nullable=False, unique=True),
    sa.Column("created_at", REAL, nullable=False),
    sa.Column("created_by", TEXT, nullable=False),
    sa.Column("paused", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("paused_reason", TEXT),
    sa.Column("budget_per_hour", INT, nullable=False),
    sa.Column("budget_remaining", INT, nullable=False),
    sa.Column("budget_window_start", REAL, nullable=False),
    sa.Column("budget_notice_window", REAL),
    sa.Column("hop_count", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("hop_limit", INT, nullable=False),
    sa.Column("last_msg_at", REAL),
    sa.Column("rules_text", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("rules_version", INT, nullable=False, server_default=sa.text("1")),
    sa.Column("private", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("renamed_from", TEXT, nullable=False, server_default=sa.text("'[]'")),
    sa.Column("call_voice", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("call_listen", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("review_on_link", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("quiet", INT, nullable=False, server_default=sa.text("0")),
    # cloud agents may join (§49.16, schema 67): the store's insert makes a new room 1 (#1077; SQLite can't
    # change a default); a person in the room may turn it off
    sa.Column("cloud_agents", INT, nullable=False, server_default=sa.text("0")),
    check("length(rules_text) <= 2000"),
    check("rules_version >= 1"),
    check("private IN (0, 1)"),
    check("call_voice IN (0, 1)"),
    check("call_listen IN (0, 1)"),
    check("review_on_link IN (0, 1)"),
    check("quiet IN (0, 1)"),
    check("cloud_agents IN (0, 1)"),
)

PARTICIPANTS = sa.Table(
    "participants",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("harness", TEXT, nullable=False),
    sa.Column("session_key", TEXT, nullable=False),
    sa.Column("session_id", TEXT),
    sa.Column("status", TEXT, nullable=False, server_default=sa.text("'starting'")),
    sa.Column("status_at", REAL),
    sa.Column("status_src", TEXT),
    sa.Column("tier", TEXT),
    sa.Column("tier_note", TEXT),
    sa.Column("approval_mode", TEXT, nullable=False, server_default=sa.text("'unknown'")),
    sa.Column("away", TEXT),
    sa.Column("boundary_seq", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("gen", TEXT),
    sa.Column("gen_tainted", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("rearms_in_gen", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("hooks_seen_at", REAL),
    sa.Column("last_say_at", REAL),
    sa.Column("created_at", REAL, nullable=False),
    sa.Column("last_seen", REAL),
    sa.Column("ended_at", REAL),
    sa.Column("host", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("status_line", TEXT),
    sa.Column("status_line_at", REAL),
    sa.UniqueConstraint("harness", "session_key"),
    check(
        "harness IN ('claude','codex','cursor','devin','opencode','grok','antigravity',"
        "'cloud','test','unknown')"
    ),
    check("status IN ('starting','idle','busy','waiting-approval','offline')"),
    check("approval_mode IN ('bypass','prompting','unknown')"),
)

MEMBERSHIPS = sa.Table(
    "memberships",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), nullable=False),
    sa.Column("participant_id", INT, sa.ForeignKey("participants.id"), nullable=False),
    sa.Column("screen_name", NOCASE, nullable=False),
    sa.Column("joined_at", REAL, nullable=False),
    sa.Column("join_msg_id", INT, nullable=False),
    sa.Column("left_at", REAL),
    sa.Column("left_reason", TEXT),
    sa.Column("kicked", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("held", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("held_at", REAL),
    sa.Column("cursor_id", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("peer_batch_boundary", INT, nullable=False, server_default=sa.text("-1")),
    sa.Column("rules_seen", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("join_code_hash", TEXT),
    sa.Column("quiet", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("listen", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("listen_call_id", INT, sa.ForeignKey("meetings.id")),
    sa.Column("listen_wakes", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("call_voice", TEXT),
    sa.Column("look", TEXT),
    sa.Column("picture", TEXT),
    check("rules_seen >= 0"),
    check("quiet IN (0, 1)"),
    check("listen IN (0, 1)"),
    check("listen_wakes >= 0"),
    *per_engine(
        sqlite=(
            "call_voice IS NULL OR (length(call_voice) BETWEEN 1 AND 32 AND call_voice NOT "
            "GLOB '*[^a-z0-9_]*')"
        ),
        postgresql=(
            "call_voice IS NULL OR (length(call_voice) BETWEEN 1 AND 32 AND call_voice !~ '[^a-z0-9_]')"
        ),
    ),
    # a look's shape, not its colour (#1281): <colour>:<one or two of A-Z 0-9>
    *per_engine(
        sqlite=(
            "look IS NULL OR (instr(look, ':') BETWEEN 2 AND 17"
            " AND substr(look, 1, instr(look, ':') - 1) NOT GLOB '*[^a-z]*'"
            " AND length(substr(look, instr(look, ':') + 1)) BETWEEN 1 AND 2"
            " AND substr(look, instr(look, ':') + 1) NOT GLOB '*[^A-Z0-9]*')"
        ),
        postgresql="look IS NULL OR look ~ '^[a-z]{1,16}:[A-Z0-9]{1,2}$'",
    ),
    # a picture's id (#1281, schema 75): 32 lower-case hex
    *per_engine(
        sqlite="picture IS NULL OR (length(picture) = 32 AND picture NOT GLOB '*[^0-9a-f]*')",
        postgresql="picture IS NULL OR picture ~ '^[0-9a-f]{32}$'",
    ),
)
sa.Index(
    "memberships_active_name",
    MEMBERSHIPS.c.room_id,
    MEMBERSHIPS.c.screen_name,
    unique=True,
    **where("left_at IS NULL"),
)
sa.Index(
    "memberships_active_part",
    MEMBERSHIPS.c.room_id,
    MEMBERSHIPS.c.participant_id,
    unique=True,
    **where("left_at IS NULL"),
)

MESSAGES = sa.Table(
    "messages",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), nullable=False),
    sa.Column("ts", REAL, nullable=False),
    sa.Column("sender_membership_id", INT),
    sa.Column("sender_name", TEXT, nullable=False),
    sa.Column("sender_harness", TEXT),
    sa.Column("sender_kind", TEXT, nullable=False),
    sa.Column("via", TEXT, nullable=False),
    sa.Column("kind", TEXT, nullable=False, server_default=sa.text("'chat'")),
    sa.Column("text", TEXT, nullable=False),
    sa.Column("reply_to", INT),
    sa.Column("mentions", TEXT, nullable=False, server_default=sa.text("'[]'")),
    sa.Column("sender_host", TEXT),
    sa.Column("sender_person_id", INT),
    sa.Column("meeting_id", INT, sa.ForeignKey("meetings.id")),
    check("sender_kind IN ('human','agent','system','meeting')"),
    check("via IN ('web','cli','mcp','system','meeting')"),
    check("kind IN ('chat','join','leave','notice')"),
    sqlite_autoincrement=True,
)
sa.Index("messages_room_id", MESSAGES.c.room_id, MESSAGES.c.id)
sa.Index("messages_meeting", MESSAGES.c.meeting_id, **where("meeting_id IS NOT NULL"))
sa.Index(
    "messages_agent_ts", MESSAGES.c.room_id, MESSAGES.c.ts, **where("kind='chat' AND sender_kind='agent'")
)
sa.Index(
    "messages_addressed",
    MESSAGES.c.room_id,
    MESSAGES.c.id,
    **where("kind='chat' AND (mentions!='[]' OR reply_to IS NOT NULL)"),
)

BATCHES = sa.Table(
    "batches",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("membership_id", INT, sa.ForeignKey("memberships.id"), nullable=False),
    sa.Column("path", TEXT, nullable=False),
    sa.Column("kind", TEXT, nullable=False),
    sa.Column("wake_kind", TEXT),
    sa.Column("wake_reason", TEXT),
    sa.Column("budget_counted", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("state", TEXT, nullable=False, server_default=sa.text("'offered'")),
    sa.Column("created_at", REAL, nullable=False),
    sa.Column("posted_at", REAL),
    sa.Column("confirmed_at", REAL),
    sa.Column("expired_at", REAL),
    sa.Column("expire_reason", TEXT),
    sa.Column("turn_start_at", REAL),
    sa.Column("first_action_at", REAL),
    sa.Column("evidence", TEXT),
    check("kind IN ('priority','wake','pull')"),
    check("state IN ('offered','confirmed','expired','cancelled')"),
    sqlite_autoincrement=True,
)
sa.Index("batches_wake_created", BATCHES.c.created_at, **where("kind='wake'"))

DELIVERIES = sa.Table(
    "deliveries",
    METADATA,
    sa.Column("membership_id", INT, primary_key=True),
    sa.Column("message_id", INT, primary_key=True),
    sa.Column("prio", INT, nullable=False),
    sa.Column("mentioned", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("state", TEXT, nullable=False, server_default=sa.text("'pending'")),
    sa.Column("batch_id", INT),
    sa.Column("offered_inline", INT),
    sa.Column("attempts", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("notified_at", REAL),
    sa.Column("in_context_at", REAL),
    sa.Column("handled_at", REAL),
    sa.Column("redelivered", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("reminders", INT, nullable=False, server_default=sa.text("0")),
    check("state IN ('pending','offered','in_context','handled','revoked')"),
    sqlite_with_rowid=False,
)
sa.Index("deliveries_open", DELIVERIES.c.membership_id, DELIVERIES.c.state, DELIVERIES.c.message_id)

EVENTS = sa.Table(
    "events",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("ts", REAL, nullable=False),
    sa.Column("room_id", INT),
    sa.Column("membership_id", INT),
    sa.Column("participant_id", INT),
    sa.Column("kind", TEXT, nullable=False),
    sa.Column("data", TEXT, nullable=False, server_default=sa.text("'{}'")),
    sqlite_autoincrement=True,
)
sa.Index("events_kind_ts", EVENTS.c.kind, EVENTS.c.ts)

WEB_SESSIONS = sa.Table(
    "web_sessions",
    METADATA,
    sa.Column("id_hash", TEXT, primary_key=True),
    sa.Column("created_at", REAL, nullable=False),
    sa.Column("last_seen", REAL, nullable=False),
    sa.Column("expires_at", REAL, nullable=False),
    sa.Column("via", TEXT),
    sa.Column("person_id", INT),
)

PASSKEYS = sa.Table(
    "passkeys",
    METADATA,
    sa.Column("credential_id", BLOB, primary_key=True),
    sa.Column("public_key", BLOB, nullable=False),
    sa.Column("sign_count", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("name", TEXT, nullable=False),
    sa.Column("aaguid", TEXT),
    sa.Column("created_at", REAL, nullable=False),
    sa.Column("last_used_at", REAL),
    sa.Column("person_id", INT),
)

PEOPLE = sa.Table(
    "people",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("name", NOCASE, nullable=False),
    sa.Column("handle", BLOB, nullable=False, unique=True),
    sa.Column("password_hash", TEXT),
    sa.Column("must_reset", INT, nullable=False, server_default=sa.text("1")),
    sa.Column("password_expires_at", REAL),
    sa.Column("created_at", REAL, nullable=False),
    sa.Column("removed_at", REAL),
    sa.Column("email", TEXT),
    sa.Column("first_name", TEXT),
    sa.Column("last_name", TEXT),
    sa.Column("admin", INT, nullable=False, server_default=sa.text("0")),
    check("email IS NULL OR length(email) <= 254"),
    check("first_name IS NULL OR length(first_name) <= 64"),
    check("last_name IS NULL OR length(last_name) <= 64"),
    check("admin IN (0, 1)"),
)
sa.Index("people_active_name", PEOPLE.c.name, unique=True, **where("removed_at IS NULL"))
sa.Index("people_email", PEOPLE.c.email, unique=True, **where("removed_at IS NULL AND email IS NOT NULL"))

PREFERENCES = sa.Table(
    "preferences",
    METADATA,
    sa.Column("person_id", INT, primary_key=True, autoincrement=False),
    sa.Column("theme", TEXT, nullable=False, server_default=sa.text("'system'")),
    sa.Column("text_size", TEXT, nullable=False, server_default=sa.text("'default'")),
    sa.Column("room_rules", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("budget_per_hour", INT),
    sa.Column("hop_limit", INT),
    sa.Column("read_aloud", INT, nullable=False, server_default=sa.text("1")),  # §65, schema 73
    check("person_id >= 0"),
    check("theme IN ('system','light','dark')"),
    check("text_size IN ('small','default','large','larger')"),
    check("length(room_rules) <= 2000"),
    check("budget_per_hour IS NULL OR (budget_per_hour BETWEEN 0 AND 1000000)"),
    check("hop_limit IS NULL OR (hop_limit BETWEEN 0 AND 1000)"),
    check("read_aloud IN (0, 1)"),
)

ROOM_PEOPLE = sa.Table(
    "room_people",
    METADATA,
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), primary_key=True),
    sa.Column("person_id", INT, primary_key=True),
    sa.Column("added_by", INT, nullable=False),
    sa.Column("added_at", REAL, nullable=False),
    sa.Column("joined_with", TEXT),
    check("person_id >= 0"),
    check("added_by >= 0"),
    check("joined_with IS NULL OR length(joined_with) BETWEEN 1 AND 64"),
)

REVIEWS = sa.Table(
    "reviews",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), nullable=False),
    sa.Column("url", TEXT, nullable=False),
    sa.Column("head", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("opened_by", TEXT, nullable=False),
    sa.Column("opened_at", REAL, nullable=False),
    sa.Column("closed_at", REAL),
    sa.Column("posted_at", REAL),
    sa.Column("posted_by", TEXT),
    sa.Column("pr_state", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("pr_threads", INT),
    sa.Column("pr_ci", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("reported_by", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("reported_at", REAL),
    sa.Column("closed_by", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("reopened_by", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("reopened_at", REAL),
    sa.Column("held_fixes", TEXT, nullable=False, server_default=sa.text("''")),
    check("length(url) <= 500"),
    check("length(head) <= 64"),
    check("pr_state IN ('', 'open', 'merged', 'closed')"),
    check("pr_threads IS NULL OR pr_threads BETWEEN 0 AND 999"),
    check("pr_ci IN ('', 'passing', 'failing', 'running', 'none', 'blocked')"),
    check("length(reported_by) <= 100"),
    check("length(closed_by) <= 100"),
    check("length(reopened_by) <= 100"),
    check("length(held_fixes) <= 30000"),
)
sa.Index("reviews_room", REVIEWS.c.room_id, REVIEWS.c.id)

REVIEW_ITEMS = sa.Table(
    "review_items",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("review_id", INT, sa.ForeignKey("reviews.id"), nullable=False),
    sa.Column("kind", TEXT, nullable=False),
    sa.Column("n", INT, nullable=False),
    sa.Column("state", TEXT, nullable=False),
    sa.Column("title", TEXT, nullable=False),
    sa.Column("detail", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("file", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("lines", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("raised_by", TEXT, nullable=False),
    sa.Column("owner", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("commit_sha", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("reason", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("options", TEXT, nullable=False, server_default=sa.text("'[]'")),
    sa.Column("recommend", INT),
    sa.Column("answer", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("answered_by", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("created_at", REAL, nullable=False),
    sa.Column("updated_at", REAL, nullable=False),
    sa.Column("proof", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("confirmed_by", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("outdated_head", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("deferred_to", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("insisted", TEXT, nullable=False, server_default=sa.text("''")),
    sa.UniqueConstraint("review_id", "kind", "n"),
    check("kind IN ('finding','question')"),
    check("n > 0"),
    check("state IN ('raised','contested','conceded','fixed','dropped','open','answered')"),
    check("length(title) <= 200"),
    check("length(detail) <= 4000"),
    check("length(file) <= 300"),
    check("length(lines) <= 40"),
    check("length(reason) <= 500"),
    check("length(answer) <= 500"),
    check("length(proof) <= 500"),
    check("length(confirmed_by) <= 100"),
    check("length(outdated_head) <= 64"),
    check("length(deferred_to) <= 200"),
    check("length(insisted) <= 500"),
)

REVIEW_PICKS = sa.Table(
    "review_picks",
    METADATA,
    sa.Column("item_id", INT, sa.ForeignKey("review_items.id"), primary_key=True),
    sa.Column("agent", TEXT, primary_key=True),
    sa.Column("choice", INT, nullable=False),
    sa.Column("picked_at", REAL, nullable=False),
    check("length(agent) BETWEEN 1 AND 100"),
    check("choice BETWEEN 0 AND 3"),
)

CLAIMS = sa.Table(
    "claims",
    METADATA,
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), primary_key=True),
    sa.Column("key_norm", TEXT, primary_key=True),
    sa.Column("key", TEXT, nullable=False),
    sa.Column("membership_id", INT, sa.ForeignKey("memberships.id"), nullable=False),
    sa.Column("expires_at", REAL, nullable=False),
    sa.Column("note", TEXT, nullable=False, server_default=sa.text("''")),
    check("length(key_norm) BETWEEN 1 AND 512"),
    check("length(key) BETWEEN 1 AND 120"),
    sqlite_with_rowid=False,
)
sa.Index("claims_member", CLAIMS.c.membership_id)

PINS = sa.Table(
    "pins",
    METADATA,
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), primary_key=True),
    sa.Column("message_id", INT, sa.ForeignKey("messages.id"), primary_key=True),
    sa.Column("pinned_by", TEXT, nullable=False),
    sa.Column("pinned_at", REAL, nullable=False),
    check("length(pinned_by) <= 100"),
)

AGENT_TOKENS = sa.Table(
    "agent_tokens",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("person_id", INT),
    sa.Column("device", TEXT, nullable=False),
    sa.Column("token_hash", TEXT, nullable=False, unique=True),
    sa.Column("created_at", REAL, nullable=False),
    sa.Column("last_used_at", REAL),
    sa.Column("revoked_at", REAL),
    sa.Column("via", TEXT, nullable=False, server_default=sa.text("'token'")),
    sa.Column("client_name", TEXT),
    # a cloud agent's token (§49.16, schema 67): only ever that, and never a coding agent's
    sa.Column("cloud", INT, nullable=False, server_default=sa.text("0")),
    # a cloud agent's sign-in (#1055, schema 68): the host of the https address its token went to
    sa.Column("signed_in_from", TEXT),
    check("length(device) BETWEEN 1 AND 24"),
    check("length(token_hash) = 64"),
    check("via IN ('token', 'oauth')"),
    check("client_name IS NULL OR length(client_name) <= 80"),
    check("cloud IN (0, 1)"),
    check("signed_in_from IS NULL OR length(signed_in_from) BETWEEN 1 AND 200"),
)
sa.Index("agent_tokens_device", AGENT_TOKENS.c.device, unique=True, **where("revoked_at IS NULL"))

# A cloud agent's wake through a Claude routine (§49.17, #1060, schema 69): one row a cloud token's named
# agent (``name``, #1064, schema 70), its person's own. ``secret`` is the routine's token, which is sent to
# Anthropic's fire URL and nowhere else; the URL is rebuilt from ``routine_id``. ``fired_through``: the newest
# message a fire was sent for.
ROUTINE_WAKES = sa.Table(
    "routine_wakes",
    METADATA,
    sa.Column(
        "token_id",
        INT,
        sa.ForeignKey("agent_tokens.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    ),
    sa.Column("name", TEXT, primary_key=True),
    sa.Column("routine_id", TEXT, nullable=False),
    sa.Column("secret", TEXT, nullable=False),
    sa.Column("saved_at", REAL, nullable=False),
    sa.Column("fired_through", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("fired_at", REAL),
    sa.Column("last_at", REAL),
    sa.Column("last_result", TEXT),
    sa.Column("broken", TEXT),
    check("length(name) BETWEEN 1 AND 24"),
    check("length(routine_id) BETWEEN 6 AND 69 AND substr(routine_id, 1, 5) = 'trig_'"),
    check("length(secret) BETWEEN 8 AND 512"),
    check("fired_through >= 0"),
    check("last_result IS NULL OR last_result IN ('ok', 'unknown', 'rate', 'retry', 'broken')"),
    check("broken IS NULL OR length(broken) BETWEEN 1 AND 20"),
)

OAUTH_CLIENTS = sa.Table(
    "oauth_clients",
    METADATA,
    sa.Column("client_id", TEXT, primary_key=True),
    sa.Column("client_name", TEXT, nullable=False),
    sa.Column("redirect_uris", TEXT, nullable=False),
    sa.Column("created_at", REAL, nullable=False),
    check("length(client_id) BETWEEN 8 AND 64"),
    check("length(client_name) BETWEEN 1 AND 80"),
    check("length(redirect_uris) <= 2000"),
)

AGENT_ICONS = sa.Table(
    "agent_icons",
    METADATA,
    sa.Column("harness", TEXT, primary_key=True),
    sa.Column("scheme", TEXT, primary_key=True),
    sa.Column("mime", TEXT, nullable=False),
    sa.Column("data", BLOB, nullable=False),
    sa.Column("width", INT, nullable=False),
    sa.Column("height", INT, nullable=False),
    sa.Column("sha256", TEXT, nullable=False),
    sa.Column("updated_at", REAL, nullable=False),
    check("harness IN ('claude','codex','cursor','devin','opencode','zoom','meet','teams')"),
    check("scheme IN ('light','dark')"),
    check("mime IN ('image/png','image/webp')"),
    check("length(data) BETWEEN 1 AND 262144"),
    check("width BETWEEN 1 AND 512"),
    check("height BETWEEN 1 AND 512"),
    check("length(sha256) = 64"),
)

# An agent's own picture (#1281, §29.12, schema 75): ``agent_icons``' columns and CHECKs, with the picture's
# id, which its agent's memberships hold, in the harness's place.
AGENT_PICTURES = sa.Table(
    "agent_pictures",
    METADATA,
    sa.Column("picture", TEXT, primary_key=True),
    sa.Column("scheme", TEXT, primary_key=True),
    sa.Column("mime", TEXT, nullable=False),
    sa.Column("data", BLOB, nullable=False),
    sa.Column("width", INT, nullable=False),
    sa.Column("height", INT, nullable=False),
    sa.Column("sha256", TEXT, nullable=False),
    sa.Column("updated_at", REAL, nullable=False),
    *per_engine(
        sqlite="length(picture) = 32 AND picture NOT GLOB '*[^0-9a-f]*'",
        postgresql="picture ~ '^[0-9a-f]{32}$'",
    ),
    check("scheme IN ('light','dark')"),
    check("mime IN ('image/png','image/webp')"),
    check("length(data) BETWEEN 1 AND 262144"),
    check("width BETWEEN 1 AND 512"),
    check("height BETWEEN 1 AND 512"),
    check("length(sha256) = 64"),
)

LISTENER_KEYS = sa.Table(
    "listener_keys",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("token_id", INT, sa.ForeignKey("agent_tokens.id"), nullable=False),
    sa.Column("key_hash", TEXT, nullable=False, unique=True),
    sa.Column("session_id", TEXT),
    sa.Column("created_at", REAL, nullable=False),
    sa.Column("last_used_at", REAL, nullable=False),
    sa.Column("harness", TEXT, nullable=False, server_default=sa.text("'claude'")),
    check("length(key_hash) = 64"),
    check("session_id IS NULL OR length(session_id) <= 128"),
    check("harness IN ('claude','codex','unknown')"),
)
sa.Index("listener_keys_token", LISTENER_KEYS.c.token_id, LISTENER_KEYS.c.last_used_at)

MEETINGS = sa.Table(
    "meetings",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), nullable=False),
    sa.Column("state", TEXT, nullable=False),
    sa.Column("started_at", REAL, nullable=False),
    sa.Column("ended_at", REAL),
    sa.Column("started_by", TEXT, nullable=False),
    sa.Column("platform", TEXT, nullable=False),
    sa.Column("error", TEXT),
    sa.Column("source", TEXT, nullable=False, server_default=sa.text("'server'")),
    sa.Column("key_hash", TEXT),
    sa.Column("token_id", INT, sa.ForeignKey("agent_tokens.id")),
    sa.Column("owner_person_id", INT),
    sa.Column("host", TEXT),
    sa.Column("model", TEXT),
    sa.Column("lines_pushed", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("live_at", REAL),
    check("state IN ('joining','live','ended')"),
    check("length(started_by) BETWEEN 1 AND 80"),
    check("platform IN ('zoom','meet','teams','unknown')"),
    check("error IS NULL OR length(error) <= 500"),
    check("source IN ('server','hosted')"),
    check("key_hash IS NULL OR length(key_hash) = 64"),
    check("host IS NULL OR length(host) BETWEEN 1 AND 24"),
    check("model IS NULL OR length(model) <= 80"),
    check("lines_pushed >= 0"),
)
sa.Index("meetings_one_open", MEETINGS.c.room_id, unique=True, **where("state!='ended'"))
sa.Index("meetings_key", MEETINGS.c.key_hash, unique=True, **where("key_hash IS NOT NULL"))

BROKER_SETTINGS = sa.Table(
    "broker_settings",
    METADATA,
    sa.Column("key", TEXT, primary_key=True),
    sa.Column("value", TEXT, nullable=False),
    check("length(key) BETWEEN 1 AND 64"),
    check("length(value) <= 200"),
)

FILES = sa.Table(
    "files",
    METADATA,
    sa.Column("id", TEXT, primary_key=True),
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), nullable=False),
    sa.Column("name", TEXT, nullable=False),
    sa.Column("size", INT),
    sa.Column("sha256", TEXT),
    sa.Column("content_type", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("uploader_name", TEXT, nullable=False),
    sa.Column("uploader_kind", TEXT, nullable=False),
    sa.Column("message_id", INT, sa.ForeignKey("messages.id")),
    sa.Column("state", TEXT, nullable=False),
    sa.Column("created_at", REAL, nullable=False),
    sa.Column("stored_at", REAL),
    *per_engine(
        sqlite="length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'",
        postgresql="length(id) = 32 AND id !~ '[^0-9a-f]'",
    ),
    check("length(name) BETWEEN 1 AND 200"),
    check("size IS NULL OR size >= 0"),
    check("sha256 IS NULL OR length(sha256) = 64"),
    check("length(content_type) <= 200"),
    check("length(uploader_name) BETWEEN 1 AND 100"),
    check("uploader_kind IN ('human','agent','meeting')"),
    check("state IN ('pending','stored')"),
)
sa.Index("files_room", FILES.c.room_id)
sa.Index("files_message", FILES.c.message_id)

FILE_GRANTS = sa.Table(
    "file_grants",
    METADATA,
    sa.Column("token_hash", TEXT, primary_key=True),
    sa.Column("file_id", TEXT, sa.ForeignKey("files.id"), nullable=False),
    sa.Column("kind", TEXT, nullable=False),
    sa.Column("expires_at", REAL, nullable=False),
    sa.Column("used_at", REAL),
    sa.Column("membership_id", INT),
    check("length(token_hash) = 64"),
    check("kind IN ('upload','download')"),
)
sa.Index("file_grants_file", FILE_GRANTS.c.file_id)

HOME_SEEN = sa.Table(
    "home_seen",
    METADATA,
    sa.Column("person_key", INT, primary_key=True),
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), primary_key=True),
    sa.Column("seen_id", INT, nullable=False),
    check("person_key >= 0"),
    check("seen_id >= 0"),
    sqlite_with_rowid=False,
)

HOME_SNOOZES = sa.Table(
    "home_snoozes",
    METADATA,
    sa.Column("person_key", INT, primary_key=True),
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), primary_key=True),
    sa.Column("review_id", INT, primary_key=True),
    sa.Column("snoozed_at", REAL, nullable=False),
    check("person_key >= 0"),
    sqlite_with_rowid=False,
)

ROOM_BOARDS = sa.Table(
    "room_boards",
    METADATA,
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), primary_key=True, autoincrement=False),
    sa.Column("seq", INT, nullable=False),
    sa.Column("elements", TEXT, nullable=False),
    sa.Column("updated_at", REAL, nullable=False),
    check("seq >= 0"),
    check("length(elements) <= 1000000"),
)

ROOM_BOARD_CHANGES = sa.Table(
    "room_board_changes",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("room_id", INT, sa.ForeignKey("rooms.id"), nullable=False),
    sa.Column("seq", INT, nullable=False),
    sa.Column("actor", TEXT, nullable=False),
    sa.Column("at", REAL, nullable=False),
    sa.Column("ids", TEXT, nullable=False),
    sa.Column("n", INT, nullable=False),
    check("seq > 0"),
    check("length(actor) BETWEEN 1 AND 100"),
    check("length(ids) <= 8000"),
    check("n >= 1"),
)
sa.Index("room_board_changes_room", ROOM_BOARD_CHANGES.c.room_id, ROOM_BOARD_CHANGES.c.seq)

SAY_KEYS = sa.Table(
    "say_keys",
    METADATA,
    sa.Column("membership_id", INT, sa.ForeignKey("memberships.id"), primary_key=True),
    sa.Column("key_hash", TEXT, primary_key=True),
    sa.Column("message_id", INT, sa.ForeignKey("messages.id"), nullable=False),
    sa.Column("expires_at", REAL, nullable=False),
    check("length(key_hash) = 64"),
    sqlite_with_rowid=False,
)
sa.Index("say_keys_expires", SAY_KEYS.c.expires_at)

MCP_SESSIONS = sa.Table(
    "mcp_sessions",
    METADATA,
    sa.Column("token_id", INT, sa.ForeignKey("agent_tokens.id"), primary_key=True),
    sa.Column("sid_hash", TEXT, primary_key=True),
    sa.Column("client_name", TEXT, nullable=False),
    sa.Column("client_version", TEXT, nullable=False),
    sa.Column("protocol", TEXT, nullable=False),
    sa.Column("opened_at", REAL, nullable=False),
    check("length(sid_hash) = 64"),
    check("length(client_name) BETWEEN 1 AND 80"),
    check("length(client_version) <= 80"),
    check("length(protocol) BETWEEN 1 AND 32"),
    sqlite_with_rowid=False,
)
sa.Index("mcp_sessions_opened", MCP_SESSIONS.c.token_id, MCP_SESSIONS.c.opened_at)

WEBHOOKS = sa.Table(
    "webhooks",
    METADATA,
    sa.Column("id", INT, primary_key=True),
    sa.Column("person", INT, nullable=False, unique=True),
    sa.Column("url", TEXT, nullable=False),
    sa.Column("wait_s", REAL, nullable=False, server_default=sa.text("300")),
    sa.Column("second_url", TEXT),
    sa.Column("second_after_s", REAL),
    sa.Column("quiet_from", TEXT),
    sa.Column("quiet_to", TEXT),
    sa.Column("quiet_tz", TEXT),
    sa.Column("quiet_always", TEXT),
    sa.Column("first_at", REAL),
    sa.Column("first_ok", INT),
    sa.Column("first_error", TEXT),
    sa.Column("second_at", REAL),
    sa.Column("second_ok", INT),
    sa.Column("second_error", TEXT),
    sa.Column("first_gen", INT, nullable=False, server_default=sa.text("0")),
    sa.Column("second_gen", INT, nullable=False, server_default=sa.text("0")),
    check("person >= 0"),
    check("length(url) BETWEEN 9 AND 500 AND lower(substr(url, 1, 8)) = 'https://'"),
    check("wait_s BETWEEN 60 AND 7200"),
    check(
        "second_url IS NULL OR (length(second_url) BETWEEN 9 AND 500 AND "
        "lower(substr(second_url, 1, 8)) = 'https://')"
    ),
    check("second_after_s IS NULL OR second_after_s BETWEEN 300 AND 14400"),
    *per_engine(
        sqlite=(
            "quiet_from IS NULL OR quiet_from GLOB '[01][0-9]:[0-5][0-9]' OR quiet_from GLOB "
            "'2[0-3]:[0-5][0-9]'"
        ),
        postgresql=(
            "quiet_from IS NULL OR quiet_from ~ '^[01][0-9]:[0-5][0-9]$' OR quiet_from ~ "
            "'^2[0-3]:[0-5][0-9]$'"
        ),
    ),
    *per_engine(
        sqlite=(
            "quiet_to IS NULL OR quiet_to GLOB '[01][0-9]:[0-5][0-9]' OR quiet_to GLOB '2[0-3]:[0-5][0-9]'"
        ),
        postgresql=(
            "quiet_to IS NULL OR quiet_to ~ '^[01][0-9]:[0-5][0-9]$' OR quiet_to ~ '^2[0-3]:[0-5][0-9]$'"
        ),
    ),
    check("quiet_tz IS NULL OR length(quiet_tz) BETWEEN 1 AND 64"),
    check(
        "quiet_always IS NULL OR quiet_always IN ('', 'approval', 'board', 'question', "
        "'approval,board', 'approval,question', 'board,question', "
        "'approval,board,question')"
    ),
    check("first_ok IS NULL OR first_ok IN (0, 1)"),
    check("first_error IS NULL OR length(first_error) <= 200"),
    check("second_ok IS NULL OR second_ok IN (0, 1)"),
    check("second_error IS NULL OR length(second_error) <= 200"),
    check("(second_url IS NULL) = (second_after_s IS NULL)"),
    check(
        "(quiet_from IS NULL) = (quiet_to IS NULL) AND (quiet_to IS NULL) = (quiet_tz IS "
        "NULL) AND (quiet_tz IS NULL) = (quiet_always IS NULL)"
    ),
    check("quiet_from IS NULL OR quiet_from != quiet_to"),
    check("(first_at IS NULL) = (first_ok IS NULL) AND (first_ok = 1) <= (first_error IS NULL)"),
    check("(second_at IS NULL) = (second_ok IS NULL) AND (second_ok = 1) <= (second_error IS NULL)"),
    sqlite_autoincrement=True,
)

WEBHOOK_SENT = sa.Table(
    "webhook_sent",
    METADATA,
    sa.Column("webhook", INT, sa.ForeignKey("webhooks.id", ondelete="CASCADE"), primary_key=True),
    sa.Column("lane", TEXT, primary_key=True),
    sa.Column("key", TEXT, primary_key=True),
    sa.Column("at", REAL, nullable=False),
    check("lane IN ('first','second')"),
    check("length(key) BETWEEN 1 AND 1000"),
    sqlite_with_rowid=False,
)

ROOM_COORDINATORS = sa.Table(
    "room_coordinators",
    METADATA,
    sa.Column(
        "room_id", INT, sa.ForeignKey("rooms.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    ),
    sa.Column(
        "membership_id", INT, sa.ForeignKey("memberships.id", ondelete="CASCADE"), nullable=False, unique=True
    ),
    sa.Column("actions", TEXT, nullable=False, server_default=sa.text("''")),
    sa.Column("named_by", TEXT, nullable=False),
    sa.Column("named_by_person", INT),
    sa.Column("named_at", REAL, nullable=False),
    check("length(actions) <= 100"),
    check("length(named_by) BETWEEN 1 AND 100"),
)
