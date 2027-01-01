"""Store: every SQL statement switchboard runs (DESIGN.md §4). Nothing else touches SQL.

A ported statement is a module-level ``text()`` with named binds (a ``PerEngine`` where the engines'
SQL differs) run through ``Store.sql`` on either engine (§4.1): meta (#1024); rooms, messages, people,
web sessions and sign-in (#1026); agents, memberships, the delivery engine, tokens, files, whiteboards,
review boards, usage and the report (#1027); search (#1028), whose index is each engine's own (FTS5 on
SQLite, a ``tsvector`` on Postgres, §58.7). Only SQLite's own halves still use ``?`` statements on
``Store.con``, SQLite's connection: its search (FTS5), its ``ping`` and WAL checkpoint, and deleting a room
(its foreign-key pragma and the counts its backup was checked against), which a Postgres store refuses by
name (``Unsupported``, §4.4, #1030): ``SQLITE_ONLY`` in ``tests/unit/test_store_ported.py``.

The broker is the only writer. It calls the store synchronously on its event loop; every write is
wrapped in a transaction: ``Store.sql.tx()``, which on SQLite is ``db.tx``'s ``BEGIN IMMEDIATE``.
"""

from __future__ import annotations

import asyncio
import functools
import json
import re
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.sql.elements import TextClause

from switchboard import claims, db, reviews, search, store_engine
from switchboard.clock import Clock, SystemClock
from switchboard.meeting import voices
from switchboard.models import (
    ICON_MAX_BYTES,
    ICON_MAX_SIDE,
    ICON_SCHEMES,
    ICON_SLOTS,
    ICON_TYPES,
    LOCAL_HOST,
    MAX_BUDGET,
    MAX_HOPS,
    MAX_PINS,
    ROOM_RE,
    WATCHDOG_DONE,
    AgentIcon,
    AgentTokenRow,
    Answer,
    Batch,
    Coordinator,
    Event,
    FileGrant,
    Item,
    ListenerKeyRow,
    McpSessionRow,
    Meeting,
    Member,
    Membership,
    Message,
    OAuthClientRow,
    Participant,
    PasskeyRow,
    PersonRow,
    Pin,
    Room,
    StoredFile,
    parse_picture,
    room_ref,
    split_closed,
    valid_host,
)
from switchboard.models import session_key as make_session_key
from switchboard.search import SNIPPET_TOKENS, markers
from switchboard.store_engine import PerEngine

# the tables whose rows a step keeps once read (``Store._cached``, #1029): a room, a membership and a
# participant by id, and a room's open call
CACHED_TABLES = ("rooms", "memberships", "participants", "meetings")
OPEN_DELIVERY_STATES = ("pending", "offered", "in_context")
# What deleting a room removes (DESIGN.md §28.6): the keys of ``room_delete_counts`` and
# of ``delete_room``'s result, which its plan, its output and its ``room_delete`` record show; the
# people's rows (``room_people``, §44, §63) beside the agents' memberships. Every other row naming the
# room goes too (``_ROOM_ROWS``), uncounted. Participants are never deleted.
ROOM_DELETE_TABLES = (
    "rooms",
    "messages",
    "memberships",
    "deliveries",
    "batches",
    "events",
    "files",
    "room_people",
)
STATUS_LINE_STALE_S = 30 * 60
# Enough time for a broker rollout and a client retry, with short-lived receipts.
SAY_KEY_TTL_S = 5 * 60
# a meeting error is a short phrase. A link or a Zoom passcode never lands in the row (§52).
_MEETING_SECRET = re.compile(r"https?://\S+|pwd=\S+", re.IGNORECASE)


# the endings of a session, not of a person's choice: a restart that resumes the session takes the role back
# (#304, #974, #976). Every other end (leave, removal, a person leaving, a closed room, a removed device)
# ends it.
ROLE_KEPT_ON_END = frozenset({"resumed", "session_end", "not_connected"})


def _split_actions(text: str) -> tuple[str, ...]:
    return tuple(a for a in text.split(",") if a)


class StoreError(Exception):
    pass


class Conflict(StoreError):
    pass


class NotFound(StoreError):
    pass


class Unsupported(StoreError):
    """What a Postgres store can't do yet (§4.4, #1030): deleting a room, which first makes a verified backup
    of SQLite's file. Refused by name, never run against the wrong engine."""


class Ambiguous(StoreError):
    """A room reference that names several closed rooms (``resolve_room``): ``names``,
    newest first."""

    def __init__(self, message: str, names: list[str]):
        super().__init__(message)
        self.names = names


PING_BUSY_MS = 500  # how long a /readyz probe waits for a lock another process holds (§30.3)


# The store's ported statements (§4.1, #1024): ``text()`` with named binds, run through ``Store.sql`` on
# either engine. Only SQLite's own halves (search, ping, checkpoint, deleting a room) use ``?`` on
# ``Store.con``.
META_GET = text("SELECT value FROM meta WHERE key=:key")
# ``ping`` on Postgres (§30.3): one read of a real table, a round trip to the server
PING_POSTGRES = text("SELECT 1 FROM meta LIMIT 1")
# why a room can't be deleted on Postgres (§4.4, #1030): the delete is gated on a verified backup (§28.6)
NO_ROOM_DELETE_ON_POSTGRES = (
    "deleting a room isn't supported on a Postgres store yet: switchboard makes a verified backup of the"
    " database before it deletes anything (§28.6), and it can back up only a SQLite file. Close the room"
    " instead; a Postgres store is backed up with its own tools (pg_dump, point-in-time recovery)"
)
META_SET = text(
    "INSERT INTO meta(key, value) VALUES(:key, :value) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
)
META_DELETE = text("DELETE FROM meta WHERE key=:key")

# ---- rooms, and a room's people (§44, §63), ported (#1026)
ROOM_INSERT = text(
    "INSERT INTO rooms(name, created_at, created_by, budget_per_hour, budget_remaining,"
    " budget_window_start, hop_limit, rules_text, private, cloud_agents)"
    " VALUES(:name, :now, :created_by, :budget, :budget, :now, :hop_limit, :rules_text, :private, 1)"
    " RETURNING id"
)
ROOM_BY_ID = text("SELECT * FROM rooms WHERE id=:id")
ROOM_BY_NAME = text("SELECT * FROM rooms WHERE name=:name")
# only a closed room's name contains '~' (§28.2); SQLite's instr is Postgres's strpos
ROOMS_OPEN = PerEngine(
    sqlite=text("SELECT * FROM rooms WHERE instr(name, '~')=0 ORDER BY name"),
    postgresql=text("SELECT * FROM rooms WHERE strpos(name, '~')=0 ORDER BY name"),
)
# the open rooms in id order, as SQLite's scan of them read them (room_by_alias)
ROOMS_OPEN_BY_ID = PerEngine(
    sqlite=text("SELECT * FROM rooms WHERE instr(name, '~')=0 ORDER BY id"),
    postgresql=text("SELECT * FROM rooms WHERE strpos(name, '~')=0 ORDER BY id"),
)
ROOMS_CLOSED = PerEngine(
    sqlite=text("SELECT * FROM rooms WHERE instr(name, '~')>0 ORDER BY id DESC"),
    postgresql=text("SELECT * FROM rooms WHERE strpos(name, '~')>0 ORDER BY id DESC"),
)
ROOMS_CLOSED_COUNT = PerEngine(
    sqlite=text("SELECT COUNT(*) FROM rooms WHERE instr(name, '~')>0"),
    postgresql=text("SELECT COUNT(*) FROM rooms WHERE strpos(name, '~')>0"),
)
ROOMS_CLOSED_FROM = text("SELECT * FROM rooms WHERE substr(name, 1, :n)=:prefix ORDER BY id DESC")
ROOM_ALIASES = text("SELECT renamed_from FROM rooms WHERE id=:id")
ROOM_RENAME_OPEN = text("UPDATE rooms SET name=:name, renamed_from=:aliases WHERE id=:id")
# closing or reopening: a closed name forgets the room's former names
ROOM_RENAME = text(
    "UPDATE rooms SET name=:name, renamed_from=CASE WHEN :closed=1 THEN '[]' ELSE renamed_from END"
    " WHERE id=:id AND name=:expect"
)
ROOM_SET_RULES = text(
    "UPDATE rooms SET rules_text=:text, rules_version=rules_version+1 WHERE id=:id AND rules_text<>:text"
)
# a public room made private (§44.1): one way, never back
ROOM_MAKE_PRIVATE = text("UPDATE rooms SET private=1 WHERE id=:id AND private=0")
ROOM_PAUSE = text("UPDATE rooms SET paused=1, paused_reason=:reason WHERE id=:id")
ROOM_UNPAUSE = text("UPDATE rooms SET paused=0, paused_reason=NULL, hop_count=0 WHERE id=:id")
ROOM_SET_FLAG = {
    col: text(f"UPDATE rooms SET {col}=:on WHERE id=:id AND {col}!=:on")
    for col in ("call_voice", "call_listen", "quiet", "review_on_link", "cloud_agents")
}
ROOM_QUIET_MEMBERS = text(
    "UPDATE memberships SET quiet=1 WHERE room_id=:room AND left_at IS NULL AND quiet=0 RETURNING id"
)
ROOM_SET_BUDGET = text("UPDATE rooms SET budget_remaining=:n WHERE id=:id")
ROOM_SET_BUDGET_RATE = text("UPDATE rooms SET budget_per_hour=:n, budget_remaining=:n WHERE id=:id")
ROOM_SET_HOP_LIMIT = text("UPDATE rooms SET hop_limit=:n WHERE id=:id")
# remaining - 1, floor 0 (SQLite's two-argument MAX is Postgres's GREATEST: a CASE is both's)
ROOM_SPEND_BUDGET = text(
    "UPDATE rooms SET budget_remaining=CASE WHEN budget_remaining>1 THEN budget_remaining-1 ELSE 0 END"
    " WHERE id=:id AND budget_per_hour > 0"
)
ROOM_REFILL_BUDGET = text(
    "UPDATE rooms SET budget_remaining=budget_per_hour, budget_window_start=budget_window_start + :step"
    " WHERE id=:id"
)
ROOM_BUDGET_NOTICE = text("UPDATE rooms SET budget_notice_window=:window WHERE id=:id")
# in the order they were added: SQLite's rowid breaks a tie of the same instant; Postgres has no rowid,
# and its person_id does (people added in one instant are a test's fake clock, never a person's)
ROOM_PEOPLE = PerEngine(
    sqlite=text("SELECT person_id FROM room_people WHERE room_id=:room ORDER BY added_at, rowid"),
    postgresql=text("SELECT person_id FROM room_people WHERE room_id=:room ORDER BY added_at, person_id"),
)
ROOM_PERSON_ADD = text(
    "INSERT INTO room_people(room_id, person_id, added_by, added_at, joined_with)"
    " VALUES(:room, :person, :added_by, :now, :joined_with) ON CONFLICT DO NOTHING"
)
ROOM_PERSON_REMOVE = text("DELETE FROM room_people WHERE room_id=:room AND person_id=:person")
PERSON_ROOMS = text("SELECT room_id, joined_with FROM room_people WHERE person_id=:person")
# a person who left the room once (its room_people leave event) is never made a member of it quietly
# (§63): SQLite's JSON functions are Postgres's jsonb operators, behind its IS JSON test (Postgres 16)
_LEFT_ONCE = {
    "sqlite": "EXISTS (SELECT 1 FROM events WHERE kind='room_people' AND room_id=:room"
    " AND json_valid(data) AND json_extract(data, '$.what')='leave'"
    " AND json_extract(data, '$.person')=:person)",
    "postgresql": "EXISTS (SELECT 1 FROM events WHERE kind='room_people' AND room_id=:room"
    " AND CASE WHEN data IS JSON OBJECT THEN data::jsonb->>'what'='leave'"
    " AND data::jsonb->'person'=to_jsonb(CAST(:person AS BIGINT)) ELSE false END)",
}
ROOM_PERSON_USED = PerEngine(
    **{
        engine: text(
            "INSERT INTO room_people(room_id, person_id, added_by, added_at)"
            " SELECT :room, :person, :person, :now"
            " WHERE NOT EXISTS (SELECT 1 FROM room_people WHERE room_id=:room AND person_id=:person)"
            f" AND NOT {left} ON CONFLICT DO NOTHING"
        )
        for engine, left in _LEFT_ONCE.items()
    }
)
ROOM_JOINED_WITH_CLEAR = text(
    "UPDATE room_people SET joined_with=NULL WHERE room_id=:room AND person_id=:person"
    " AND joined_with IS NOT NULL"
)
# what each person had already done in each public room when membership started to count (§63)
ROOM_PEOPLE_DAY_ONE = text(
    "INSERT INTO room_people(room_id, person_id, added_by, added_at)"
    " SELECT DISTINCT e.room_id, e.person, e.person, :now FROM ("
    "  SELECT room_id, person_key AS person FROM home_seen"
    "  UNION SELECT room_id, COALESCE(sender_person_id, 0) FROM messages"
    "   WHERE sender_kind='human'"
    "  UNION SELECT m.room_id, CASE WHEN p.host='' THEN 0 ELSE ("
    "    SELECT COALESCE(t.person_id, 0) FROM agent_tokens t WHERE t.device=p.host"
    "     AND t.created_at<=m.joined_at AND (t.revoked_at IS NULL OR t.revoked_at>m.joined_at)"
    "     ORDER BY t.created_at DESC, t.id DESC LIMIT 1) END"
    "   FROM memberships m JOIN participants p ON p.id=m.participant_id"
    " ) e JOIN rooms r ON r.id=e.room_id AND r.private=0"
    " WHERE e.person=0 OR e.person IN (SELECT id FROM people WHERE removed_at IS NULL)"
    " ON CONFLICT DO NOTHING"
)
ROOMS_OF_PERSON = text("SELECT room_id FROM room_people WHERE person_id=:person")
META_INSERT = text("INSERT INTO meta(key, value) VALUES(:key, :value)")

# ---- search on Postgres (§58.7, #1028). ``messages_search`` is the index (schema 66): a row for each
# searchable line, which a trigger adds (and drops and adds again when the text or kind changes) with no
# words, and the store fills with FTS5's tokens of the text (``_SearchScratch``)
SEARCHED_SENDERS = ("human", "agent", "meeting")
PG_SEARCH_WORDS = text("UPDATE messages_search SET words=CAST(:words AS tsvector) WHERE id=:id")
PG_SEARCH_PENDING = text(
    "SELECT s.id, m.text FROM messages_search s JOIN messages m ON m.id=s.id"
    " WHERE s.words IS NULL ORDER BY s.id LIMIT :n"
)
PG_SEARCH_PENDING_BATCH = 500
# FTS5 on a scratch database, with the index's own tokenizer: one document's tokens, or the page's snippets
_SCRATCH_DDL = (
    f"CREATE VIRTUAL TABLE t USING fts5(text, tokenize='{db.SEARCH_TOKENIZE}')",
    "CREATE VIRTUAL TABLE v USING fts5vocab(t, 'instance')",
)
_SCRATCH_INSERT = "INSERT INTO t(rowid, text) VALUES(?, ?)"
_SCRATCH_TOKENS = 'SELECT doc, term, "offset" FROM v ORDER BY doc, "offset"'
_SCRATCH_SNIPPETS = "SELECT rowid, snippet(t, 0, ?, ?, '\u2026', ?) FROM t WHERE t MATCH ?"


class _SearchScratch:
    """FTS5 on an in-memory SQLite database of its own, for a Postgres store's search (§58.7, #1028).

    It is how both engines read text alike: Postgres's own parser and dictionaries split and fold words
    differently from FTS5 (a URL or an e-mail address is one token there, accents are kept unless the
    ``unaccent`` extension is installed, and a C locale reads only ASCII letters), so the same query would
    find different lines. Here a message's tokens, a query's terms and a page's snippets are FTS5's own,
    from the same tokenizer as SQLite's index, so the same words match and the same snippet is written.
    Nothing stays in it: each use is one transaction, rolled back. A lock keeps one use at a time."""

    def __init__(self) -> None:
        self._con: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    @contextmanager
    def _with(self, docs: Iterable[tuple[int, str]]) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._con is None:
                con = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
                for stmt in _SCRATCH_DDL:
                    con.execute(stmt)
                self._con = con
            con = self._con
            con.execute("BEGIN")
            try:
                con.executemany(_SCRATCH_INSERT, docs)
                yield con
            finally:
                con.execute("ROLLBACK")

    def tokens(self, texts: Sequence[str]) -> list[list[tuple[str, int]]]:
        """Each text's tokens, ``(token, position)``, in order: what FTS5's index holds of it."""
        out: list[list[tuple[str, int]]] = [[] for _ in texts]
        with self._with(enumerate(texts, start=1)) as con:
            for doc, term, pos in con.execute(_SCRATCH_TOKENS):
                out[int(doc) - 1].append((str(term), int(pos)))
        return out

    def vector(self, text: str) -> str:
        """A message's ``tsvector`` text."""
        return search.ts_vector(self.tokens([text])[0])

    def query(self, match: str) -> str | None:
        """``match_query``'s string as a ``tsquery``, each term tokenized as FTS5 tokenizes it in a query."""
        phrases = search.phrases_of(match)
        tokens = self.tokens([t for t, _ in phrases]) if phrases else []
        return search.ts_query(
            [([t for t, _ in toks], prefix) for toks, (_, prefix) in zip(tokens, phrases, strict=True)]
        )

    def snippets(self, docs: Sequence[tuple[int, str]], match: str, nonce: str) -> dict[int, str]:
        """The snippet FTS5 writes for each of the page's lines, as SQLite's ``search`` writes it."""
        opening, closing = markers(nonce)
        with self._with(docs) as con:
            rows = con.execute(_SCRATCH_SNIPPETS, (opening, closing, SNIPPET_TOKENS, match)).fetchall()
        return {int(r[0]): r[1] or "" for r in rows}


_SCRATCH = _SearchScratch()

# ---- messages (not search, §58), ported (#1026)
MESSAGE_INSERT = text(
    "INSERT INTO messages(room_id, ts, sender_membership_id, sender_name, sender_harness, sender_kind, via,"
    " kind, text, reply_to, mentions, sender_host, sender_person_id, meeting_id)"
    " VALUES(:room, :now, :sender_membership_id, :sender_name, :sender_harness, :sender_kind, :via, :kind,"
    " :text, :reply_to, :mentions, :sender_host, :sender_person_id, :meeting_id) RETURNING id"
)
SAY_KEY_RECEIPT = text(
    "INSERT INTO say_keys(membership_id, key_hash, message_id, expires_at)"
    " VALUES(:membership, :key_hash, :message, :expires)"
    " ON CONFLICT(membership_id, key_hash) DO UPDATE"
    " SET message_id=excluded.message_id, expires_at=excluded.expires_at"
    " WHERE say_keys.expires_at <= :now"
)
SAY_KEY_MESSAGE = text(
    "SELECT message_id FROM say_keys WHERE membership_id=:membership AND key_hash=:key_hash"
    " AND expires_at>:now"
)
SAY_KEY_PURGE = text("DELETE FROM say_keys WHERE expires_at<=:now")
MEETING_LINE_PUSHED = text("UPDATE meetings SET lines_pushed=lines_pushed+1 WHERE id=:id")
# a person's chat resets the loop guard's count, an agent's adds one, anything else leaves it (§52)
ROOM_CHAT_BY_HUMAN = text("UPDATE rooms SET last_msg_at=:now, hop_count=0 WHERE id=:id")
ROOM_CHAT_BY_AGENT = text("UPDATE rooms SET last_msg_at=:now, hop_count=hop_count+1 WHERE id=:id")
ROOM_CHAT_BY_OTHER = text("UPDATE rooms SET last_msg_at=:now WHERE id=:id")
ROOM_OPEN_MEMBERS = text("SELECT id, screen_name FROM memberships WHERE room_id=:room AND left_at IS NULL")
DELIVERY_INSERT = text(
    "INSERT INTO deliveries(membership_id, message_id, prio, mentioned)"
    " VALUES(:membership, :message, :prio, :mentioned)"
)
ROOM_LIVE_CLAIMS = text(
    "SELECT c.key, c.membership_id, m.screen_name, c.expires_at, c.note"
    " FROM claims c JOIN memberships m ON m.id=c.membership_id"
    " WHERE c.room_id=:room AND c.expires_at>:now AND m.left_at IS NULL ORDER BY c.key"
)
# the reads the page is sent also say the sender's look (#1281), in the one statement: its picture's id when
# it has a picture, else the colour and letters (§29.12)
_LOOK = "(SELECT COALESCE(picture, look) FROM memberships WHERE id={}.sender_membership_id) AS sender_look"
_SEEN = f"SELECT *, {_LOOK.format('messages')} FROM messages"
MESSAGE_BY_ID = text(f"{_SEEN} WHERE id=:id")
HISTORY_LAST = text(f"SELECT * FROM ({_SEEN} WHERE room_id=:room ORDER BY id DESC LIMIT :n) AS t ORDER BY id")
HISTORY_AFTER = text(f"{_SEEN} WHERE room_id=:room AND id>:after ORDER BY id LIMIT :n")
CHAT_BEFORE = text(
    "SELECT * FROM (SELECT * FROM messages WHERE room_id=:room AND kind='chat' AND id<:before"
    " ORDER BY id DESC LIMIT :n) AS t ORDER BY id"
)
# the Mentions filter (§64): SQLite's instr is Postgres's strpos
_ADDRESSED = (
    "SELECT m.*, " + _LOOK.format("m") + ", EXISTS (SELECT 1 FROM messages p WHERE p.id=m.reply_to"
    "  AND p.room_id=m.room_id"
    "  AND p.sender_kind='human' AND lower(p.sender_name)=:me) AS to_me"
    " FROM messages m WHERE m.room_id=:room AND m.id<:before"
    " AND m.kind='chat' AND (m.mentions!='[]' OR m.reply_to IS NOT NULL)"
    " AND NOT (m.sender_kind='human' AND lower(m.sender_name)=:me)"
    " AND ({find}(lower(m.mentions), :mention)>0 OR {find}(lower(m.mentions), '\"humans\"')>0"
    "  OR (m.sender_kind!='human' AND EXISTS (SELECT 1 FROM messages p WHERE p.id=m.reply_to"
    "   AND p.room_id=m.room_id AND p.sender_kind='human' AND lower(p.sender_name)=:me)))"
    " ORDER BY m.id DESC LIMIT :n"
)
ROOM_ADDRESSED = PerEngine(
    sqlite=text(_ADDRESSED.format(find="instr")), postgresql=text(_ADDRESSED.format(find="strpos"))
)
# the Files filter (§64): SQLite's CROSS JOIN makes it start from the room's files (files_room); Postgres
# has no CROSS JOIN with ON, and plans the join itself
_WITH_FILES = (
    "SELECT m.*, " + _LOOK.format("m") + " FROM files f {join} messages m ON m.id=f.message_id"
    " WHERE f.room_id=:room AND f.state='stored' AND f.message_id<:before AND m.room_id=:room"
    " GROUP BY m.id ORDER BY m.id DESC LIMIT :n"
)
ROOM_WITH_FILES = PerEngine(
    sqlite=text(_WITH_FILES.format(join="CROSS JOIN")), postgresql=text(_WITH_FILES.format(join="JOIN"))
)
COUNT_MESSAGES = {
    (before, kind): text(
        "SELECT COUNT(*) FROM messages WHERE room_id=:room AND id>:after"
        + (" AND id<:before" if before else "")
        + (" AND kind=:kind" if kind else "")
    )
    for before in (False, True)
    for kind in (False, True)
}
LAST_MESSAGE_ID = text("SELECT COALESCE(MAX(id), 0) FROM messages WHERE room_id=:room")
MESSAGE_IN_ROOM = text("SELECT 1 FROM messages WHERE id=:id AND room_id=:room")
HISTORY_AROUND = text(
    f"SELECT * FROM ({_SEEN} WHERE room_id=:room AND id<=:id ORDER BY id DESC LIMIT :before)"
    f" AS a UNION ALL SELECT * FROM ({_SEEN} WHERE room_id=:room AND id>:id ORDER BY id"
    " LIMIT :after) AS b ORDER BY id"
)
CHAT_IN_ROOM = text("SELECT 1 FROM messages WHERE id=:id AND room_id=:room AND kind='chat'")
CHAT_AROUND = text(
    "SELECT * FROM (SELECT * FROM messages WHERE room_id=:room AND kind='chat' AND id<=:id"
    " ORDER BY id DESC LIMIT :before) AS a"
    " UNION ALL SELECT * FROM (SELECT * FROM messages WHERE room_id=:room AND kind='chat' AND id>:id"
    " ORDER BY id LIMIT :after) AS b ORDER BY id"
)
# how far a person has read a room (§55.8), which opening the room moves (room_opened)
HOME_SEEN_MARK = text("SELECT seen_id FROM home_seen WHERE person_key=:person AND room_id=:room")
HOME_MARK_SEEN = text(
    "INSERT INTO home_seen(person_key, room_id, seen_id) VALUES(:person, :room, :seen)"
    " ON CONFLICT(person_key, room_id) DO UPDATE SET seen_id=excluded.seen_id"
    " WHERE excluded.seen_id>home_seen.seen_id"
)

# ---- events, ported with the rooms that record and read them (#1026)
EVENT_INSERT = text(
    "INSERT INTO events(ts, room_id, membership_id, participant_id, kind, data)"
    " VALUES(:now, :room, :membership, :participant, :kind, :data) RETURNING id"
)


@functools.cache
def _recent_events(room: bool, kinds: int | None) -> TextClause:
    """``recent_events``'s statement: a room's or every room's, of ``kinds`` kinds (None: any)."""
    sql = "SELECT * FROM events WHERE 1=1"
    if room:
        sql += " AND room_id=:room"
    if kinds is not None:
        sql += f" AND kind IN ({','.join(f':k{i}' for i in range(kinds))})"
    return text(sql + " ORDER BY id DESC LIMIT :n")


# ---- sign-in: web sessions (§31.2), passkeys, the owner (§31.3), passwords; people (§32), ported (#1026)
WEB_SESSION_INSERT = text(
    "INSERT INTO web_sessions(id_hash, created_at, last_seen, expires_at, via, person_id)"
    " VALUES(:id_hash, :now, :now, :expires, :via, :person)"
)
WEB_SESSION_PERSON = text("SELECT person_id FROM web_sessions WHERE id_hash=:id_hash")
WEB_SESSIONS_OF_OWNER = text("SELECT id_hash FROM web_sessions WHERE person_id IS NULL")
WEB_SESSIONS_OF = text("SELECT id_hash FROM web_sessions WHERE person_id=:person")
WEB_SESSION_VIA = text("SELECT via FROM web_sessions WHERE id_hash=:id_hash")
WEB_SESSION_ACTIVE = text("SELECT 1 FROM web_sessions WHERE id_hash=:id_hash AND expires_at>:now")
WEB_SESSION_EXPIRES = text("SELECT expires_at FROM web_sessions WHERE id_hash=:id_hash")
WEB_SESSION_SLIDE = text("UPDATE web_sessions SET last_seen=:now, expires_at=:expires WHERE id_hash=:id_hash")
WEB_SESSION_DELETE = text("DELETE FROM web_sessions WHERE id_hash=:id_hash")
WEB_SESSIONS_DELETE_ALL = text("DELETE FROM web_sessions")
WEB_SESSIONS_PURGE = text("DELETE FROM web_sessions WHERE expires_at<=:now")
WEB_SESSIONS_COUNT = text("SELECT COUNT(*) FROM web_sessions")
PASSKEY_INSERT = text(
    "INSERT INTO passkeys(credential_id, public_key, sign_count, name, aaguid, created_at, person_id)"
    " VALUES(:credential_id, :public_key, :sign_count, :name, :aaguid, :now, :person)"
)
PASSKEY = text("SELECT * FROM passkeys WHERE credential_id=:credential_id")
PASSKEYS = text("SELECT * FROM passkeys ORDER BY created_at, name")
PASSKEYS_COUNT = text("SELECT COUNT(*) FROM passkeys")
PASSKEYS_OF_OWNER = text("SELECT * FROM passkeys WHERE person_id IS NULL ORDER BY created_at, name")
PASSKEYS_OF = text("SELECT * FROM passkeys WHERE person_id=:person ORDER BY created_at, name")
PASSKEY_USED = text(
    "UPDATE passkeys SET sign_count=:sign_count, last_used_at=:now WHERE credential_id=:credential_id"
)
PASSKEYS_DELETE_ALL = text("DELETE FROM passkeys")
PASSKEYS_DELETE_OF = text("DELETE FROM passkeys WHERE person_id=:person")
# the owner reset (§31.5): everyone else was added by the old owner, and the new owner adds them again
PEOPLE_REMOVE_ALL = text(
    "UPDATE people SET removed_at=:now, password_hash=NULL, must_reset=0, email=NULL,"
    " password_expires_at=NULL WHERE removed_at IS NULL"
)
PERSON = text("SELECT * FROM people WHERE id=:id")
# people.name compares without case (SQLite's NOCASE, Postgres's nocase collation, §4.2); people.email
# is plain text with a binary unique index, so its callers lowercase it
PERSON_NAMED = text("SELECT * FROM people WHERE name=:name AND removed_at IS NULL")
PERSON_BY_HANDLE = text("SELECT * FROM people WHERE handle=:handle")
PERSON_BY_EMAIL = text("SELECT * FROM people WHERE email=:email AND removed_at IS NULL")
# someone else's email: any active person (the owner asking, who is no row), or any but this one
EMAIL_HELD = text("SELECT id FROM people WHERE email=:email AND removed_at IS NULL")
EMAIL_HELD_BY_OTHER = text("SELECT id FROM people WHERE email=:email AND removed_at IS NULL AND id<>:person")
PERSON_RENAME = text("UPDATE people SET name=:name WHERE id=:id AND removed_at IS NULL")
PERSON_SET_NAMES = text(
    "UPDATE people SET first_name=:first_name, last_name=:last_name WHERE id=:id AND removed_at IS NULL"
)
PERSON_SET_EMAIL = text("UPDATE people SET email=:email WHERE id=:id AND removed_at IS NULL")
PERSON_RETIRE_ONE_TIME = text(
    "UPDATE people SET password_hash=NULL, must_reset=0, password_expires_at=NULL"
    " WHERE id=:id AND must_reset=1 AND removed_at IS NULL"
)
PEOPLE = text("SELECT * FROM people WHERE removed_at IS NULL ORDER BY created_at, id")
PERSON_INSERT = text(
    "INSERT INTO people(name, handle, password_hash, must_reset, password_expires_at, created_at, email,"
    " first_name, last_name) VALUES(:name, :handle, :one_time_hash, 1, :expires, :now, :email, :first_name,"
    " :last_name) RETURNING id"
)
PERSON_ONE_TIME_PASSWORD = text(
    "UPDATE people SET password_hash=:hash, must_reset=1, password_expires_at=:expires"
    " WHERE id=:id AND removed_at IS NULL"
)
PERSON_SET_PASSWORD = text(
    "UPDATE people SET password_hash=:hash, must_reset=0, password_expires_at=NULL"
    " WHERE id=:id AND removed_at IS NULL"
)
PERSON_REMOVE = text(
    "UPDATE people SET removed_at=:now, password_hash=NULL, must_reset=0, email=NULL,"
    " password_expires_at=NULL, admin=0 WHERE id=:id AND removed_at IS NULL"
)
AGENT_TOKENS_REVOKE_OF = text(
    "UPDATE agent_tokens SET revoked_at=:now WHERE person_id=:person AND revoked_at IS NULL"
)
# their revoked tokens open nothing again, as one revoked alone doesn't (#823)
MCP_SESSIONS_DELETE_OF = text(
    "DELETE FROM mcp_sessions WHERE token_id IN (SELECT id FROM agent_tokens WHERE person_id=:person)"
)
PERSON_SET_ADMIN = text("UPDATE people SET admin=:admin WHERE id=:id AND removed_at IS NULL")
ACTIVE_AGENT_NAMES = text(
    "SELECT DISTINCT screen_name FROM memberships WHERE left_at IS NULL ORDER BY screen_name"
)
AGENT_NAME_RESERVED = text(
    "SELECT 1 FROM memberships WHERE screen_name=:name AND (left_at IS NULL OR left_at>=:since) LIMIT 1"
)
PREFERENCES = text(
    "SELECT theme, text_size, room_rules, budget_per_hour, hop_limit, read_aloud FROM preferences"
    " WHERE person_id=:person"
)
PREFERENCES_SET = text(
    "INSERT INTO preferences(person_id, theme, text_size, room_rules, budget_per_hour, hop_limit, read_aloud)"
    " VALUES(:person, :theme, :text_size, :room_rules, :budget_per_hour, :hop_limit, :read_aloud)"
    " ON CONFLICT(person_id) DO UPDATE SET theme=excluded.theme, text_size=excluded.text_size,"
    " room_rules=excluded.room_rules, budget_per_hour=excluded.budget_per_hour, hop_limit=excluded.hop_limit,"
    " read_aloud=excluded.read_aloud"
)

COUNT_EVENTS = {
    (room, participant): text(
        "SELECT COUNT(*) FROM events WHERE kind=:kind"
        + (" AND room_id=:room" if room else "")
        + (" AND participant_id=:participant" if participant else "")
    )
    for room in (False, True)
    for participant in (False, True)
}


# ---- agents: participants, memberships, claims, coordinators, meetings, pins and the home page, ported
# (#1027)
# meetings (§52), and a call hosted on a person's machine (§54)
MEETING_INSERT = text(
    "INSERT INTO meetings(room_id, state, started_at, started_by, platform)"
    " VALUES(:room, 'joining', :now, :who, :platform) RETURNING id"
)
MEETING_INSERT_HOSTED = text(
    "INSERT INTO meetings(room_id, state, started_at, started_by, platform, source,"
    " key_hash, token_id, owner_person_id, host, model)"
    " VALUES(:room, 'joining', :now, :who, :platform, 'hosted', :key_hash, :token, :owner, :host, :model)"
    " RETURNING id"
)
MEETING_BY_KEY = text("SELECT * FROM meetings WHERE key_hash=:key_hash")
MEETING_BY_ID = text("SELECT * FROM meetings WHERE id=:id")
# SQLite's IS with a bind is Postgres's IS NOT DISTINCT FROM (the owner is a NULL person)
_HOSTED_OF = (
    "SELECT * FROM meetings WHERE source='hosted' AND state!='ended' AND owner_person_id {same} :owner"
    " ORDER BY id DESC LIMIT 1"
)
MEETING_OPEN_HOSTED_OF = PerEngine(
    sqlite=text(_HOSTED_OF.format(same="IS")), postgresql=text(_HOSTED_OF.format(same="IS NOT DISTINCT FROM"))
)
MEETINGS_OPEN_HOSTED = text("SELECT * FROM meetings WHERE source='hosted' AND state!='ended' ORDER BY id")
RECENT_CHAT_SENDERS = text(
    "SELECT sender_kind FROM messages WHERE room_id=:room AND kind='chat' ORDER BY id DESC LIMIT :n"
)
MEETING_OPEN_IN_ROOM = text(
    "SELECT * FROM meetings WHERE room_id=:room AND state!='ended' ORDER BY id DESC LIMIT 1"
)
MEETINGS_OPEN = text("SELECT * FROM meetings WHERE state!='ended' ORDER BY id")
MEETINGS_OPEN_COUNT = text("SELECT COUNT(*) FROM meetings WHERE state!='ended'")
MEETING_SET_LIVE = text("UPDATE meetings SET state='live', live_at=:now WHERE id=:id AND state='joining'")
MEETING_END = text(
    "UPDATE meetings SET state='ended', ended_at=:now, error=:error WHERE id=:id AND state!='ended'"
)
MEETING_LISTENERS_OFF = text("UPDATE memberships SET listen=0 WHERE listen_call_id=:id")
MEETINGS_ENDED_SINCE = text(
    "SELECT * FROM meetings WHERE state='ended' AND ended_at>=:since ORDER BY ended_at, id"
)
MEETING_LINE_MENTIONS = text("SELECT mentions FROM messages WHERE meeting_id=:id AND kind='chat'")

# the home page (§55): SQLite's instr is Postgres's strpos. to_me is a number on both: Postgres's EXISTS is
# a boolean, which a UNION with the 0 of the done lines can't take
_HOME_LINES = (
    "WITH w AS (SELECT id, ts, sender_name, sender_kind, reply_to, lower(mentions) AS ment,"
    " substr(text, 1, :hl) AS head FROM messages WHERE room_id=:room AND kind='chat'"
    " ORDER BY id DESC LIMIT :n),"
    " mine AS (SELECT COALESCE(MAX(id), 0) AS id FROM w WHERE sender_kind='human'"
    "  AND lower(sender_name)=:me),"
    " q AS (SELECT w.id, CASE WHEN EXISTS (SELECT 1 FROM messages p WHERE p.id=w.reply_to"
    "  AND p.room_id=:room AND p.sender_kind='human' AND lower(p.sender_name)=:me) THEN 1 ELSE 0 END AS to_me"
    "  FROM w, mine WHERE w.id>mine.id AND w.id>:seen AND w.ts>=:qs AND w.sender_kind!='meeting'"
    "  AND ({find}(w.ment, :mention)>0 OR {find}(w.ment, '\"humans\"')>0"
    "   OR (w.sender_kind!='human' AND w.reply_to IS NOT NULL))),"
    " d AS (SELECT MAX(id) AS id FROM w WHERE sender_kind='agent' AND ts>=:ds"
    "  AND head!=:board AND {find}(ment, :mention)=0 AND {find}(ment, '\"humans\"')=0"
    "  GROUP BY sender_name)"
    " SELECT 'q' AS tag, m.*, {look}, q.to_me FROM q JOIN messages m ON m.id=q.id"
    " UNION ALL SELECT 'd', m.*, {look}, 0 FROM d JOIN messages m ON m.id=d.id"
    " ORDER BY 2"
)
HOME_LINES = PerEngine(
    sqlite=text(_HOME_LINES.format(find="instr", look=_LOOK.format("m"))),
    postgresql=text(_HOME_LINES.format(find="strpos", look=_LOOK.format("m"))),
)
HOME_SEEN_MARKS = text("SELECT room_id, seen_id FROM home_seen WHERE person_key=:person")
HOME_SNOOZES = text("SELECT room_id, review_id, snoozed_at FROM home_snoozes WHERE person_key=:person")
HOME_SNOOZE = text(
    "INSERT INTO home_snoozes(person_key, room_id, review_id, snoozed_at)"
    " VALUES(:person, :room, :review, :at)"
    " ON CONFLICT(person_key, room_id, review_id) DO UPDATE SET snoozed_at=excluded.snoozed_at"
)
LIVE_CLAIMS = text(
    "SELECT c.room_id, c.key, c.membership_id, c.expires_at, c.note FROM claims c"
    " JOIN memberships m ON m.id=c.membership_id WHERE c.expires_at>:now AND m.left_at IS NULL"
    " ORDER BY c.room_id, c.key"
)
LIVE_MEMBERS = text(
    "SELECT m.id AS membership_id, m.room_id, m.screen_name, COALESCE(m.picture, m.look) AS look,"
    " p.harness, p.status, p.host,"
    " p.status_line FROM memberships m JOIN participants p ON p.id=m.participant_id"
    " WHERE m.left_at IS NULL AND (p.status='busy' OR m.id IN"
    "  (SELECT c.membership_id FROM claims c WHERE c.expires_at>:now))"
    " ORDER BY m.room_id, m.joined_at, m.id"
)
ROOM_MEMBER_COUNTS = text("SELECT room_id, COUNT(*) FROM memberships WHERE left_at IS NULL GROUP BY room_id")
AGENT_SESSIONS = text(
    "SELECT m.id AS membership_id, m.room_id, m.participant_id, m.screen_name,"
    " COALESCE(m.picture, m.look) AS look, p.harness, p.status,"
    " p.status_at, p.status_line, p.status_line_at, p.host, p.last_seen, p.last_say_at,"
    " p.hooks_seen_at FROM memberships m JOIN participants p ON p.id=m.participant_id"
    " WHERE m.left_at IS NULL ORDER BY m.room_id, m.joined_at, m.id"
)

# pinned decisions (§48)
PINS = text(
    "SELECT m.*, " + _LOOK.format("m") + ", p.pinned_by, p.pinned_at FROM pins p"
    " JOIN messages m ON m.id=p.message_id"
    " WHERE p.room_id=:room ORDER BY m.id"
)
PIN_EXISTS = text("SELECT 1 FROM pins WHERE room_id=:room AND message_id=:message")
PINS_COUNT = text("SELECT COUNT(*) FROM pins WHERE room_id=:room")
PIN_INSERT = text(
    "INSERT INTO pins(room_id, message_id, pinned_by, pinned_at) VALUES(:room, :message, :by, :now)"
)
PIN_DELETE = text("DELETE FROM pins WHERE room_id=:room AND message_id=:message")

# memberships, the Members pane and claims (§50)
ACTIVE_NAMES = text(
    "SELECT screen_name FROM memberships WHERE room_id=:room AND left_at IS NULL ORDER BY joined_at"
)
ROOM_AGENT_NAMES_EVER = text("SELECT DISTINCT screen_name FROM memberships WHERE room_id=:room")
MEMBERS = text(
    "SELECT m.id AS membership_id, m.participant_id, m.room_id, m.screen_name,"
    " m.held, m.quiet, m.listen, m.call_voice, COALESCE(m.picture, m.look) AS look, m.look AS own_look,"
    " m.joined_at, p.harness, p.status, p.tier,"
    " p.tier_note, p.away,"
    " p.status_line, p.status_line_at,"
    " p.approval_mode, p.host,"
    " (SELECT rc.actions FROM room_coordinators rc WHERE rc.membership_id=m.id) AS coordinator,"
    # not status_at: a status the broker sets (its restart) is not the session heard (#948). The later
    # of the two, as a CASE (SQLite's two-argument MAX is Postgres's GREATEST)
    " CASE WHEN COALESCE(p.last_seen, 0)>=COALESCE(p.last_say_at, 0) THEN COALESCE(p.last_seen, 0)"
    "  ELSE COALESCE(p.last_say_at, 0) END AS heard_at,"
    " (SELECT COUNT(*) FROM deliveries d WHERE d.membership_id=m.id"
    "   AND d.state='pending') AS queued,"
    " (SELECT COUNT(*) FROM deliveries d WHERE d.membership_id=m.id"
    "   AND d.state='offered') AS inflight"
    " FROM memberships m JOIN participants p ON p.id=m.participant_id"
    " WHERE m.room_id=:room AND m.left_at IS NULL ORDER BY m.joined_at, m.id"
)
MEMBERSHIP_SET_CALL_VOICE = text("UPDATE memberships SET call_voice=:voice WHERE id=:id")
# an agent's look (#1281, §29.12) is its name, harness and device's: on every membership of those, current or
# ended, in every room, so all its lines match and a later join copies it (MEMBERSHIP_INSERT)
MEMBERSHIP_SET_LOOK = text(
    "UPDATE memberships SET look=:look WHERE screen_name=:name AND participant_id IN"
    " (SELECT id FROM participants WHERE harness=:harness AND host=:host)"
)
# its picture (§29.12), by the same rule
MEMBERSHIP_SET_PICTURE = text(
    "UPDATE memberships SET picture=:picture WHERE screen_name=:name AND participant_id IN"
    " (SELECT id FROM participants WHERE harness=:harness AND host=:host)"
)
# whether another agent (another name, harness or device) holds that id too (§29.12)
PICTURE_SHARED = text(
    "SELECT 1 FROM memberships m JOIN participants p ON p.id=m.participant_id WHERE m.picture=:picture"
    " AND NOT (m.screen_name=:name AND p.harness=:harness AND p.host=:host) LIMIT 1"
)
# every room an agent with that id is or was in: who may be served the picture
PICTURE_ROOMS = text("SELECT DISTINCT room_id FROM memberships WHERE picture=:picture ORDER BY room_id")
# every room that agent is or was in, whose pages hear of a changed look, and whether it is in it now
AGENT_ROOMS = text(
    "SELECT r.name AS name, MAX(CASE WHEN m.left_at IS NULL THEN 1 ELSE 0 END) AS here"
    " FROM memberships m JOIN participants p ON p.id=m.participant_id"
    " JOIN rooms r ON r.id=m.room_id WHERE m.screen_name=:name"
    " AND p.harness=:harness AND p.host=:host GROUP BY r.id, r.name ORDER BY r.id"
)
CLAIMS_ELSEWHERE = text(
    "SELECT c.key, c.membership_id, m.screen_name, c.expires_at, c.note, c.room_id, p.host"
    " FROM claims c JOIN memberships m ON m.id=c.membership_id"
    " JOIN participants p ON p.id=m.participant_id"
    " WHERE c.key_norm=:key_norm AND c.room_id!=:room AND m.participant_id!=:participant"
    " AND c.expires_at>:now AND m.left_at IS NULL ORDER BY c.expires_at"
)
CLAIMS_PURGE = text(
    "DELETE FROM claims WHERE expires_at<=:now OR membership_id IN"
    " (SELECT id FROM memberships WHERE left_at IS NOT NULL)"
)
MEMBERSHIP_PARTICIPANT = text("SELECT participant_id FROM memberships WHERE id=:id")
CLAIM_INSERT = text(
    "INSERT INTO claims(room_id, key_norm, key, membership_id, expires_at, note)"
    " VALUES(:room, :key_norm, :key, :membership, :expires, :note)"
)
CLAIM_RENEW = text(
    "UPDATE claims SET expires_at=:expires, note=:note WHERE room_id=:room AND key_norm=:key_norm"
    " AND membership_id=:membership"
)
CLAIM_RELEASE = text(
    "DELETE FROM claims WHERE room_id=:room AND key_norm=:key_norm AND membership_id=:membership"
)
CLAIMS_DELETE_OF = text("DELETE FROM claims WHERE membership_id=:membership")
MEMBERSHIP_SET_HELD = text("UPDATE memberships SET held=:held, held_at=:at WHERE id=:id AND left_at IS NULL")
LISTEN_SPENT = text(
    "SELECT COALESCE(MAX(o.listen_wakes), 0) FROM memberships m JOIN memberships o"
    " ON o.room_id=m.room_id AND o.id!=m.id AND o.listen_call_id=:call"
    " AND (o.participant_id=m.participant_id OR o.screen_name=m.screen_name)"
    " WHERE m.id=:id"
)
# a call's cap is kept while the membership listens to the same call (SQLite's IS with a bind is Postgres's
# IS NOT DISTINCT FROM: listen_call_id is NULL before the first call)
_SET_LISTEN = (
    "UPDATE memberships SET listen=:on, listen_wakes=CASE WHEN listen_call_id {same} :call"
    " THEN listen_wakes ELSE :spent END, listen_call_id=:call"
    " WHERE id=:id AND left_at IS NULL AND EXISTS"
    " (SELECT 1 FROM meetings c WHERE c.id=:call AND c.room_id=memberships.room_id"
    " AND c.state!='ended')"
    " AND (:on=0 OR (CASE WHEN listen_call_id {same} :call THEN listen_wakes ELSE :spent END)<:limit)"
)
MEMBERSHIP_SET_LISTEN = PerEngine(
    sqlite=text(_SET_LISTEN.format(same="IS")),
    postgresql=text(_SET_LISTEN.format(same="IS NOT DISTINCT FROM")),
)
LISTEN_WAKE_COUNT = text(
    "UPDATE memberships SET listen_wakes=listen_wakes+1,"
    " listen=CASE WHEN listen_wakes+1>=:limit THEN 0 ELSE listen END"
    " WHERE id=:id AND listen=1"
)
MEMBERSHIP_LISTEN = text("SELECT listen FROM memberships WHERE id=:id")
MEMBERSHIP_SET_QUIET = text("UPDATE memberships SET quiet=:quiet WHERE id=:id AND left_at IS NULL")

# the room's coordinator (§50.2)
COORDINATOR_OF_ROOM = text(
    "SELECT rc.*, m.screen_name FROM room_coordinators rc JOIN memberships m ON m.id=rc.membership_id"
    " WHERE rc.room_id=:room AND m.left_at IS NULL"
)
COORDINATOR_ROOM_OF = text(
    "SELECT m.room_id FROM room_coordinators rc JOIN memberships m ON m.id=rc.membership_id"
    " WHERE rc.membership_id=:membership AND m.left_at IS NULL"
)
MEMBERSHIP_IN_ROOM = text("SELECT 1 FROM memberships WHERE id=:id AND room_id=:room AND left_at IS NULL")
COORDINATOR_DELETE_FOR = text(
    "DELETE FROM room_coordinators WHERE room_id=:room OR membership_id=:membership"
)
COORDINATOR_INSERT = text(
    "INSERT INTO room_coordinators(room_id, membership_id, actions, named_by, named_by_person, named_at)"
    " VALUES(:room, :membership, :actions, :named_by, :named_by_person, :now)"
)
COORDINATOR_CLEAR = text("DELETE FROM room_coordinators WHERE room_id=:room")
COORDINATOR_MOVE = text("UPDATE room_coordinators SET membership_id=:new WHERE membership_id=:old")
COORDINATOR_DELETE_OF = text("DELETE FROM room_coordinators WHERE membership_id=:membership")
COORDINATOR_USES = text(
    "SELECT ts FROM events WHERE kind='coordinator_command' AND membership_id=:membership AND ts>:since"
    " ORDER BY ts"
)
# nothing sets ``kicked`` any more (#1181): the column stays for old rows and is never read
MEMBERSHIP_END = text(
    "UPDATE memberships SET left_at=:now, left_reason=:reason WHERE id=:id AND left_at IS NULL"
)
DELIVERIES_REVOKE_OF = text(
    "UPDATE deliveries SET state='revoked' WHERE membership_id=:membership"
    " AND state IN ('pending','offered','in_context')"
)
BATCHES_CANCEL_OF = text(
    "UPDATE batches SET state='cancelled', expired_at=:now, expire_reason=:reason"
    " WHERE membership_id=:membership AND state='offered'"
)
DELIVERY_STATE_COUNTS = text(
    "SELECT state, COUNT(*) FROM deliveries WHERE membership_id=:membership GROUP BY state"
)

# a member's detail (the Inspector, §29): ids and times, never message text
MEMBER_TIMES = text(
    "SELECT m.joined_at, m.held_at, p.status_at, p.status_src, p.last_seen, p.last_say_at,"
    " (SELECT MAX(e.ts) FROM events e WHERE e.kind='pass' AND e.membership_id=m.id)"
    "   AS last_pass_at"
    " FROM memberships m JOIN participants p ON p.id=m.participant_id WHERE m.id=:id"
)
PENDING_DELIVERIES = text(
    "SELECT message_id, prio FROM deliveries WHERE membership_id=:membership AND state='pending'"
    " ORDER BY message_id LIMIT :n"
)


@functools.cache
def _member_timeline(kinds: int) -> TextClause:
    """``member_timeline``'s statement, for its ``kinds`` event kinds (numbered binds, as an IN list is)."""
    return text(
        "SELECT ts, kind, data, NULL AS mid, id AS ord FROM events"
        " WHERE membership_id=:membership AND ts>=:since"
        f" AND kind IN ({','.join(f':k{i}' for i in range(kinds))})"
        " UNION ALL"
        " SELECT ts, 'said', '{}', id, id FROM messages"
        " WHERE room_id=(SELECT room_id FROM memberships WHERE id=:membership)"
        "   AND sender_membership_id=:membership AND kind='chat' AND ts>=:since"
        " ORDER BY ts DESC, ord DESC LIMIT :n"
    )


@functools.cache
def _offer_senders(ids: int) -> TextClause:
    """``offer_senders``'s statement, for ``ids`` message ids (numbered binds, at most 20)."""
    return text(
        "SELECT d.prio, m.sender_name, m.sender_host FROM deliveries d"
        " JOIN messages m ON m.id=d.message_id"
        f" WHERE d.membership_id=:membership AND d.message_id IN ({','.join(f':k{i}' for i in range(ids))})"
        " ORDER BY d.message_id"
    )


BATCH_EXPIRY_COUNTS = text(
    "SELECT COALESCE(expire_reason, '?'), COUNT(*) FROM batches"
    " WHERE membership_id=:membership AND state='expired' GROUP BY expire_reason"
)
ACTIVE_MEMBERS_COUNT = text("SELECT COUNT(*) FROM memberships WHERE left_at IS NULL")

# a restart (§4): open offers expire, every session is offline until it is heard again
RECOVER_DELIVERIES = text("UPDATE deliveries SET state='pending', attempts=attempts+1 WHERE state='offered'")
RECOVER_BATCHES = text(
    "UPDATE batches SET state='expired', expired_at=:now, expire_reason='restart' WHERE state='offered'"
)
RECOVER_PARTICIPANTS = text(
    "UPDATE participants SET status='offline', status_at=:now, status_src="
    " CASE WHEN status='idle' OR status_src='restart:idle' THEN 'restart:idle' ELSE 'restart' END"
    " WHERE ended_at IS NULL"
)

# participants (a session, §49.3)
PARTICIPANT_BY_ID = text("SELECT * FROM participants WHERE id=:id")
PARTICIPANT_BY_KEY = text("SELECT * FROM participants WHERE harness=:harness AND session_key=:session_key")
# a cloud token's agents (#1064): its cloud sessions, by their key's prefix, that are in a room now
CLOUD_AGENTS_OF = text(
    "SELECT p.id AS participant_id, p.session_key AS session_key, r.name AS room FROM participants p"
    " JOIN memberships m ON m.participant_id=p.id AND m.left_at IS NULL JOIN rooms r ON r.id=m.room_id"
    " WHERE p.harness='cloud' AND p.ended_at IS NULL AND substr(p.session_key, 1, :n)=:prefix"
    " ORDER BY p.session_key, r.name"
)


# the cloud sessions behind some memberships (#1072): the key names the token
MEMBERSHIP_CLOUD_KEYS = (
    "SELECT m.id AS membership_id, p.session_key AS session_key FROM memberships m"
    " JOIN participants p ON p.id=m.participant_id WHERE p.harness='cloud' AND m.id IN ({ids})"
)
# the same by room, for what is named and not numbered (search hits, the usage page): newest membership last
ROOM_CLOUD_KEYS = (
    "SELECT m.room_id AS room_id, m.screen_name AS name, p.session_key AS session_key FROM memberships m"
    " JOIN participants p ON p.id=m.participant_id WHERE p.harness='cloud' AND m.room_id IN ({ids})"
    " ORDER BY m.id"
)
# the connector sign-in's host of several tokens at once (#1072)
TOKENS_SIGNED_IN_FROM = (
    "SELECT id, signed_in_from FROM agent_tokens WHERE cloud=1 AND signed_in_from IS NOT NULL"
    " AND id IN ({ids})"
)
_CLOUD_KEY_TOKEN = re.compile(r":token-([1-9][0-9]{0,17}):")  # ``adapters.cloud.TOKEN_SESSION_RE``'s token id


def _participant_values(fields: dict[str, Any]) -> dict[str, Any]:
    """A participant's fields as binds: a flag is the 0 or 1 its column holds (SQLite stored a bool as
    that already; Postgres's BIGINT column refuses a boolean)."""
    return {k: int(v) if isinstance(v, bool) else v for k, v in fields.items()}


@functools.cache
def _participant_insert(cols: tuple[str, ...]) -> TextClause:
    """A new participant with these columns, which ``Store._PARTICIPANT_COLS`` allowed (a bind each)."""
    return text(
        f"INSERT INTO participants({','.join(cols)}) VALUES({','.join(f':{c}' for c in cols)}) RETURNING id"
    )


@functools.cache
def _participant_update(cols: tuple[str, ...]) -> TextClause:
    """An update of these columns, which ``Store._PARTICIPANT_COLS`` allowed (each is its own bind)."""
    return text(f"UPDATE participants SET {', '.join(f'{c}=:{c}' for c in cols)} WHERE id=:id")


PARTICIPANT_SET_STATUS = text(
    "UPDATE participants SET status=:status, status_at=:now, status_src=:src,"
    " boundary_seq=boundary_seq+:bump WHERE id=:id"
)
PARTICIPANT_BUMP_BOUNDARY = text("UPDATE participants SET boundary_seq=boundary_seq+1 WHERE id=:id")
PARTICIPANTS_ACTIVE = text("SELECT * FROM participants WHERE ended_at IS NULL ORDER BY id")
PARTICIPANTS_JOINED = text(
    "SELECT * FROM participants p WHERE p.ended_at IS NULL AND EXISTS("
    " SELECT 1 FROM memberships m WHERE m.participant_id=p.id AND m.left_at IS NULL)"
    " ORDER BY p.id"
)
PARTICIPANT_END = text(
    "UPDATE participants SET ended_at=:now, status='offline', status_at=:now, status_src=:reason WHERE id=:id"
)

# memberships
# the look and the picture of the agent's newest membership in any room (#1281, §29.12): same name, harness
# and device
_NEWEST_OF_AGENT = (
    "(SELECT m.{} FROM memberships m JOIN participants p ON p.id=m.participant_id"
    "  JOIN participants me ON me.harness=p.harness AND me.host=p.host"
    "  WHERE me.id=:participant AND m.screen_name=:name ORDER BY m.id DESC LIMIT 1)"
)
# whose picture a new membership takes. An agent seen before: its newest membership's, NULL included. A new
# cloud agent: the newest one a cloud agent on its device has, only while every token of that device, revoked
# ones too, is one person's (none at all is no inheriting): a freed device name may be somebody else's now
_PICTURE_OF_NEW = (
    "CASE WHEN EXISTS"
    + _NEWEST_OF_AGENT.format("id")
    + " THEN "
    + _NEWEST_OF_AGENT.format("picture")
    + " ELSE"
    " (SELECT m.picture FROM memberships m JOIN participants p ON p.id=m.participant_id"
    "  JOIN participants me ON me.host=p.host"
    "  WHERE me.id=:participant AND me.harness='cloud' AND p.harness='cloud' AND m.picture IS NOT NULL"
    "  AND (SELECT COUNT(DISTINCT COALESCE(t.person_id, 0)) FROM agent_tokens t WHERE t.device=me.host)=1"
    "  ORDER BY m.id DESC LIMIT 1) END"
)
MEMBERSHIP_INSERT = text(
    "INSERT INTO memberships(room_id, participant_id, screen_name,"
    " joined_at, join_msg_id, join_code_hash, quiet, look, picture)"
    " VALUES(:room, :participant, :name, :now, :last, :code, :quiet, "
    + _NEWEST_OF_AGENT.format("look")
    + ", "
    + _PICTURE_OF_NEW
    + ") RETURNING id"
)
MEMBERSHIP_BY_ID = text("SELECT * FROM memberships WHERE id=:id")
# the version seen only rises (SQLite's two-argument MAX is a CASE on both)
MEMBERSHIP_RULES_SEEN = text(
    "UPDATE memberships SET rules_seen=CASE WHEN :version>rules_seen THEN :version ELSE rules_seen END"
    " WHERE id=:id AND left_at IS NULL"
)
MEMBERSHIP_ACTIVE = text(
    "SELECT * FROM memberships WHERE room_id=:room AND participant_id=:participant AND left_at IS NULL"
)
MEMBERSHIP_ACTIVE_BY_NAME = text(
    "SELECT * FROM memberships WHERE room_id=:room AND screen_name=:name AND left_at IS NULL"
)
MEMBERSHIPS_OF_PARTICIPANT = text(
    "SELECT * FROM memberships WHERE participant_id=:participant AND left_at IS NULL ORDER BY id"
)
MEMBERSHIP_LAST_ENDED = text(
    "SELECT * FROM memberships WHERE participant_id=:participant AND left_at IS NOT NULL"
    " ORDER BY left_at DESC, id DESC LIMIT 1"
)
MEMBERSHIPS_OF_ROOM = text("SELECT * FROM memberships WHERE room_id=:room AND left_at IS NULL ORDER BY id")
MEMBERSHIPS_ACTIVE = text("SELECT * FROM memberships WHERE left_at IS NULL ORDER BY id")
MEMBERSHIP_SET_JOIN_CODE = text(
    "UPDATE memberships SET join_code_hash=:code WHERE id=:id AND left_at IS NULL"
)
NAME_LAST_HOLDER = text(
    "SELECT * FROM memberships WHERE room_id=:room AND screen_name=:name AND participant_id<>:participant"
    " AND (left_at IS NULL OR left_at>=:since) ORDER BY joined_at DESC, id DESC LIMIT 1"
)
NAME_USED_BY_OTHER = text(
    "SELECT 1 FROM memberships WHERE room_id=:room AND screen_name=:name AND participant_id<>:participant"
    " AND (left_at IS NULL OR left_at>=:since) LIMIT 1"
)


# ---- agent tokens, MCP sessions, listener keys, OAuth clients, icons, settings, webhooks, files and
# whiteboards, ported (#1027)
# NULL person_id is the owner: ``IS ?`` is two statements, since Postgres can't type a bind only compared
# with NULL. A live device name or a hash held already is no row (``agent_tokens_device``, the unique hash)
AGENT_TOKEN_INSERT = text(
    "INSERT INTO agent_tokens(person_id, device, token_hash, created_at, via, client_name, cloud,"
    " signed_in_from)"
    " VALUES(:person, :device, :token_hash, :now, :via, :client_name, :cloud, :signed_in_from)"
    " ON CONFLICT DO NOTHING RETURNING *"
)
AGENT_TOKEN_BY_ID = text("SELECT * FROM agent_tokens WHERE id=:id")
AGENT_TOKENS_OF_OWNER = text(
    "SELECT * FROM agent_tokens WHERE person_id IS NULL AND revoked_at IS NULL ORDER BY created_at, id"
)
AGENT_TOKENS_OF = text(
    "SELECT * FROM agent_tokens WHERE person_id=:person AND revoked_at IS NULL ORDER BY created_at, id"
)
AGENT_TOKEN_FOR_DEVICE = text("SELECT * FROM agent_tokens WHERE device=:device AND revoked_at IS NULL")
AGENT_TOKEN_BY_HASH = text("SELECT * FROM agent_tokens WHERE token_hash=:token_hash AND revoked_at IS NULL")
AGENT_TOKEN_REVOKE_OWNER = text(
    "UPDATE agent_tokens SET revoked_at=:now WHERE id=:id AND person_id IS NULL AND revoked_at IS NULL"
)
AGENT_TOKEN_REVOKE_OF = text(
    "UPDATE agent_tokens SET revoked_at=:now WHERE id=:id AND person_id=:person AND revoked_at IS NULL"
)
AGENT_TOKEN_REVOKE_ID = text("UPDATE agent_tokens SET revoked_at=:now WHERE id=:id AND revoked_at IS NULL")
AGENT_TOKEN_USED = text("UPDATE agent_tokens SET last_used_at=:now WHERE id=:id AND revoked_at IS NULL")
AGENT_TOKEN_LIVE = text("SELECT 1 FROM agent_tokens WHERE id=:id AND revoked_at IS NULL")

# ---- MCP sessions a restart reopens (§49.2)
MCP_SESSIONS_DELETE_TOKEN = text("DELETE FROM mcp_sessions WHERE token_id=:token")
# a cloud agent's routine wake (§49.17, #1060): one row a live cloud token, gone with the token
ROUTINE_WAKE_DELETE_TOKEN = text("DELETE FROM routine_wakes WHERE token_id=:token")
ROUTINE_WAKE_DELETE_AGENT = text("DELETE FROM routine_wakes WHERE token_id=:token AND name=:name")
ROUTINE_WAKES_DELETE_OF = text(
    "DELETE FROM routine_wakes WHERE token_id IN (SELECT id FROM agent_tokens WHERE person_id=:person)"
)
ROUTINE_WAKE_GET = text("SELECT * FROM routine_wakes WHERE token_id=:token AND name=:name")
ROUTINE_WAKES_OF_TOKEN = text("SELECT * FROM routine_wakes WHERE token_id=:token ORDER BY name")
ROUTINE_WAKES_LIVE = text(
    "SELECT w.*, t.device AS device FROM routine_wakes w JOIN agent_tokens t ON t.id=w.token_id"
    " WHERE t.revoked_at IS NULL AND t.cloud=1 ORDER BY w.token_id, w.name"
)
ROUTINE_WAKE_TOKEN_OF = text(
    "SELECT 1 FROM agent_tokens WHERE id=:token AND revoked_at IS NULL AND cloud=1 AND person_id=:person"
)
ROUTINE_WAKE_TOKEN_OF_OWNER = text(
    "SELECT 1 FROM agent_tokens WHERE id=:token AND revoked_at IS NULL AND cloud=1 AND person_id IS NULL"
)
ROUTINE_WAKE_UPSERT = text(
    "INSERT INTO routine_wakes(token_id, name, routine_id, secret, saved_at)"
    " VALUES(:token, :name, :routine, :secret, :now)"
    " ON CONFLICT(token_id, name) DO UPDATE SET routine_id=excluded.routine_id, secret=excluded.secret,"
    " saved_at=excluded.saved_at, broken=NULL, last_at=NULL, last_result=NULL"
)
ROUTINE_WAKE_TRIED = text(
    "UPDATE routine_wakes SET last_at=:now, last_result=:result, broken=:broken,"
    " fired_at=CASE WHEN :fired=1 THEN :now ELSE fired_at END,"
    " fired_through=CASE WHEN :fired=1 AND :message>fired_through THEN :message ELSE fired_through END"
    " WHERE token_id=:token AND name=:name AND routine_id=:routine AND secret=:secret"
)
MCP_SESSIONS_DELETE_IDLE = text("DELETE FROM mcp_sessions WHERE opened_at < :before")
# all but the token's newest ``keep``: SQLite's LIMIT -1 is Postgres's LIMIT ALL
MCP_SESSIONS_DELETE_OLDEST = PerEngine(
    sqlite=text(
        "DELETE FROM mcp_sessions WHERE token_id=:token AND sid_hash IN (SELECT sid_hash FROM mcp_sessions"
        " WHERE token_id=:token ORDER BY opened_at DESC, sid_hash LIMIT -1 OFFSET :skip)"
    ),
    postgresql=text(
        "DELETE FROM mcp_sessions WHERE token_id=:token AND sid_hash IN (SELECT sid_hash FROM mcp_sessions"
        " WHERE token_id=:token ORDER BY opened_at DESC, sid_hash LIMIT ALL OFFSET :skip)"
    ),
)
# what INSERT OR REPLACE did: every column of the row with that key is the new one (nothing references
# mcp_sessions, so the replace's delete removed nothing else)
MCP_SESSION_PUT = text(
    "INSERT INTO mcp_sessions(token_id, sid_hash, client_name, client_version, protocol, opened_at)"
    " VALUES(:token, :sid_hash, :name, :version, :protocol, :now)"
    " ON CONFLICT(token_id, sid_hash) DO UPDATE SET client_name=excluded.client_name,"
    " client_version=excluded.client_version, protocol=excluded.protocol, opened_at=excluded.opened_at"
)
MCP_SESSION_DELETE_STALE = text(
    "DELETE FROM mcp_sessions WHERE token_id=:token AND sid_hash=:sid_hash AND opened_at < :before"
)
MCP_SESSION = text("SELECT * FROM mcp_sessions WHERE token_id=:token AND sid_hash=:sid_hash")
MCP_SESSION_REOPENED = text(
    "UPDATE mcp_sessions SET opened_at=:now, protocol=:protocol WHERE token_id=:token AND sid_hash=:sid_hash"
    " AND EXISTS(SELECT 1 FROM agent_tokens WHERE id=:token AND revoked_at IS NULL)"
)
MCP_SESSION_FORGET = text("DELETE FROM mcp_sessions WHERE token_id=:token AND sid_hash=:sid_hash")

# ---- listener keys (§49.11)
LISTENER_KEY_HOLDER = text("SELECT token_id FROM listener_keys WHERE key_hash=:key_hash")
LISTENER_KEY_RECLAIM = text(
    "UPDATE listener_keys SET last_used_at=:now,"
    " harness=CASE WHEN harness='unknown' THEN :harness ELSE harness END WHERE key_hash=:key_hash"
)
LISTENER_KEYS_DELETE_IDLE = text("DELETE FROM listener_keys WHERE last_used_at < :before")
# the token's oldest keys past :skip, but never the one that a session in a room now used last: it is all that
# wakes that session, and runs that come and go on the same sign-in would push it out. The session is known by
# what its join recorded (§49.3): its harness, the token's device and its id. A key that is for no session
# yet needs the NULL test, since IN answers NULL for it and NOT of that would spare it too
_LISTENER_KEYS_DELETE_OLDEST = (
    "DELETE FROM listener_keys WHERE id IN (SELECT k.id FROM listener_keys k"
    " JOIN agent_tokens t ON t.id=k.token_id WHERE k.token_id=:token AND NOT (k.session_id IS NOT NULL"
    " AND (k.harness, t.device, k.session_id) IN (SELECT p.harness, p.host, p.session_id"
    " FROM memberships m JOIN participants p ON p.id=m.participant_id WHERE m.left_at IS NULL)"
    " AND NOT EXISTS (SELECT 1 FROM listener_keys n WHERE n.token_id=k.token_id AND n.harness=k.harness"
    " AND n.session_id=k.session_id AND (n.last_used_at, n.id)>(k.last_used_at, k.id)))"
    " ORDER BY k.last_used_at DESC, k.id DESC LIMIT {no_limit} OFFSET :skip)"
)
LISTENER_KEYS_DELETE_OLDEST = PerEngine(
    sqlite=text(_LISTENER_KEYS_DELETE_OLDEST.format(no_limit="-1")),
    postgresql=text(_LISTENER_KEYS_DELETE_OLDEST.format(no_limit="ALL")),
)
LISTENER_KEY_INSERT = text(
    "INSERT INTO listener_keys(token_id, key_hash, created_at, last_used_at, harness)"
    " VALUES(:token, :key_hash, :now, :now, :harness)"
)
LISTENER_KEY = text("SELECT * FROM listener_keys WHERE key_hash=:key_hash")
LISTENER_KEY_USED = text("UPDATE listener_keys SET last_used_at=:now WHERE id=:id")
LISTENER_KEY_BIND = text("UPDATE listener_keys SET session_id=:session WHERE id=:id AND session_id IS NULL")
LISTENER_KEY_SESSION = text("SELECT session_id FROM listener_keys WHERE id=:id")
LISTENER_KEY_NAME_SESSION = text(
    "UPDATE listener_keys SET session_id=:session, last_used_at=:now"
    " WHERE token_id=:token AND key_hash=:key_hash"
    " AND harness='claude' AND (session_id IS NULL OR session_id != :session)"
)
LISTENER_KEY_NAME_CODEX_SESSION = text(
    "UPDATE listener_keys SET session_id=:session, last_used_at=:now"
    " WHERE token_id=:token AND key_hash=:key_hash AND harness='codex' AND session_id IS NULL"
)

# ---- OAuth clients (§49.9)
OAUTH_CLIENTS_DELETE_OLD = text("DELETE FROM oauth_clients WHERE created_at < :before")
# all but the newest ``keep``: SQLite breaks a tie of one instant by rowid, the order they came in;
# Postgres has no rowid, and its client_id does (clients in one instant are a test's fake clock)
OAUTH_CLIENTS_DELETE_OLDEST = PerEngine(
    sqlite=text(
        "DELETE FROM oauth_clients WHERE client_id IN (SELECT client_id FROM oauth_clients"
        " ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET :skip)"
    ),
    postgresql=text(
        "DELETE FROM oauth_clients WHERE client_id IN (SELECT client_id FROM oauth_clients"
        " ORDER BY created_at DESC, client_id DESC LIMIT ALL OFFSET :skip)"
    ),
)
OAUTH_CLIENT_INSERT = text(
    "INSERT INTO oauth_clients(client_id, client_name, redirect_uris, created_at)"
    " VALUES(:client_id, :client_name, :redirect_uris, :now)"
)
OAUTH_CLIENT = text("SELECT * FROM oauth_clients WHERE client_id=:client_id")
OAUTH_CLIENTS_COUNT = text("SELECT COUNT(*) FROM oauth_clients")

# ---- agent avatars (§29.11): the bytes are a BLOB, Postgres's bytea
AGENT_ICON_SET = text(
    "INSERT INTO agent_icons(harness, scheme, mime, data, width, height, sha256, updated_at)"
    " VALUES(:harness, :scheme, :mime, :data, :width, :height, :sha256, :now)"
    " ON CONFLICT(harness, scheme) DO UPDATE SET mime=excluded.mime,"
    " data=excluded.data, width=excluded.width, height=excluded.height,"
    " sha256=excluded.sha256, updated_at=excluded.updated_at"
)
AGENT_ICON = text("SELECT *, length(data) AS size FROM agent_icons WHERE harness=:harness AND scheme=:scheme")
AGENT_ICONS = text(
    "SELECT harness, scheme, mime, width, height, length(data) AS size, sha256, updated_at FROM agent_icons"
)
AGENT_ICON_RESET = text("DELETE FROM agent_icons WHERE harness=:harness")

# ---- an agent's own picture (§29.12): agent_icons' shape, keyed by the picture's id in the harness's place
AGENT_PICTURE_SET = text(
    "INSERT INTO agent_pictures(picture, scheme, mime, data, width, height, sha256, updated_at)"
    " VALUES(:picture, :scheme, :mime, :data, :width, :height, :sha256, :now)"
    " ON CONFLICT(picture, scheme) DO UPDATE SET mime=excluded.mime,"
    " data=excluded.data, width=excluded.width, height=excluded.height,"
    " sha256=excluded.sha256, updated_at=excluded.updated_at"
)
_PICTURE_META = (
    "SELECT picture AS harness, scheme, mime, width, height, length(data) AS size, sha256, updated_at"
    " FROM agent_pictures"
)
# every file of one id under another, but the scheme about to be uploaded
AGENT_PICTURE_COPY = text(
    "INSERT INTO agent_pictures(picture, scheme, mime, data, width, height, sha256, updated_at)"
    " SELECT CAST(:new AS TEXT), scheme, mime, data, width, height, sha256, updated_at"
    " FROM agent_pictures WHERE picture=:picture AND scheme<>:scheme"
)
AGENT_PICTURE = text(
    "SELECT picture AS harness, *, length(data) AS size FROM agent_pictures"
    " WHERE picture=:picture AND scheme=:scheme"
)
AGENT_PICTURES = text(f"{_PICTURE_META} ORDER BY picture, scheme DESC")
AGENT_PICTURES_OF = text(f"{_PICTURE_META} WHERE picture=:picture ORDER BY scheme DESC")
AGENT_PICTURE_COUNT = text("SELECT COUNT(DISTINCT picture) FROM agent_pictures")
# only a file no membership refers to (§29.12)
AGENT_PICTURE_DROP = text(
    "DELETE FROM agent_pictures WHERE picture=:picture"
    " AND NOT EXISTS (SELECT 1 FROM memberships WHERE picture=:picture)"
)

# ---- broker settings
SETTING_GET = text("SELECT value FROM broker_settings WHERE key=:key")
SETTING_SET = text(
    "INSERT INTO broker_settings(key, value) VALUES(:key, :value)"
    " ON CONFLICT(key) DO UPDATE SET value=excluded.value"
)
SETTING_DELETE = text("DELETE FROM broker_settings WHERE key=:key")
SETTINGS_WITH_PREFIX = text(
    "SELECT key, value FROM broker_settings WHERE substr(key, 1, :n) = :prefix ORDER BY key"
)
SETTINGS_DELETE_PREFIX = text("DELETE FROM broker_settings WHERE substr(key, 1, :n) = :prefix")
SETTING_INSERT = text("INSERT INTO broker_settings(key, value) VALUES(:key, :value)")

# ---- a person's webhook (§62.4)
WEBHOOK_GET = text("SELECT * FROM webhooks WHERE person=:person")
WEBHOOK_PEOPLE = text("SELECT person FROM webhooks ORDER BY person")
WEBHOOK_IDS = text("SELECT id FROM webhooks")
WEBHOOK_THERE = text("SELECT 1 FROM webhooks WHERE person=:person")
PERSON_ACTIVE = text("SELECT 1 FROM people WHERE id=:id AND removed_at IS NULL")
# a lane's columns are named by the lane, first or second (never a caller's text: _webhook_lane)
WEBHOOK_STATUS_SET = {
    p: text(f"UPDATE webhooks SET {p}_at=:at, {p}_ok=:ok, {p}_error=:error WHERE id=:id AND {p}_gen=:gen")
    for p in ("first", "second")
}
WEBHOOK_LANE_LIVE = {
    p: text(f"SELECT 1 FROM webhooks WHERE id=:id AND {p}_gen=:gen") for p in ("first", "second")
}
WEBHOOK_SENT_KEYS = text("SELECT key FROM webhook_sent WHERE webhook=:webhook AND lane=:lane ORDER BY key")
WEBHOOK_SENT_DELETE = text("DELETE FROM webhook_sent WHERE webhook=:webhook AND lane=:lane AND key=:key")
WEBHOOK_SENT_ADD = {
    p: text(
        "INSERT INTO webhook_sent(webhook, lane, key, at) SELECT :webhook, :lane, :key, :at"
        f" WHERE EXISTS(SELECT 1 FROM webhooks WHERE id=:webhook AND {p}_gen=:gen)"
    )
    for p in ("first", "second")
}
WEBHOOK_SENT_DELETE_OF = text(
    "DELETE FROM webhook_sent WHERE webhook IN (SELECT id FROM webhooks WHERE person=:person)"
)
WEBHOOK_DELETE = text("DELETE FROM webhooks WHERE person=:person")


@functools.cache
def _webhook_update(sets: tuple[str, ...], where: str) -> TextClause:
    """``webhook_set``'s UPDATE: its ``SET`` terms and ``WHERE``, this module's own literals (never a
    caller's text), so there are a few dozen at most."""
    return text(f"UPDATE webhooks SET {', '.join(sets)} WHERE {where}")


@functools.cache
def _webhook_insert(cols: tuple[str, ...]) -> TextClause:
    """``webhook_set``'s INSERT of these columns (this module's literals), each bound by its own name."""
    return text(f"INSERT INTO webhooks({', '.join(cols)}) VALUES({', '.join(':' + c for c in cols)})")


# ---- files and their grants (§53)
FILE_INSERT = text(
    "INSERT INTO files(id, room_id, name, size, sha256, content_type, uploader_name,"
    " uploader_kind, message_id, state, created_at, stored_at)"
    " VALUES(:id, :room, :name, :size, :sha256, :content_type, :uploader_name,"
    " :uploader_kind, :message, :state, :created_at, :stored_at)"
)
FILE_GET = text("SELECT * FROM files WHERE id=:id")
# SQLite's DESC puts a NULL stored_at last and Postgres's first: NULLS LAST says SQLite's on both
STORED_FILE_NAMED = text(
    "SELECT * FROM files WHERE room_id=:room AND name=:name AND state='stored'"
    " ORDER BY stored_at DESC NULLS LAST, created_at DESC LIMIT 1"
)
BACKUP_FILES = text("SELECT id, size, sha256 FROM files WHERE state='stored' ORDER BY id LIMIT :n")
FILE_IDS_OF_ROOM = text("SELECT id FROM files WHERE room_id=:room")
ROOM_STORED_BYTES = text("SELECT COALESCE(SUM(size), 0) FROM files WHERE room_id=:room AND state='stored'")
STORED_FILE_BYTES = text("SELECT COALESCE(SUM(size), 0) FROM files WHERE state='stored'")
GRANT_INSERT = text(
    "INSERT INTO file_grants(token_hash, file_id, kind, expires_at, membership_id)"
    " VALUES(:token_hash, :file, :kind, :expires_at, :membership)"
)
GRANT_GET = text("SELECT * FROM file_grants WHERE token_hash=:token_hash")
GRANT_USE = text("UPDATE file_grants SET used_at=:used_at WHERE token_hash=:token_hash AND used_at IS NULL")
FILE_BIND = text("UPDATE files SET message_id=:message WHERE id=:id AND room_id=:room AND message_id IS NULL")
FILE_RENAME = text("UPDATE files SET name=:name WHERE id=:id")
FILE_MARK_STORED = text(
    "UPDATE files SET state='stored', size=:size, sha256=:sha256, content_type=:content_type,"
    " stored_at=:stored_at WHERE id=:id AND state='pending'"
)
GRANTS_DELETE_OF_FILE = text("DELETE FROM file_grants WHERE file_id=:file")
FILE_DELETE = text("DELETE FROM files WHERE id=:id")
FILES_FOR_SWEEP = text(
    "SELECT f.*, (SELECT MIN(g.expires_at) FROM file_grants g"
    " WHERE g.file_id=f.id AND g.kind='upload') AS upload_expires_at"
    " FROM files f WHERE f.state IN ('pending', 'stored')"
)
GRANTS_DELETE_EXPIRED = text("DELETE FROM file_grants WHERE expires_at<=:now AND kind='download'")
# an IN list is numbered binds, one statement a count (§4.1); a longer list is read in parts of this
FILES_BY_MESSAGE_CHUNK = 100


@functools.cache
def _files_by_message(n: int) -> TextClause:
    """The files of ``n`` messages (at most ``FILES_BY_MESSAGE_CHUNK``)."""
    return text(f"SELECT * FROM files WHERE message_id IN ({','.join(f':m{i}' for i in range(n))})")


REPORT_CODEX_HOLDS = text("SELECT COUNT(*) FROM events WHERE kind='codex_hold' AND ts>=:since AND ts<=:until")

# ---- a room's whiteboard (§56)
BOARD_LOAD = text("SELECT seq, elements FROM room_boards WHERE room_id=:room")
BOARD_CHANGES = text(
    "SELECT seq, actor, at, ids, n FROM room_board_changes WHERE room_id=:room ORDER BY seq, id"
)
BOARD_PUT = text(
    "INSERT INTO room_boards(room_id, seq, elements, updated_at) VALUES(:room, :seq, :elements, :now)"
    " ON CONFLICT(room_id) DO UPDATE SET seq=excluded.seq, elements=excluded.elements,"
    " updated_at=excluded.updated_at"
)
BOARD_CHANGE_ADD = text(
    "INSERT INTO room_board_changes(room_id, seq, actor, at, ids, n)"
    " VALUES(:room, :seq, :actor, :now, :ids, :n)"
)
BOARD_CHANGES_TRIM = text(
    "DELETE FROM room_board_changes WHERE room_id=:room AND id NOT IN ("
    "SELECT id FROM room_board_changes WHERE room_id=:room ORDER BY seq DESC, id DESC LIMIT :keep)"
)


# ---- the delivery engine: deliveries, batches and offers, ported (#1027)
# a delivery joined to its message, as the engine reads it (§8): a reply to this member's own message
# addresses it, like an @mention (#137). SQLite's COALESCE of a comparison is a CASE here, which both
# engines type (Postgres's comparison is a boolean, which COALESCE won't mix with 0)
_ITEM_COLS = (
    "SELECT d.membership_id, d.message_id, d.prio, d.mentioned, d.state, d.batch_id,"
    " d.attempts, d.notified_at, d.redelivered, d.reminders, d.in_context_at,"
    " m.ts, m.sender_name, m.sender_kind,"
    " m.sender_harness, m.text, m.reply_to, m.mentions, m.sender_host, m.meeting_id,"
    " CASE WHEN (SELECT r.sender_membership_id FROM messages r WHERE r.id=m.reply_to)"
    "   = d.membership_id THEN 1 ELSE 0 END AS reply_to_me"
)
_ITEM_FROM = " FROM deliveries d JOIN messages m ON m.id=d.message_id"
_ITEM_SQL = _ITEM_COLS + _ITEM_FROM
ITEMS_PENDING = text(
    _ITEM_SQL + " WHERE d.membership_id=:membership AND d.state='pending' ORDER BY d.message_id"
)
# system notices are not chat an agent was composing against. A meeting line is, and so is any kind this
# code doesn't know: it makes the say stale (fail closed)
ITEMS_VISIBLE_SINCE = text(
    _ITEM_SQL + " WHERE d.membership_id=:membership AND d.message_id>:since AND m.kind='chat'"
    " AND m.sender_kind != 'system' ORDER BY d.message_id LIMIT :n"
)
ANSWERS_TO = text(
    "SELECT n.id, n.ts, n.sender_name, n.reply_to, n.mentions, d.in_context_at"
    " FROM messages n JOIN deliveries d"
    "   ON d.membership_id=n.sender_membership_id AND d.message_id=:question"
    " WHERE n.room_id=:room AND n.id>:question AND n.kind='chat' AND n.sender_kind='agent'"
    " AND n.sender_membership_id<>:not_membership ORDER BY n.id LIMIT :n"
)
ITEMS_OF_BATCH = text(_ITEM_SQL + " WHERE d.batch_id=:batch ORDER BY d.message_id")
DELIVERY_STATE = text("SELECT state FROM deliveries WHERE membership_id=:membership AND message_id=:message")
DELIVERIES_OF = text("SELECT * FROM deliveries WHERE membership_id=:membership ORDER BY message_id")
UNHANDLED_PRIORITY = text(
    "SELECT COUNT(*) FROM deliveries WHERE membership_id=:membership AND state='in_context' AND prio>=1"
)
# SQLite's COALESCE(comparison, 0) under OR is the comparison itself: NULL is false in a WHERE on both
QUESTION_BATCH = text(
    "SELECT b.id FROM batches b WHERE b.membership_id=:membership AND b.id=("
    " SELECT MAX(id) FROM batches WHERE membership_id=:membership) AND EXISTS ("
    " SELECT 1 FROM deliveries d JOIN messages m ON m.id=d.message_id"
    " WHERE d.batch_id=b.id AND (d.mentioned=1 OR (SELECT r.sender_membership_id"
    "   FROM messages r WHERE r.id=m.reply_to)=d.membership_id))"
)
BATCH_HAS_MESSAGE = text("SELECT 1 FROM deliveries WHERE batch_id=:batch AND message_id=:message")
LAST_BATCH = text(
    "SELECT b.id FROM batches b WHERE b.membership_id=:membership AND b.id=("
    " SELECT MAX(id) FROM batches WHERE membership_id=:membership)"
)
LISTENED_CALL_LINES = text(
    "SELECT m.text FROM deliveries d JOIN messages m ON m.id=d.message_id"
    " JOIN memberships mb ON mb.id=d.membership_id"
    " WHERE d.batch_id=:batch AND mb.listen=1 AND mb.listen_call_id IS NOT NULL"
    " AND m.sender_kind='meeting' AND m.meeting_id=mb.listen_call_id ORDER BY m.id"
)
EXPIRED_REPLY_HANDLED = text(
    "UPDATE deliveries SET state='handled', in_context_at=:now, handled_at=:now"
    " WHERE membership_id=:membership AND message_id=:message AND state='pending'"
    " AND attempts>0 AND offered_inline=1 AND notified_at IS NULL AND in_context_at IS NULL AND prio=2"
)
DELIVERIES_HANDLED = text(
    "UPDATE deliveries SET state='handled', handled_at=:now WHERE membership_id=:membership"
    " AND state='in_context'"
)
DELIVERIES_STUBS_ANSWERED = text(
    "UPDATE deliveries SET reminders=:done WHERE membership_id=:membership AND state='pending'"
    " AND notified_at IS NOT NULL AND mentioned=1 AND reminders<>:done"
)
DELIVERY_HANDLED = text(
    "UPDATE deliveries SET state='handled', handled_at=:now WHERE membership_id=:membership"
    " AND message_id=:message AND state='in_context'"
)
ITEMS_IN_CONTEXT = text(
    _ITEM_SQL + " WHERE d.membership_id=:membership AND d.state='in_context' ORDER BY d.message_id"
)
ITEMS_REACHED = text(
    _ITEM_SQL + " WHERE d.membership_id=:membership AND (d.state='in_context'"
    " OR (d.state='pending' AND d.notified_at IS NOT NULL)) ORDER BY d.message_id"
)
ITEMS_REACHED_BY_OTHERS = text(
    _ITEM_COLS
    + ", mm.screen_name AS addressee_name"
    + _ITEM_FROM
    + " JOIN memberships mm ON mm.id=d.membership_id"
    " WHERE m.room_id=:room AND m.sender_membership_id=:membership AND m.kind='chat'"
    " AND d.membership_id<>:membership AND mm.left_at IS NULL"
    " AND (d.state='in_context' OR (d.state='pending' AND d.notified_at IS NOT NULL))"
    " ORDER BY m.id, mm.screen_name"
)
DELIVERY_REQUEUE = text(
    "UPDATE deliveries SET state='pending', batch_id=NULL, notified_at=NULL,"
    " redelivered=CASE WHEN :redeliver=1 THEN 1 ELSE redelivered END"
    " WHERE membership_id=:membership AND message_id=:message AND state='in_context'"
)
MEMBERSHIPS_WITH_PENDING = text(
    "SELECT DISTINCT d.membership_id FROM deliveries d JOIN memberships m"
    " ON m.id=d.membership_id WHERE d.state='pending' AND m.left_at IS NULL"
)
# the watchdog's tick (§8.5): active members first, then their open deliveries by index. SQLite's CROSS
# JOIN and INDEXED BY fix that plan; Postgres has neither, and plans the join itself
_WATCH = (
    _ITEM_COLS
    + " FROM memberships mm {join} ON d.membership_id=mm.id AND d.state IN ('in_context','pending')"
    " JOIN messages m ON m.id=d.message_id"
    " WHERE mm.left_at IS NULL AND d.mentioned=1 AND d.reminders<:done"
    " AND ((d.state='in_context' AND d.in_context_at<=:before)"
    "   OR (d.state='pending' AND d.notified_at IS NOT NULL AND d.notified_at<=:before))"
    " ORDER BY d.membership_id, d.message_id"
)
WATCH_ITEMS = PerEngine(
    sqlite=text(_WATCH.format(join="CROSS JOIN deliveries d INDEXED BY deliveries_open")),
    postgresql=text(_WATCH.format(join="JOIN deliveries d")),
)
LAST_ANSWER_AT = text(
    "SELECT MAX(t) FROM ("
    " SELECT MAX(ts) AS t FROM messages WHERE sender_membership_id=:membership AND kind='chat'"
    " UNION ALL"
    " SELECT MAX(ts) AS t FROM events WHERE kind='pass' AND membership_id=:membership) AS a"
)
WATCHDOG_REQUEUE = text(
    "UPDATE deliveries SET state='pending', batch_id=NULL, notified_at=NULL,"
    " reminders=reminders+1 WHERE membership_id=:membership AND message_id=:message AND reminders<:below"
    " AND (state='in_context' OR (state='pending' AND notified_at IS NOT NULL))"
)
WATCHDOG_DONE_SET = text(
    "UPDATE deliveries SET reminders=CASE WHEN :keep=1 THEN reminders+:done ELSE :done END,"
    " redelivered=CASE WHEN :keep=1 THEN 1 ELSE redelivered END,"
    " notified_at=CASE WHEN state='in_context' THEN :now ELSE notified_at END,"
    " batch_id=CASE WHEN state='in_context' THEN NULL ELSE batch_id END,"
    " state=CASE WHEN state='in_context' THEN 'pending' ELSE state END"
    " WHERE membership_id=:membership AND message_id=:message AND reminders<:done"
    " AND (state='in_context' OR (state='pending' AND notified_at IS NOT NULL))"
)
# a batch is made for an active membership only, and its room's budget is the one it spends
BATCH_MEMBERSHIP = text("SELECT room_id, left_at FROM memberships WHERE id=:id")
BATCH_INSERT = text(
    "INSERT INTO batches(membership_id, path, kind, wake_kind, wake_reason, budget_counted, created_at)"
    " VALUES(:membership, :path, :kind, :wake_kind, :wake_reason, :counted, :now) RETURNING id"
)
DELIVERY_OFFER = text(
    "UPDATE deliveries SET state='offered', batch_id=:batch, offered_inline=:inline"
    " WHERE membership_id=:membership AND message_id=:message AND state='pending'"
)
MEMBERSHIP_PEER_BOUNDARY = text("UPDATE memberships SET peer_batch_boundary=:boundary WHERE id=:id")
# SQLite's two-argument MAX is Postgres's GREATEST: a CASE is both's (the column is NOT NULL)
MEMBERSHIP_PEER_BOUNDARY_RAISE = text(
    "UPDATE memberships SET peer_batch_boundary=CASE WHEN peer_batch_boundary>:boundary"
    " THEN peer_batch_boundary ELSE :boundary END WHERE id=:id"
)
BATCH_BY_ID = text("SELECT * FROM batches WHERE id=:id")


@functools.cache
def _offered_batches(membership: bool, paths: int | None) -> TextClause:
    """``offered_batches``'s statement: one member's or everyone's, of ``paths`` paths (None: any)."""
    sql = "SELECT * FROM batches WHERE state='offered'"
    if membership:
        sql += " AND membership_id=:membership"
    if paths is not None:
        sql += f" AND path IN ({','.join(f':p{i}' for i in range(paths))})"
    return text(sql + " ORDER BY id")


INFLIGHT_OFFER = text("SELECT 1 FROM batches WHERE membership_id=:membership AND state='offered' LIMIT 1")
BATCH_POSTED = text("UPDATE batches SET posted_at=:t WHERE id=:id AND posted_at IS NULL")
BATCH_SET_TIME = {
    col: text(f"UPDATE batches SET {col}=:t WHERE id=:id AND {col} IS NULL")
    for col in ("turn_start_at", "first_action_at", "posted_at")
}
BATCH_CONFIRM = text(
    "UPDATE batches SET state='confirmed', confirmed_at=:now, evidence=:evidence WHERE id=:id"
)
# inline chatter: straight to handled; other inline items: in context
BATCH_CONFIRM_CHATTER = text(
    "UPDATE deliveries SET state='handled', in_context_at=:now, handled_at=:now"
    " WHERE batch_id=:batch AND state='offered' AND offered_inline=1 AND prio=0"
)
BATCH_CONFIRM_INLINE = text(
    "UPDATE deliveries SET state='in_context', in_context_at=:now"
    " WHERE batch_id=:batch AND state='offered' AND offered_inline=1"
)
# texts cut to fit: shown in part, so in context too; pending, so read() shows the rest
BATCH_CONFIRM_CUT = text(
    "UPDATE deliveries SET state='pending', notified_at=:now, in_context_at=:now, batch_id=NULL"
    " WHERE batch_id=:batch AND state='offered' AND offered_inline=2"
)
# stubs: the agent was told to read(); they stay pending, pull-only
BATCH_CONFIRM_STUBS = text(
    "UPDATE deliveries SET state='pending', notified_at=:now, batch_id=NULL"
    " WHERE batch_id=:batch AND state='offered'"
)
BATCH_EXPIRE = text("UPDATE batches SET state='expired', expired_at=:now, expire_reason=:reason WHERE id=:id")
BATCH_EXPIRE_DELIVERIES = text(
    "UPDATE deliveries SET state='pending', batch_id=NULL, attempts=attempts+1"
    " WHERE batch_id=:batch AND state='offered'"
)
FIRST_OPEN_DELIVERY = text(
    "SELECT MIN(message_id) FROM deliveries WHERE membership_id=:membership"
    " AND state IN ('pending','offered')"
)
LAST_DELIVERY = text("SELECT MAX(message_id) FROM deliveries WHERE membership_id=:membership")
LAST_DELIVERY_BEFORE = text(
    "SELECT MAX(message_id) FROM deliveries WHERE membership_id=:membership AND message_id<:before"
)
# the cursor only moves forward (SQLite's two-argument MAX as a CASE; cursor_id is NOT NULL)
MEMBERSHIP_CURSOR = text(
    "UPDATE memberships SET cursor_id=CASE WHEN cursor_id>:top THEN cursor_id ELSE :top END WHERE id=:id"
)


# ---- review boards, usage and the report, ported (#1027)
# a board's events name it in their JSON (``data.board``, §37.14): SQLite's JSON functions are Postgres's
# jsonb operators, inside a CASE so a row that isn't JSON is never cast (IS JSON, Postgres 16)
_BOARD_IS = {
    "sqlite": "json_valid(data) AND json_extract(data, '$.board')=:board",
    "postgresql": "CASE WHEN data IS JSON OBJECT THEN data::jsonb->'board'=to_jsonb(CAST(:board AS BIGINT))"
    " ELSE false END",
}
# the board an event names, or NULL. Postgres reads a whole number only (what SQLite reads as an integer),
# and casts nothing else
_BOARD_OF = {
    "sqlite": "CASE WHEN json_valid(e.data) THEN json_extract(e.data, '$.board') END",
    "postgresql": "CASE WHEN e.data IS JSON OBJECT THEN"
    " CASE WHEN jsonb_typeof(e.data::jsonb->'board')='number'"
    " AND (e.data::jsonb->>'board') ~ '^-?[0-9]{1,18}$' THEN CAST(e.data::jsonb->>'board' AS BIGINT) END END",
}
REVIEW_FOR_URL = text("SELECT * FROM reviews WHERE room_id=:room AND url=:url ORDER BY id DESC LIMIT 1")
REVIEWS_OPEN = text(
    "SELECT * FROM reviews r WHERE r.room_id=:room AND r.closed_at IS NULL"
    " AND r.id=(SELECT MAX(id) FROM reviews WHERE room_id=r.room_id AND url=r.url)"
    " ORDER BY r.opened_at, r.id"
)
REVIEWS_OF_ROOM = text(
    "SELECT * FROM reviews r WHERE r.room_id=:room"
    " AND r.id=(SELECT MAX(id) FROM reviews WHERE room_id=r.room_id AND url=r.url)"
    " ORDER BY r.closed_at IS NOT NULL, r.id DESC"
)
REVIEW_INSERT = text(
    "INSERT INTO reviews(room_id, url, head, opened_by, opened_at) VALUES(:room, :url, :head, :by, :now)"
    " RETURNING id"
)
REVIEW_BY_ID = text("SELECT * FROM reviews WHERE id=:id")
REVIEW_REOPEN = text(
    "UPDATE reviews SET closed_at=NULL, closed_by='', reopened_by=:by, reopened_at=:now WHERE id=:id"
)
REVIEW_FIELDS = frozenset(
    {
        "head",
        "closed_at",
        "closed_by",
        "posted_at",
        "posted_by",
        "pr_state",
        "pr_threads",
        "pr_ci",
        "reported_by",
        "reported_at",
    }
)
REVIEW_HELD_FIXES = text("SELECT held_fixes FROM reviews WHERE id=:id")
REVIEW_SET_HELD_FIXES = text("UPDATE reviews SET held_fixes=:text WHERE id=:id")
REVIEWS_HOLDING = text("SELECT * FROM reviews WHERE held_fixes!='' ORDER BY id")
REVIEW_SET_HEAD = text("UPDATE reviews SET head=:head WHERE id=:id")
REVIEW_ITEM_OUTDATED = text("UPDATE review_items SET outdated_head=:head WHERE id=:id AND review_id=:review")
REVIEW_EVENTS = PerEngine(
    **{
        engine: text(
            "SELECT * FROM events WHERE kind='review' AND ts>=:since AND room_id=:room"
            f" AND {board} ORDER BY id"
        )
        for engine, board in _BOARD_IS.items()
    }
)
REVIEW_LINE_EVENTS = PerEngine(
    **{
        engine: text(
            "SELECT data FROM events WHERE kind='review_line' AND ts>=:since AND room_id=:room"
            f" AND {board} ORDER BY id"
        )
        for engine, board in _BOARD_IS.items()
    }
)
DELIVERY_ANSWER = text(
    "UPDATE deliveries SET state='handled', handled_at=:now WHERE membership_id=:membership"
    " AND message_id=:message AND state IN ('pending','offered','in_context')"
)
REVIEW_ITEMS = text("SELECT * FROM review_items WHERE review_id=:review ORDER BY kind, n")
REVIEW_ITEM = text("SELECT * FROM review_items WHERE review_id=:review AND kind=:kind AND n=:n")
REVIEW_PICKS = text(
    "SELECT p.item_id, p.agent, p.choice FROM review_picks p"
    " JOIN review_items i ON i.id=p.item_id WHERE i.review_id=:review"
    " ORDER BY p.picked_at, p.agent"
)
REVIEW_ROOM_OPENED = text("SELECT room_id, opened_at FROM reviews WHERE id=:id")
REVIEW_ITEM_LABELS = text("SELECT id, kind, n FROM review_items WHERE review_id=:review")
REVIEW_PICK_CLEAR = text("DELETE FROM review_picks WHERE item_id=:item AND agent=:agent")
REVIEW_PICK_SET = text(
    "INSERT INTO review_picks(item_id, agent, choice, picked_at) VALUES(:item, :agent, :choice, :now)"
    " ON CONFLICT(item_id, agent) DO UPDATE SET choice=excluded.choice, picked_at=excluded.picked_at"
)
REVIEW_ITEMS_COUNT = text("SELECT COUNT(*) FROM review_items WHERE review_id=:review")
REVIEW_ITEM_NEXT = text(
    "SELECT COALESCE(MAX(n), 0) + 1 FROM review_items WHERE review_id=:review AND kind=:kind"
)
REVIEW_ITEM_TAKE_PICK = text(
    "INSERT INTO review_picks(item_id, agent, choice, picked_at)"
    " SELECT id, raised_by, recommend, created_at FROM review_items"
    " WHERE id=:item AND kind='finding' AND recommend IS NOT NULL"
    " ON CONFLICT(item_id, agent) DO NOTHING"
)
REVIEW_ITEM_TAKE = text(
    "UPDATE review_items SET raised_by=:raised_by, recommend=NULL WHERE id=:item AND kind='finding'"
)


def _marks(prefix: str, n: int) -> str:
    """An ``IN`` list of ``n`` numbered binds, ``:prefix0, :prefix1, ...`` (the seam takes no expanding
    bind, §4.1): each count is a statement of its own."""
    return ",".join(f":{prefix}{i}" for i in range(n))


def _binds(prefix: str, values: Sequence[Any]) -> dict[str, Any]:
    return {f"{prefix}{i}": v for i, v in enumerate(values)}


# a write of the board's or a card's columns that a call names, from the methods' allowlists: one
# statement for each set of them
@functools.cache
def _review_set(cols: tuple[str, ...]) -> TextClause:
    return text(f"UPDATE reviews SET {', '.join(f'{c}=:{c}' for c in cols)} WHERE id=:id")


@functools.cache
def _review_item_insert(cols: tuple[str, ...]) -> TextClause:
    names = ("review_id", "kind", "n", "state", "created_at", "updated_at", *cols)
    return text(f"INSERT INTO review_items({', '.join(names)}) VALUES({', '.join(f':{c}' for c in names)})")


@functools.cache
def _review_item_update(cols: tuple[str, ...], clear_outdated: bool) -> TextClause:
    sets = ", ".join(f"{c}=:{c}" for c in cols) + (", outdated_head=''" if clear_outdated else "")
    return text(f"UPDATE review_items SET {sets} WHERE id=:id")


@functools.cache
def _review_line_deliveries(n: int) -> TextClause:
    """The room's current members' open deliveries of ``n`` lines (``review_lines_open``)."""
    return text(
        "SELECT d.membership_id AS membership_id, d.message_id AS message_id, mb.screen_name AS name"
        " FROM memberships mb JOIN deliveries d ON d.membership_id=mb.id"
        f" WHERE mb.room_id=:room AND mb.left_at IS NULL AND d.message_id IN ({_marks('m', n)})"
        " AND d.state IN ('pending','offered','in_context') ORDER BY d.message_id, mb.screen_name"
    )


# ---- usage (§61): each read is a statement for each number of rooms it is given (an IN list)
@functools.cache
def _usage_wakes(n: int) -> TextClause:
    return text(
        "SELECT m.room_id AS room_id, m.screen_name AS name, p.harness AS harness,"
        " p.host AS host,"
        " SUM(CASE WHEN b.created_at >= :today THEN 1 ELSE 0 END) AS today, COUNT(*) AS week"
        " FROM batches b"
        " JOIN memberships m ON m.id = b.membership_id"
        " JOIN participants p ON p.id = m.participant_id"
        " WHERE b.kind = 'wake' AND b.created_at >= :since AND b.created_at <= :until"
        f" AND m.room_id IN ({_marks('r', n)})"
        " GROUP BY m.room_id, m.screen_name, p.harness, p.host"
    )


@functools.cache
def _usage_posts(n: int) -> TextClause:
    return text(
        "SELECT room_id AS room_id, sender_name AS name,"
        " COALESCE(sender_harness, '') AS harness, COALESCE(sender_host, '') AS host,"
        " SUM(CASE WHEN ts >= :today THEN 1 ELSE 0 END) AS today, COUNT(*) AS week"
        " FROM messages"
        " WHERE kind = 'chat' AND sender_kind = 'agent' AND ts >= :since AND ts <= :until"
        f" AND room_id IN ({_marks('r', n)})"
        " GROUP BY room_id, sender_name, COALESCE(sender_harness, ''),"
        " COALESCE(sender_host, '')"
    )


# a wake's second: SQLite's CAST truncates a REAL and Postgres's rounds it, so there it is FLOOR first (a
# time is never negative, so the two agree)
@functools.cache
def _usage_wake_times(n: int) -> PerEngine:
    sql = (
        "SELECT {second} AS t, COUNT(*) FROM batches b"
        " JOIN memberships m ON m.id = b.membership_id"
        " WHERE b.kind = 'wake' AND b.created_at >= :since AND b.created_at <= :until"
        f" AND m.room_id IN ({_marks('r', n)}) GROUP BY t"
    )
    return PerEngine(
        sqlite=text(sql.format(second="CAST(b.created_at AS INTEGER)")),
        postgresql=text(sql.format(second="CAST(FLOOR(b.created_at) AS BIGINT)")),
    )


@functools.cache
def _usage_span(n: int) -> tuple[TextClause, TextClause]:
    return (
        text(
            "SELECT COUNT(*) FROM batches b JOIN memberships m ON m.id = b.membership_id"
            " WHERE b.kind = 'wake' AND b.created_at >= :since AND b.created_at < :until"
            f" AND m.room_id IN ({_marks('r', n)})"
        ),
        text(
            "SELECT COUNT(*) FROM messages WHERE kind = 'chat' AND sender_kind = 'agent'"
            f" AND ts >= :since AND ts < :until AND room_id IN ({_marks('r', n)})"
        ),
    )


@functools.cache
def _usage_exhausted(n: int) -> TextClause:
    return text(
        "SELECT room_id AS room_id, COUNT(*) AS n FROM events"
        " WHERE kind = 'budget_exhausted' AND room_id IS NOT NULL"
        " AND ts >= :since AND ts <= :until"
        f" AND room_id IN ({_marks('r', n)})"
        " GROUP BY room_id"
    )


@functools.cache
def _usage_review_boards(n: int) -> PerEngine:
    return PerEngine(
        **{
            engine: text(
                f"SELECT * FROM reviews r WHERE r.room_id IN ({_marks('r', n)}) AND ("
                " r.opened_at BETWEEN :since AND :until"
                f" OR r.id IN (SELECT {board_of} FROM events e"
                "   WHERE e.kind = 'review' AND e.ts BETWEEN :since AND :until)"
                " OR EXISTS (SELECT 1 FROM review_items i WHERE i.review_id = r.id"
                "   AND i.created_at BETWEEN :since AND :until))"
            )
            for engine, board_of in _BOARD_OF.items()
        }
    )


@functools.cache
def _usage_review_items(n: int) -> TextClause:
    return text(
        f"SELECT * FROM review_items WHERE review_id IN ({_marks('b', n)}) ORDER BY review_id, kind, n"
    )


@functools.cache
def _usage_review_events(rooms: int, boards: int) -> PerEngine:
    return PerEngine(
        **{
            engine: text(
                f"SELECT e.ts AS ts, e.data AS data, {board_of} AS board FROM events e"
                " WHERE e.kind = 'review' AND e.ts >= :low AND e.ts <= :until"
                f" AND e.room_id IN ({_marks('r', rooms)})"
                f" AND {board_of} IN ({_marks('b', boards)}) ORDER BY e.id"
            )
            for engine, board_of in _BOARD_OF.items()
        }
    )


@functools.cache
def _usage_agents(n: int) -> TextClause:
    return text(
        "SELECT m.room_id AS room_id, m.screen_name AS name, p.harness AS harness, p.host AS host,"
        " COALESCE(m.picture, m.look) AS look"
        " FROM memberships m JOIN participants p ON p.id = m.participant_id"
        f" WHERE m.room_id IN ({_marks('r', n)}) ORDER BY m.id"
    )


# ---- the report (§12.5, §12.6). A schema v1 database (0.1.0, 0.2.0) has no participants.host: SQLite's
# table_info pragma, read as a table, is Postgres's information schema
PARTICIPANTS_HAVE_HOST = PerEngine(
    sqlite=text("SELECT 1 FROM pragma_table_info('participants') WHERE name='host'"),
    postgresql=text(
        "SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema()"
        " AND table_name='participants' AND column_name='host'"
    ),
)
_REPORT_MEMBERS = (
    "SELECT m.id AS mid, m.participant_id AS pid, m.screen_name, m.joined_at, m.left_at,"
    " m.left_reason, p.harness, p.tier, p.tier_note, p.status, p.approval_mode,"
    " {host} AS host"
    " FROM memberships m JOIN participants p ON p.id=m.participant_id"
    " WHERE m.room_id=:room AND (m.left_at IS NULL OR m.left_at>=:since) ORDER BY m.id"
)
REPORT_MEMBERS = text(_REPORT_MEMBERS.format(host="p.host"))
REPORT_MEMBERS_NO_HOST = text(_REPORT_MEMBERS.format(host="''"))


@functools.cache
def _report_tier_events(n: int) -> TextClause:
    return text(
        "SELECT ts, participant_id, data FROM events WHERE kind IN ('join','tier')"
        f" AND participant_id IN ({_marks('p', n)}) ORDER BY id"
    )


@functools.cache
def _report_participant_events(n: int) -> TextClause:
    return text(
        "SELECT id, ts, kind, room_id, membership_id, participant_id, data FROM events"
        f" WHERE room_id IS NULL AND participant_id IN ({_marks('p', n)}) ORDER BY id"
    )


REPORT_MESSAGES = text(
    "SELECT id, ts, sender_kind, sender_membership_id, kind, LENGTH(text) AS chars"
    " FROM messages WHERE room_id=:room AND ts>=:since"
)
REPORT_DELIVERY_PRIORITIES = text(
    "SELECT d.membership_id, d.message_id, d.prio FROM deliveries d"
    " JOIN memberships m ON m.id=d.membership_id WHERE m.room_id=:room"
)
REPORT_OFFER_EVENTS = text("SELECT data FROM events WHERE kind='offer' AND room_id=:room AND ts>=:since")
REPORT_DELIVERY_BATCHES = text(
    "SELECT d.batch_id, d.message_id FROM deliveries d JOIN memberships m ON m.id=d.membership_id"
    " WHERE m.room_id=:room AND d.batch_id IS NOT NULL"
)
REPORT_BATCHES = text(
    "SELECT b.* FROM batches b JOIN memberships m ON m.id=b.membership_id"
    " WHERE m.room_id=:room AND b.created_at>=:since ORDER BY b.id"
)
REPORT_ROOM_EVENTS = text(
    "SELECT id, ts, kind, room_id, membership_id, participant_id, data FROM events"
    " WHERE room_id=:room ORDER BY id"
)
REPORT_OPEN_DELIVERIES = text(
    "SELECT d.membership_id, d.state, d.notified_at FROM deliveries d"
    " JOIN memberships m ON m.id=d.membership_id"
    " WHERE m.room_id=:room AND d.state IN ('pending','offered')"
)


def _room_ids(room_ids: Sequence[int]) -> list[int]:
    """The ids of rooms a caller gave, ints only (a bool is not a room)."""
    return [i for i in room_ids if isinstance(i, int) and not isinstance(i, bool)]


class Store:
    def __init__(
        self,
        con: sqlite3.Connection,
        clock: Clock | None = None,
        *,
        sql: store_engine.Statements | None = None,
    ):
        """``con`` is SQLite's connection, which every unported statement uses; ``sql`` is what the
        ported ones run through, SQLite's own on ``con`` unless given (``on_postgres``)."""
        self.con = con
        self.clock = clock or SystemClock()
        self.sql: store_engine.Statements = sql or store_engine.SQLiteStatements(con)
        # the cache of the step running now (``_cached``): its entries, and the task whose step it is
        self._step: dict[tuple[str, Any], Any] = {}
        self._step_task: object | None = None  # a task, or ``step()``'s own marker
        self._scope: object | None = None  # ``step()``'s marker while one is open
        self.sql.on_write = self._written

    # ------------------------------------------------------------------ one step's cache (#1029)
    def _cached(self, table: str, key: Any, load: Callable[[], Any]) -> Any:
        """A row the hot paths read over and over (``CACHED_TABLES``: a room, a membership, a participant,
        a room's open call), read from the database once in a step and then kept for the rest of it.

        A step is what the event loop runs of one task between two of its awaits: a tool call's
        synchronous part, a hook's, a person's post, the engine's tick. The step's first read queues a
        clear (``call_soon``), which the loop runs once this step has yielded and before anything that
        step's own awaits wake; a read from any other task finds none of the entries. So nothing is kept
        from one operation to the next: a second broker process writing the same database (the scale-out
        direction, #1018) is seen by the next step, as without the cache. Within a step, the cache serves:

        - only reads on the event loop, inside a task (a store used outside one, as the store's tests and
          the CLI use it, reads the database every time);
        - only reads outside a transaction (``Statements.in_tx``): a transaction always reads the database,
          so its read-then-write keeps its guarantee, and nothing read inside one that rolls back is kept;
        - and never past a write: a statement that writes a cached table drops that table's entries before
          it runs (``store_engine.writes_of``), and one whose tables the pattern can't name drops them all.
        """
        owner = self._scope
        if owner is None:
            try:
                owner = asyncio.current_task()
            except RuntimeError:  # no event loop on this thread
                owner = None
        if owner is None or self.sql.in_tx():
            return load()
        step = self._step
        if self._step_task is not owner:
            # a step of its own: whatever another step left is not for this one, and a task's is dropped
            # when the loop next runs anything (a clear between two steps is always safe)
            if owner is not self._scope:
                asyncio.get_running_loop().call_soon(self._step_ended)
            step.clear()
            self._step_task = owner
        k = (table, key)
        try:
            return step[k]
        except KeyError:
            pass
        value = step[k] = load()
        return value

    @contextmanager
    def step(self) -> Iterator[None]:
        """One step of the cache (``_cached``) for code the loop runs outside a task, a timer's callback
        (the members and settings frames a room's change sends, ``broker/hub.py``): its reads are kept
        until it returns, and dropped then. Inside an open one, a nested one joins it."""
        if self._scope is not None:
            yield
            return
        self._scope = object()
        try:
            yield
        finally:
            self._scope = None
            self._step_ended()

    def _step_ended(self) -> None:
        self._step.clear()
        self._step_task = None

    def _written(self, tables: frozenset[str]) -> None:
        step = self._step
        if not step:
            return
        if store_engine.ALL in tables:
            step.clear()
            return
        for k in [k for k in step if k[0] in tables]:
            del step[k]

    @classmethod
    def on_postgres(cls, sql: store_engine.PostgresStatements, clock: Clock | None = None) -> Store:
        """A store on Postgres (§4.1): every statement runs through ``sql``, and ``con`` refuses every use
        (``store_engine.Unported``), so a SQLite-only call that slipped past its guard fails by name."""
        return cls(cast(sqlite3.Connection, store_engine.Unported()), clock, sql=sql)

    @property
    def backend(self) -> str:
        """``sqlite`` or ``postgresql``: the engine this store runs on."""
        return self.sql.backend

    def tx(self) -> AbstractContextManager[None]:
        """One transaction on whichever engine (``Statements.tx``): on SQLite ``db.tx``'s ``BEGIN
        IMMEDIATE``, exactly what a caller outside the store opened on ``Store.con`` before #1030."""
        return self.sql.tx()

    def _sqlite_only(self, what: str) -> None:
        """The guard of a method that runs only on SQLite's connection: a clear refusal on Postgres."""
        if self.sql.backend != store_engine.SQLITE:
            raise Unsupported(what)

    # ------------------------------------------------------------------ rooms
    def create_room(
        self,
        name: str,
        created_by: str,
        budget_per_hour: int,
        hop_limit: int,
        rules_text: str = "",
        *,
        private_for: int | None = None,
        member: int | None = None,
    ) -> Room:
        """``private_for``: a private room (§44), whose first person is this one (0: the owner),
        in the same transaction, so it's never private with nobody in it. ``member``: a public
        room's first member, its creator (§63)."""
        now = self.clock.now()
        private = int(private_for is not None)
        first = private_for if private_for is not None else member
        with self.sql.tx():
            if self.get_room(name) is not None or self.room_by_alias(name) is not None:
                raise Conflict(f"{name} already exists")
            rid = int(
                self.sql.all(
                    ROOM_INSERT,
                    {
                        "name": name,
                        "now": now,
                        "created_by": created_by,
                        "budget": budget_per_hour,
                        "hop_limit": hop_limit,
                        "rules_text": rules_text,
                        "private": private,
                    },
                )[0][0]
            )
            if first is not None:
                self.sql.run(
                    ROOM_PERSON_ADD,
                    {"room": rid, "person": first, "added_by": first, "now": now, "joined_with": None},
                )
        room = self.room_by_id(rid)
        assert room is not None
        return room

    # ----------------------------------------- a room's people: private (§44) and public (§63)
    def room_people(self, room_id: int) -> list[int]:
        """A room's people, by id (0: the owner), in the order they were added: a private room's are
        who sees it (§44), a public room's its members, who are pinged there (§63)."""
        return [r[0] for r in self.sql.all(ROOM_PEOPLE, {"room": room_id})]

    def room_person_add(
        self, room_id: int, person_id: int, added_by: int, joined_with: str | None = None
    ) -> bool:
        """False if they were in it already. ``joined_with``: the agent whose join made them a member
        (§63), shown to them once."""
        with self.sql.tx():
            n = self.sql.run(
                ROOM_PERSON_ADD,
                {
                    "room": room_id,
                    "person": person_id,
                    "added_by": added_by,
                    "now": self.clock.now(),
                    "joined_with": joined_with,
                },
            )
            return n == 1

    def person_rooms(self, person_id: int) -> dict[int, str | None]:
        """Every room ``person_id`` is in, private or public, by id, with the agent that made them a
        member there while they have not opened it since (§63), else None."""
        return {r[0]: r[1] for r in self.sql.all(PERSON_ROOMS, {"person": person_id})}

    def room_person_used(self, room_id: int, person_id: int) -> bool:
        """The one person on the broker opened ``room_id`` or posted in it: a member of it from now, quietly
        (§63), the way day one counts use, so that the day a second person is added the rooms they used
        are rows (while they are alone every public room is theirs, row or not). Never a room they left
        once (its ``room_people`` leave event): that Leave stands until they join it again by hand. True
        when a row was added."""
        with self.sql.tx():
            n = self.sql.run(
                ROOM_PERSON_USED, {"room": room_id, "person": person_id, "now": self.clock.now()}
            )
            return n == 1

    def room_opened(self, person_key: int, room_id: int, seen_id: int, *, used: bool = False) -> int:
        """The person read ``room_id`` up to the message ``seen_id`` (the page's seen request, §55.8): their
        mark moves forward as ``home_mark_seen`` moves it, and the "joined with" note (§63) goes once the
        mark moves past where it stood. An agent's join made the note and set the mark to the room's newest
        message in one transaction, before the agent's join line, so a request for what a page showed
        before that join (sent late, or from another browser) leaves the note, and one that reaches the
        join line clears it. ``used``: the person is the broker's one, and opening the room is recorded
        as membership (``room_person_used``). One transaction. Returns the mark now."""
        with self.sql.tx():
            if used:
                self.room_person_used(room_id, person_key)
            r = self.sql.one(HOME_SEEN_MARK, {"person": person_key, "room": room_id})
            if r is None or max(0, min(int(seen_id), self.last_message_id(room_id))) > int(r[0]):
                self.sql.run(ROOM_JOINED_WITH_CLEAR, {"room": room_id, "person": person_key})
            return self.home_mark_seen(person_key, room_id, seen_id)

    # The meta key that says the day-one members were filled in (§63): once, so a person who left a
    # room they had posted in is not put back at the next start.
    DAY_ONE_KEY = "room_people_day_one"

    def join_day_one(self) -> int:
        """Join each person to every public room they opened (a seen mark, §55.8), posted in, or have an
        agent in, on any day, once (§63, #843): what was already recorded, so nobody's sidebar empties
        when membership starts to count. An agent on this machine (no host) is the owner's (0); one on a
        device is the person's whose token that device had when the agent joined: a device name is unique
        only among live tokens, so today's token may be someone else's. An agent no token placed then
        joins nobody to anything, the owner included. A removed person joins nothing. Runs at the
        broker's start; a database that has done it says so in ``meta`` and is never filled again. The
        rows added, 0 when it had run already."""
        with self.sql.tx():
            if self.sql.one(META_GET, {"key": self.DAY_ONE_KEY}):
                return 0
            now = self.clock.now()
            n = self.sql.run(ROOM_PEOPLE_DAY_ONE, {"now": now})
            self.sql.run(META_INSERT, {"key": self.DAY_ONE_KEY, "value": repr(now)})
            return n

    def room_person_remove(self, room_id: int, person_id: int) -> bool:
        with self.sql.tx():
            return self.sql.run(ROOM_PERSON_REMOVE, {"room": room_id, "person": person_id}) == 1

    def rooms_of_person(self, person_id: int) -> list[int]:
        """The rooms ``person_id`` is in, private and public (§63), by id."""
        return [r[0] for r in self.sql.all(ROOMS_OF_PERSON, {"person": person_id})]

    def get_room(self, name: str) -> Room | None:
        r = self.sql.one(ROOM_BY_NAME, {"name": name})
        return Room.from_row(r) if r else None

    def room_by_alias(self, name: str) -> Room | None:
        """A current open room that used to have ``name``; current names win at callers."""
        for row in self.sql.all(ROOMS_OPEN_BY_ID):
            if name in json.loads(row["renamed_from"]):
                return Room.from_row(row)
        return None

    def room_aliases(self, room_id: int) -> list[str]:
        row = self.sql.one(ROOM_ALIASES, {"id": room_id})
        return json.loads(row[0]) if row else []

    def rename_open_room(self, room_id: int, new_name: str, *, expect: str) -> Room:
        """Change an open room's name and save its former names atomically (#316)."""
        if ROOM_RE.fullmatch(new_name) is None:
            raise ValueError(f"not a room name: {new_name!r}")
        with self.sql.tx():
            room = self.room_by_id(room_id)
            if room is None or room.closed or room.name != expect:
                raise Conflict(f"room {room_id} is not {expect}")
            other = self.get_room(new_name) or self.room_by_alias(new_name)
            if other is not None and other.id != room_id:
                raise Conflict(f"{new_name} already exists")
            aliases = self.room_aliases(room_id)
            aliases = [n for n in aliases if n != new_name]
            aliases.append(expect)
            try:
                self.sql.run(
                    ROOM_RENAME_OPEN, {"name": new_name, "aliases": json.dumps(aliases), "id": room_id}
                )
            except store_engine.INTEGRITY_ERRORS:
                raise Conflict(f"{new_name} already exists") from None
            return self._room_or_raise(room_id)

    def set_room_rules(self, room_id: int, text: str) -> Room:
        if not isinstance(text, str) or len(text) > 2000:
            raise ValueError("room rules must be at most 2000 characters")
        with self.sql.tx():
            self.sql.run(ROOM_SET_RULES, {"text": text, "id": room_id})
        room = self.room_by_id(room_id)
        assert room is not None
        return room

    def room_by_id(self, room_id: int) -> Room | None:
        return cast("Room | None", self._cached("rooms", room_id, lambda: self._room_by_id(room_id)))

    def _room_by_id(self, room_id: int) -> Room | None:
        r = self.sql.one(ROOM_BY_ID, {"id": room_id})
        return Room.from_row(r) if r else None

    def list_rooms(self, *, closed: bool = False) -> list[Room]:
        """The open rooms by name; with ``closed``, the closed ones instead, newest first
        (DESIGN.md §28.2: only a closed room's name contains '~')."""
        return [Room.from_row(r) for r in self.sql.all(ROOMS_CLOSED if closed else ROOMS_OPEN)]

    def count_closed_rooms(self) -> int:
        return int(self.sql.all(ROOMS_CLOSED_COUNT)[0][0])

    def closed_rooms(self, base: str) -> list[Room]:
        """The closed rooms that were ``base`` (an open room's name), newest first. ``substr``,
        not LIKE: '_' in a room name is a LIKE wildcard."""
        prefix = base + "~closed-"
        rows = self.sql.all(ROOMS_CLOSED_FROM, {"n": len(prefix), "prefix": prefix})
        out = [Room.from_row(r) for r in rows]
        return [r for r in out if r.closed and r.display_name == base]

    def resolve_room(self, ref: str) -> Room:
        """A room the human named (``report --room``, ``rooms delete``; DESIGN.md §28.5): a
        closed room's full name is that room; else an open room of that name wins; else
        the one closed room that had it. Several: Ambiguous. Raises InvalidName, NotFound."""
        n = room_ref(ref)
        room = self.get_room(n)
        if room is not None:
            return room  # a closed room's full name, or an open room (which wins)
        if split_closed(n) is None:
            closed = self.closed_rooms(n)
            if len(closed) == 1:
                return closed[0]
            if closed:
                names = [r.name for r in closed]
                raise Ambiguous(f"{n} names {len(names)} closed rooms: {', '.join(names)}", names)
        raise NotFound(f"no such room: {n}")

    def rename_room(self, room_id: int, new_name: str, *, expect: str) -> Room:
        """Close (``#x`` -> ``#x~closed-<id>``) or reopen a room, if it is still named
        ``expect``: else Conflict (as when ``new_name`` is taken)."""
        if not (ROOM_RE.fullmatch(new_name) or split_closed(new_name)):
            raise ValueError(f"not a room name: {new_name!r}")
        with self.sql.tx():
            try:
                n = self.sql.run(
                    ROOM_RENAME,
                    {
                        "name": new_name,
                        "closed": int(split_closed(new_name) is not None),
                        "id": room_id,
                        "expect": expect,
                    },
                )
            except store_engine.INTEGRITY_ERRORS:
                raise Conflict(f"{new_name} already exists") from None
            if n != 1:
                raise Conflict(f"room {room_id} is not {expect}")
            return self._room_or_raise(room_id)

    def reopen_room(self, room_id: int) -> Room:
        """A closed room gets its name back (DESIGN.md §28.4). NotFound unless the room exists and is
        closed; Conflict while an open room holds the name. Nobody is re-added."""
        with self.sql.tx():
            room = self.room_by_id(room_id)
            if room is None or not room.closed:
                raise NotFound(f"no closed room with id {room_id}")
            if self.get_room(room.display_name) is not None:
                raise Conflict(f"{room.display_name} is taken by an open room")
            got = self.rename_room(room_id, room.display_name, expect=room.name)
        return got

    def latest_close_event(self, room_id: int) -> Event | None:
        """The last ``room_close`` of this room: who closed it and when."""
        evs = self.recent_events(room_id=room_id, kinds=["room_close"], limit=1)
        return evs[0] if evs else None

    # The rows deleting a room removes (DESIGN.md §28.6), in delete order: children first.
    # ``deliveries`` and ``events`` have no foreign key, so nothing else would catch an orphan.
    _ROOM_MEMBERSHIPS = "SELECT id FROM memberships WHERE room_id=?"
    _ROOM_ROWS = (
        (
            "file_grants",
            "file_grants WHERE file_id IN (SELECT id FROM files WHERE room_id=?)",
            1,
        ),
        ("files", "files WHERE room_id=?", 1),
        (
            "deliveries",
            f"deliveries WHERE membership_id IN ({_ROOM_MEMBERSHIPS})"
            " OR message_id IN (SELECT id FROM messages WHERE room_id=?)",
            2,
        ),
        ("batches", f"batches WHERE membership_id IN ({_ROOM_MEMBERSHIPS})", 1),
        ("events", f"events WHERE room_id=? OR membership_id IN ({_ROOM_MEMBERSHIPS})", 2),
        ("room_board_changes", "room_board_changes WHERE room_id=?", 1),
        ("room_boards", "room_boards WHERE room_id=?", 1),
        ("pins", "pins WHERE room_id=?", 1),
        ("home_seen", "home_seen WHERE room_id=?", 1),
        ("home_snoozes", "home_snoozes WHERE room_id=?", 1),
        ("room_people", "room_people WHERE room_id=?", 1),
        ("say_keys", f"say_keys WHERE membership_id IN ({_ROOM_MEMBERSHIPS})", 1),
        ("messages", "messages WHERE room_id=?", 1),
        ("claims", "claims WHERE room_id=?", 1),
        # the pictures only this room's agents have (§29.12): before the memberships that say whose they are
        (
            "agent_pictures",
            "agent_pictures WHERE picture IN (SELECT picture FROM memberships WHERE room_id=?)"
            " AND picture NOT IN (SELECT picture FROM memberships WHERE room_id!=? AND picture IS NOT NULL)",
            2,
        ),
        ("memberships", "memberships WHERE room_id=?", 1),
        ("meetings", "meetings WHERE room_id=?", 1),
        ("rooms", "rooms WHERE id=?", 1),
    )

    def room_delete_counts(self, room_id: int) -> dict[str, int]:
        """What ``delete_room`` would remove now, per table (``ROOM_DELETE_TABLES``). SQLite only."""
        self._sqlite_only(NO_ROOM_DELETE_ON_POSTGRES)
        got = {
            t: int(self.con.execute(f"SELECT COUNT(*) FROM {where}", (room_id,) * n).fetchone()[0])
            for t, where, n in self._ROOM_ROWS
        }
        return {t: got[t] for t in ROOM_DELETE_TABLES}

    def delete_room(
        self,
        room_id: int,
        *,
        name: str,
        created_at: float,
        expect_counts: dict[str, int],
        event: dict[str, Any],
    ) -> dict[str, int]:
        """Delete a room and every row that names it, in one transaction (DESIGN.md §28.6):
        only while it is still ``name`` and ``created_at`` (ids may be reused, so a room
        re-created after a delete can have the same id and name), has no active
        membership (on any host, online or
        not) and the database still has the row counts its backup was checked against
        (``expect_counts``, every table). Then the foreign keys and every table's count
        are checked again; any failure rolls it all back. Records ``room_delete`` with
        ``room_id`` NULL (ids may be reused). Returns the rows removed per table. SQLite only: on Postgres
        it is refused (``Unsupported``, §4.4)."""
        self._sqlite_only(NO_ROOM_DELETE_ON_POSTGRES)
        self._written(frozenset({store_engine.ALL}))  # its statements are SQLite's own, past the seam
        with db.tx(self.con):
            room = self.room_by_id(room_id)
            if room is None or room.name != name or room.created_at != created_at:
                raise Conflict(f"{name} changed since the plan")
            members = self.room_memberships(room_id)
            if members:
                raise Conflict(f"{name} has {len(members)} agent(s)")
            before = db.row_counts(self.con, db.HEAD_TABLES)
            if before != expect_counts:
                raise Conflict("the database changed while its backup was made")
            removed: dict[str, int] = {}
            for t, where, n in self._ROOM_ROWS:
                removed[t] = self.con.execute(f"DELETE FROM {where}", (room_id,) * n).rowcount
            if self.con.execute("PRAGMA foreign_key_check").fetchall():
                raise StoreError(f"deleting {name} would leave rows that point at it")
            after = db.row_counts(self.con, db.HEAD_TABLES)
            want = {t: before[t] - removed.get(t, 0) for t in db.HEAD_TABLES}
            if after != want:
                raise StoreError(f"deleting {name} changed other rows ({after} != {want})")
            removed = {t: removed[t] for t in ROOM_DELETE_TABLES}
            self.add_event("room_delete", room_id=None, data={**event, "removed": removed})
        return removed

    def _room_or_raise(self, room_id: int) -> Room:
        room = self.room_by_id(room_id)
        if room is None:
            raise NotFound(f"room {room_id} not found")
        return room

    def set_paused(self, room_id: int, paused: bool, reason: str | None = None) -> Room:
        with self.sql.tx():
            if paused:
                self.sql.run(ROOM_PAUSE, {"reason": reason, "id": room_id})
            else:
                self.sql.run(ROOM_UNPAUSE, {"id": room_id})
        return self._room_or_raise(room_id)

    def _set_room_flag(self, room_id: int, col: str, on: bool) -> bool:
        """Set one of a room's on/off settings; True when that changed it."""
        with self.sql.tx():
            return self.sql.run(ROOM_SET_FLAG[col], {"on": int(on), "id": room_id}) == 1

    def set_room_private(self, room_id: int) -> bool:
        """Make a public room private (§44.1); True when it was public. Nothing makes one public again."""
        with self.sql.tx():
            return self.sql.run(ROOM_MAKE_PRIVATE, {"id": room_id}) == 1

    def set_room_call(self, room_id: int, setting: str, on: bool) -> bool:
        """Set a room's hands-free call setting, ``voice`` or ``listen`` (§52.3). True when that
        changed it. Kept by the room whether or not a call is live."""
        col = {"voice": "call_voice", "listen": "call_listen"}[setting]  # a KeyError, never SQL from outside
        return self._set_room_flag(room_id, col, on)

    def set_room_quiet(self, room_id: int, on: bool) -> bool:
        """Set whether agents that join the room join quiet (§50.1, #975). True when that changed it. Turning
        it on also quiets every agent already here; turning it off leaves each as it is."""
        return self._set_room_flag(room_id, "quiet", on)

    def quiet_room_members(self, room_id: int) -> list[int]:
        """The open memberships of a room that are not quiet yet, and are then quieted (§50.1). Their ids,
        for the engine to re-evaluate, in id order."""
        with self.sql.tx():
            return sorted(int(r[0]) for r in self.sql.all(ROOM_QUIET_MEMBERS, {"room": room_id}))

    def set_room_review_on_link(self, room_id: int, on: bool) -> bool:
        """Set whether an agent's new pull or merge request link asks for a review (§37.16, #816). True
        when that changed it."""
        return self._set_room_flag(room_id, "review_on_link", on)

    def set_room_cloud_agents(self, room_id: int, on: bool) -> bool:
        """Set whether a cloud agent may join the room (§49.16, #1054). True when that changed it."""
        return self._set_room_flag(room_id, "cloud_agents", on)

    def set_budget(self, room_id: int, remaining: int) -> Room:
        if remaining < 0:
            raise ValueError("budget must be >= 0")
        with self.sql.tx():
            self.sql.run(ROOM_SET_BUDGET, {"n": remaining, "id": room_id})
        return self._room_or_raise(room_id)

    def set_budget_rate(self, room_id: int, rate: int) -> Room:
        """The room's own hourly wake budget (``budget_per_hour``, #131): changing the rate
        also sets what's left this hour to the same number, so it takes effect at once rather
        than waiting for the next hourly refill."""
        if rate < 0:
            raise ValueError("budget per hour must be >= 0")
        with self.sql.tx():
            self.sql.run(ROOM_SET_BUDGET_RATE, {"n": rate, "id": room_id})
        return self._room_or_raise(room_id)

    def set_hop_limit(self, room_id: int, limit: int) -> Room:
        """The room's loop-guard limit (``/hops n``); 0 turns the guard off. The count and
        the paused state are left alone: a lower limit trips on the next agent message."""
        if limit < 0:
            raise ValueError("hop limit must be >= 0")
        with self.sql.tx():
            self.sql.run(ROOM_SET_HOP_LIMIT, {"n": limit, "id": room_id})
        return self._room_or_raise(room_id)

    def spend_budget(self, room_id: int) -> Room:
        """One wake that has no batch of its own (a Devin Stop re-arm): remaining - 1, floor 0.
        A room with no budget (0 an hour, #965) spends nothing."""
        with self.sql.tx():
            self.sql.run(ROOM_SPEND_BUDGET, {"id": room_id})
        return self._room_or_raise(room_id)

    def refill_budget(self, room_id: int, now: float | None = None) -> Room:
        """Fixed hourly window: once the window has passed, refill to budget_per_hour."""
        now = self.clock.now() if now is None else now
        with self.sql.tx():
            room = self._room_or_raise(room_id)
            if room.budget_on and now >= room.budget_window_start + 3600.0:
                elapsed = int((now - room.budget_window_start) // 3600.0)
                self.sql.run(ROOM_REFILL_BUDGET, {"step": elapsed * 3600.0, "id": room_id})
        return self._room_or_raise(room_id)

    # --------------------------------------------------------------- messages
    def insert_message(
        self,
        room_id: int,
        *,
        sender_name: str,
        sender_kind: str,
        via: str,
        text: str,
        kind: str = "chat",
        sender_membership_id: int | None = None,
        sender_harness: str | None = None,
        reply_to: int | None = None,
        mentions: Iterable[str] = (),
        skip_memberships: Iterable[int] = (),
        sender_host: str | None = None,
        sender_person_id: int | None = None,
        deliver_notice: bool = False,
        meeting_id: int | None = None,
        say_key_hash: str | None = None,
        addressed_only: bool = False,
    ) -> Message:
        """Persist a message and its per-recipient delivery rows in one transaction.

        Classification (§8.1): for every active membership other than the sender,
        prio 2 for a human message, 1 when the member is @mentioned, else 0. A member
        whose live claim the text names (``claims.watchers``, §47) is classified as
        @mentioned, whoever sent it (a person, an agent or a call), and ``mentions``,
        the message's own, is not touched.
        Join/leave/notice messages are not delivered to agents, except a room-rename notice
        explicitly passed with ``deliver_notice`` (#316). ``skip_memberships``
        get no delivery row either (the subjects of a ``/catchup`` request, §26).
        ``sender_host`` is a device agent sender's host (§49); None on this machine.
        ``sender_person_id`` is a human sender other than the owner (§32.2); every person
        is a human to every agent, so it changes nothing about the deliveries.
        ``meeting_id`` identifies the call whose source supplied a line (§52, §54): the line is stored
        with it, and the call's count of lines goes up in the same transaction.
        ``say_key_hash`` records an authenticated member's retry receipt in that same transaction (§8.4).
        ``addressed_only``: a member the message does not address (no @mention, no live claim it names)
        gets no delivery row: a review board's line for whoever acts next (§37.4, #884) reaches nobody else.
        """
        if sender_host is not None and not valid_host(sender_host):
            raise ValueError(f"not a host name: {sender_host!r}")
        if deliver_notice and (kind != "notice" or sender_kind != "system"):
            raise ValueError("only a system notice may be delivered")
        if say_key_hash is not None and (
            sender_membership_id is None or sender_kind != "agent" or kind != "chat"
        ):
            raise ValueError("only an agent's chat message can have a say key")
        skip = {int(x) for x in skip_memberships}
        now = self.clock.now()
        mentions_l = sorted({m.lower() for m in mentions})
        with self.sql.tx():
            mid = int(
                self.sql.all(
                    MESSAGE_INSERT,
                    {
                        "room": room_id,
                        "now": now,
                        "sender_membership_id": sender_membership_id,
                        "sender_name": sender_name,
                        "sender_harness": sender_harness,
                        "sender_kind": sender_kind,
                        "via": via,
                        "kind": kind,
                        "text": text,
                        "reply_to": reply_to,
                        "mentions": json.dumps(mentions_l),
                        "sender_host": sender_host,
                        "sender_person_id": sender_person_id,
                        "meeting_id": meeting_id,
                    },
                )[0][0]
            )
            if (
                self.sql.backend == store_engine.POSTGRES
                and kind == "chat"
                and sender_kind in SEARCHED_SENDERS
            ):
                # the trigger added the line's row; its words are written here, in the same transaction
                self.sql.run(PG_SEARCH_WORDS, {"id": mid, "words": _SCRATCH.vector(text)})
            if say_key_hash is not None:
                receipt = self.sql.run(
                    SAY_KEY_RECEIPT,
                    {
                        "membership": sender_membership_id,
                        "key_hash": say_key_hash,
                        "message": mid,
                        "expires": now + SAY_KEY_TTL_S,
                        "now": now,
                    },
                )
                if receipt != 1:
                    raise Conflict("this say key already has a post")
            if meeting_id is not None:
                self.sql.run(MEETING_LINE_PUSHED, {"id": meeting_id})
            if kind == "chat":
                if sender_kind == "human":
                    self.sql.run(ROOM_CHAT_BY_HUMAN, {"now": now, "id": room_id})
                elif sender_kind == "agent":
                    self.sql.run(ROOM_CHAT_BY_AGENT, {"now": now, "id": room_id})
                else:
                    # a meeting line, or a kind this code doesn't know: not a person's
                    # message (that resets the hop count) and not an agent's (that adds
                    # one). The count stays where it is (§52).
                    self.sql.run(ROOM_CHAT_BY_OTHER, {"now": now, "id": room_id})
            if kind == "chat" or deliver_notice:
                rows = self.sql.all(ROOM_OPEN_MEMBERS, {"room": room_id})
                # whose live claim the text names (§47); a notice names rooms and people, not work
                watching: frozenset[int] = frozenset()
                if kind == "chat":
                    excluded = skip | ({sender_membership_id} if sender_membership_id is not None else set())
                    watching = claims.watchers(
                        sender_kind, text, self.claims_for_room(room_id, now), now, exclude=excluded
                    )
                for r in rows:
                    if (sender_membership_id is not None and r["id"] == sender_membership_id) or r[
                        "id"
                    ] in skip:
                        continue
                    mentioned = r["screen_name"].lower() in mentions_l or r["id"] in watching
                    if addressed_only and not mentioned:
                        continue
                    prio = 2 if sender_kind == "human" else (1 if mentioned else 0)
                    self.sql.run(
                        DELIVERY_INSERT,
                        {"membership": r["id"], "message": mid, "prio": prio, "mentioned": int(mentioned)},
                    )
        msg = self.get_message(mid)
        assert msg is not None
        return msg

    def say_key_message(self, membership_id: int, key_hash: str) -> int | None:
        """Find the first post for a member's key while its receipt is still live."""
        row = self.sql.one(
            SAY_KEY_MESSAGE, {"membership": membership_id, "key_hash": key_hash, "now": self.clock.now()}
        )
        return int(row[0]) if row is not None else None

    def say_key_purge(self) -> None:
        with self.sql.tx():
            self.sql.run(SAY_KEY_PURGE, {"now": self.clock.now()})

    # --------------------------------------------------------------- meetings (§52)
    def insert_meeting(self, room_id: int, *, started_by: str, platform: str) -> Meeting:
        """A call starting in ``room_id``. Conflict when one is already open (joining or live)."""
        who = started_by.strip()[:80] or "someone"
        now = self.clock.now()
        try:
            with self.sql.tx():
                mid = self.sql.all(
                    MEETING_INSERT, {"room": room_id, "now": now, "who": who, "platform": platform}
                )[0][0]
        except store_engine.INTEGRITY_ERRORS:
            raise Conflict("a call is already open in this room") from None
        got = self.meeting_by_id(int(mid)) if mid is not None else None
        if got is None:
            raise StoreError("meeting insert returned no id")
        return got

    def insert_hosted_meeting(
        self,
        room_id: int,
        *,
        started_by: str,
        platform: str,
        key_hash: str,
        token_id: int,
        owner_person_id: int | None,
        host: str,
        model: str,
    ) -> Meeting:
        """A call hosted on a person's machine, opened in ``room_id`` (§54), joining until its first
        push. Conflict when the room has a call open or the key's sha256 is already some call's: a key
        is for one call, ended or not, so it can never be registered twice."""
        who = started_by.strip()[:80] or "someone"
        now = self.clock.now()
        try:
            with self.sql.tx():
                mid = self.sql.all(
                    MEETING_INSERT_HOSTED,
                    {
                        "room": room_id,
                        "now": now,
                        "who": who,
                        "platform": platform,
                        "key_hash": key_hash,
                        "token": token_id,
                        "owner": owner_person_id,
                        "host": host,
                        "model": model or None,
                    },
                )[0][0]
        except store_engine.INTEGRITY_ERRORS:
            raise Conflict("a call is already open in this room, or the key was used before") from None
        got = self.meeting_by_id(int(mid)) if mid is not None else None
        if got is None:
            raise StoreError("meeting insert returned no id")
        return got

    def meeting_by_key(self, key_hash: str) -> Meeting | None:
        """The call a hosted key's sha256 was registered for, ended or not."""
        r = self.sql.one(MEETING_BY_KEY, {"key_hash": key_hash})
        return Meeting.from_row(r) if r else None

    def open_hosted_meeting_of(self, owner_person_id: int | None) -> Meeting | None:
        """The hosted call this person (None: the owner) has joining or live, if any."""
        r = self.sql.one(MEETING_OPEN_HOSTED_OF, {"owner": owner_person_id})
        return Meeting.from_row(r) if r else None

    def open_hosted_meetings(self) -> list[Meeting]:
        return [Meeting.from_row(r) for r in self.sql.all(MEETINGS_OPEN_HOSTED)]

    def meeting_by_id(self, meeting_id: int) -> Meeting | None:
        r = self.sql.one(MEETING_BY_ID, {"id": meeting_id})
        return Meeting.from_row(r) if r else None

    def recent_chat_senders(self, room_id: int, limit: int) -> list[str]:
        """The ``sender_kind`` of the room's last ``limit`` chat messages, newest first (the loop rule for
        a call, §52.2). Notices are not chat."""
        rows = self.sql.all(RECENT_CHAT_SENDERS, {"room": room_id, "n": max(1, int(limit))})
        return [r[0] for r in rows]

    def open_meeting(self, room_id: int) -> Meeting | None:
        """The room's call, if one is joining or live."""
        return cast("Meeting | None", self._cached("meetings", room_id, lambda: self._open_meeting(room_id)))

    def _open_meeting(self, room_id: int) -> Meeting | None:
        r = self.sql.one(MEETING_OPEN_IN_ROOM, {"room": room_id})
        return Meeting.from_row(r) if r else None

    def open_meetings(self) -> list[Meeting]:
        return [Meeting.from_row(r) for r in self.sql.all(MEETINGS_OPEN)]

    def count_open_meetings(self) -> int:
        """How many calls are joining or live, across every room (``[meeting] max_calls``, §52). Only a
        number: the caller must not learn which rooms, because the person asking may not see them."""
        r = self.sql.one(MEETINGS_OPEN_COUNT)
        assert r is not None  # a COUNT always has its row
        return int(r[0])

    def set_meeting_live(self, meeting_id: int) -> None:
        """The call is in: joining becomes live, and when that happened is kept (``live_at``, the "Live
        since" of its details, §54). A call that is live already, or ended, is left as it is."""
        with self.sql.tx():
            self.sql.run(MEETING_SET_LIVE, {"now": self.clock.now(), "id": meeting_id})

    def end_meeting(self, meeting_id: int, error: str | None) -> None:
        """Mark the call ended. A second call is a no-op. ``error`` is a short phrase, never a link."""
        note = _MEETING_SECRET.sub("[redacted]", (error or "").strip())[:500] or None
        with self.sql.tx():
            self.sql.run(MEETING_END, {"now": self.clock.now(), "error": note, "id": meeting_id})
            self.sql.run(MEETING_LISTENERS_OFF, {"id": meeting_id})

    def get_message(self, message_id: int) -> Message | None:
        r = self.sql.one(MESSAGE_BY_ID, {"id": message_id})
        return Message.from_row(r) if r else None

    def history(self, room_id: int, after: int | None = None, limit: int = 100) -> list[Message]:
        """Messages in id order: after ``after`` (oldest first), or the last ``limit``."""
        limit = max(1, min(int(limit), 1000))
        if after is None:
            rows = self.sql.all(HISTORY_LAST, {"room": room_id, "n": limit})
        else:
            rows = self.sql.all(HISTORY_AFTER, {"room": room_id, "after": int(after), "n": limit})
        return [Message.from_row(r) for r in rows]

    def chat_history_before(self, room_id: int, before: int, limit: int) -> list[Message]:
        """Up to ``limit`` chat messages in one room with ``id < before``, oldest first: the
        history page ``read(before=...)`` answers with, paging back past what ``join()`` already
        showed (issue #300 review -- ``read()`` alone only ever answers with *pending* items, so
        the join's "N earlier" line must name a call that actually returns something)."""
        limit = max(1, min(int(limit), 50))
        rows = self.sql.all(CHAT_BEFORE, {"room": room_id, "before": int(before), "n": limit})
        return [Message.from_row(r) for r in rows]

    def room_addressed(self, room_id: int, me: str, before: int, limit: int) -> list[tuple[Message, bool]]:
        """A room's chat messages addressed to the person ``me``, newest first, ``id < before``: the
        Mentions filter (DESIGN.md §64). Each comes as ``(message, replies_to_me)`` for ``home.addressed_to``,
        the one test of "addressed to me", which the caller applies; the SQL here finds the same rows (a
        screen name is ASCII without quotes, so its quoted form in the JSON text of ``mentions`` is exact)
        and only narrows. The first terms are ``messages_addressed``'s own condition, so SQLite walks that
        partial index (schema 59) and not the room's whole history."""
        rows = self.sql.all(
            ROOM_ADDRESSED,
            {
                "room": room_id,
                "me": me.lower(),
                "mention": f'"{me.lower()}"',
                "before": int(before),
                "n": max(1, min(int(limit), 1000)),
            },
        )
        return [(Message.from_row(r), bool(r["to_me"])) for r in rows]

    def room_with_files(self, room_id: int, before: int, limit: int) -> list[Message]:
        """A room's messages that carry a stored file (an attachment, a call's snapshot), newest first,
        ``id < before``: the Files filter (DESIGN.md §64). It starts from the room's files (``files_room``),
        so it reads the room's files and not its history; a file still uploading is not one."""
        rows = self.sql.all(
            ROOM_WITH_FILES, {"room": room_id, "before": int(before), "n": max(1, min(int(limit), 1000))}
        )
        return [Message.from_row(r) for r in rows]

    def count_messages(
        self, room_id: int, after: int = 0, before: int | None = None, kind: str | None = None
    ) -> int:
        """Messages in one room with ``after < id < before`` (ids are global, so count rows).
        ``kind`` restricts the count to one message kind (e.g. ``"chat"``) when given."""
        args: dict[str, Any] = {"room": room_id, "after": int(after)}
        if before is not None:
            args["before"] = int(before)
        if kind is not None:
            args["kind"] = kind
        return int(self.sql.all(COUNT_MESSAGES[before is not None, kind is not None], args)[0][0])

    def last_message_id(self, room_id: int) -> int:
        return int(self.sql.all(LAST_MESSAGE_ID, {"room": room_id})[0][0])

    def history_around(
        self, room_id: int, message_id: int, before: int = 20, after: int = 20
    ) -> list[Message]:
        """The messages of one room around ``message_id`` (any kind, as the log shows them): up to
        ``before`` older ones, the message itself and up to ``after`` newer ones, oldest first. Empty when
        the room has no such message: an id from another room is not found here (DESIGN.md §58.5)."""
        before, after = max(0, min(int(before), 100)), max(0, min(int(after), 100))
        if self.sql.one(MESSAGE_IN_ROOM, {"id": int(message_id), "room": room_id}) is None:
            return []
        rows = self.sql.all(
            HISTORY_AROUND, {"room": room_id, "id": int(message_id), "before": before + 1, "after": after}
        )
        return [Message.from_row(r) for r in rows]

    def chat_around(self, room_id: int, message_id: int, each_side: int) -> list[Message]:
        """The chat lines of one room around chat message ``message_id``: up to ``each_side`` older ones,
        the message itself and up to ``each_side`` newer ones, oldest first (``read(around=...)``, #741,
        DESIGN.md §58.8). Chat only, the kinds ``chat_history_before`` returns. Empty when the room has no
        such chat message: an id from another room, a missing one and a system notice all answer alike, so
        the answer says nothing of other rooms."""
        each_side = max(1, min(int(each_side), 25))
        if self.sql.one(CHAT_IN_ROOM, {"id": int(message_id), "room": room_id}) is None:
            return []
        rows = self.sql.all(
            CHAT_AROUND, {"room": room_id, "id": int(message_id), "before": each_side + 1, "after": each_side}
        )
        return [Message.from_row(r) for r in rows]

    # ------------------------------------------------------------ search (#724, §58)
    SEARCH_COUNT_CAP = 1000

    def search(
        self,
        room_ids: list[int],
        match: str,
        *,
        nonce: str,
        sender: str | None = None,
        since: float | None = None,
        until: float | None = None,
        calls: bool = True,
        before: int | None = None,
        limit: int = 50,
        count: bool = False,
    ) -> dict[str, Any]:
        """Chat lines in ``room_ids`` that match ``match`` (the index's own query, which
        ``search.match_query``
        made: never a person's text), newest first, at most ``limit`` (50 at most) with ``id < before``.

        This is the one place that knows the index: FTS5 on SQLite (``_search_sqlite``), a ``tsvector`` on
        Postgres (``_search_postgres``, §58.7), which answer alike: the same lines, order and snippets. The
        rooms are the caller's to choose: only rooms the person can see are ever passed (§44), and a message
        of another room is never read. ``sender`` is a screen name (any case); ``since`` and ``until`` bound
        the time; ``calls=False`` leaves out lines from a call. With ``count`` the answer also carries
        ``total`` (a count capped at ``SEARCH_COUNT_CAP``) and ``capped``.

        Returns ``{"hits": [{id, room_id, ts, sender_name, sender_kind, sender_harness, host,
        snippet}], "more": bool, ...}``; each snippet is the index's text with hits wrapped in the markers
        of ``nonce`` (``search.parse_snippet`` reads it)."""
        limit = max(1, min(int(limit), 50))
        if not room_ids or not match:
            return {"hits": [], "more": False, **({"total": 0, "capped": False} if count else {})}
        way = self._search_postgres if self.sql.backend == store_engine.POSTGRES else self._search_sqlite
        return way(
            room_ids,
            match,
            nonce=nonce,
            sender=sender,
            since=since,
            until=until,
            calls=calls,
            before=before,
            limit=limit,
            count=count,
        )

    def _search_sqlite(
        self,
        room_ids: list[int],
        match: str,
        *,
        nonce: str,
        sender: str | None,
        since: float | None,
        until: float | None,
        calls: bool,
        before: int | None,
        limit: int,
        count: bool,
    ) -> dict[str, Any]:
        """``search`` on SQLite's FTS5 index."""
        where = ["m.room_id IN (SELECT value FROM json_each(?))"]
        args: list[Any] = [json.dumps([int(r) for r in room_ids])]
        if sender is not None:
            where.append("m.sender_name = ? COLLATE NOCASE")
            args.append(sender)
        if since is not None:
            where.append("m.ts >= ?")
            args.append(float(since))
        if until is not None:
            where.append("m.ts < ?")
            args.append(float(until))
        if not calls:
            where.append("m.sender_kind != 'meeting'")
        base = (
            # CROSS JOIN fixes the order of the loops: the index walks its matches newest first and the
            # message is looked up by id, so a page of 50 does not sort every match of a common word
            "FROM messages_fts f CROSS JOIN messages m ON m.id = f.rowid"
            f" WHERE messages_fts MATCH ? AND {' AND '.join(where)}"
        )
        out: dict[str, Any] = {}
        if count:
            n = int(
                self.con.execute(
                    f"SELECT COUNT(*) FROM (SELECT 1 {base} LIMIT ?)",
                    (match, *args, self.SEARCH_COUNT_CAP + 1),
                ).fetchone()[0]
            )
            out["total"], out["capped"] = min(n, self.SEARCH_COUNT_CAP), n > self.SEARCH_COUNT_CAP
        page_args = [match, *args]
        page_where = ""
        if before is not None:
            page_where = " AND m.id < ?"
            page_args.append(int(before))
        # the snippet is made in this query, for the rows it emits: asked for afterwards by id, the index
        # writes one for every match of a common word first (74 ms for 100,000 lines, against 5 for this)
        opening, closing = markers(nonce)
        rows = self.con.execute(
            "SELECT m.id, m.room_id, m.ts, m.sender_name, m.sender_kind, m.sender_harness, m.sender_host,"
            f" snippet(messages_fts, 0, ?, ?, '\u2026', ?), {_LOOK.format('m')} "
            f"{base}{page_where} ORDER BY f.rowid DESC LIMIT ?",
            (opening, closing, SNIPPET_TOKENS, *page_args, limit + 1),
        ).fetchall()
        out["more"] = len(rows) > limit
        out["hits"] = [
            {
                "id": int(r[0]),
                "room_id": int(r[1]),
                "ts": float(r[2]),
                "sender_name": r[3],
                "sender_kind": r[4],
                "sender_harness": r[5],
                "host": r[6],
                "snippet": r[7] or "",
                "look": r[8],
            }
            for r in rows[:limit]
        ]
        return out

    def _search_postgres(
        self,
        room_ids: list[int],
        match: str,
        *,
        nonce: str,
        sender: str | None,
        since: float | None,
        until: float | None,
        calls: bool,
        before: int | None,
        limit: int,
        count: bool,
    ) -> dict[str, Any]:
        """``search`` on Postgres's index, ``messages_search`` (§58.7): its words are FTS5's tokens of each
        line, the query is the same terms as a ``tsquery`` (``_SearchScratch.query``), and each hit's
        snippet is the one FTS5 writes for it, so the answer is SQLite's. The filters are SQLite's, in
        Postgres's words: a screen name compares in the ``nocase`` collation, as NOCASE does there."""
        query = _SCRATCH.query(match)
        if query is None:  # every term was something FTS5 reads no token in: FTS5 matches nothing too
            return {"hits": [], "more": False, **({"total": 0, "capped": False} if count else {})}
        rooms = [int(r) for r in room_ids]
        where = [f"m.room_id IN ({_marks('r', len(rooms))})"]
        params: dict[str, Any] = {"q": query, **_binds("r", rooms)}
        if sender is not None:
            where.append("m.sender_name = :sender COLLATE nocase")
            params["sender"] = sender
        if since is not None:
            where.append("m.ts >= :since")
            params["since"] = float(since)
        if until is not None:
            where.append("m.ts < :until")
            params["until"] = float(until)
        if not calls:
            where.append("m.sender_kind != 'meeting'")
        base = (
            "FROM messages_search s JOIN messages m ON m.id = s.id"
            f" WHERE s.words @@ CAST(:q AS tsquery) AND {' AND '.join(where)}"
        )
        out: dict[str, Any] = {}
        with self.sql.tx():
            self._search_catch_up()
            if count:
                n = int(
                    self.sql.all(
                        text(f"SELECT COUNT(*) FROM (SELECT 1 {base} LIMIT :cap) c"),
                        {**params, "cap": self.SEARCH_COUNT_CAP + 1},
                    )[0][0]
                )
                out["total"], out["capped"] = min(n, self.SEARCH_COUNT_CAP), n > self.SEARCH_COUNT_CAP
            page_where = ""
            if before is not None:
                page_where = " AND m.id < :before"
                params["before"] = int(before)
            rows = self.sql.all(
                text(
                    "SELECT m.id, m.room_id, m.ts, m.sender_name, m.sender_kind, m.sender_harness,"
                    f" m.sender_host, m.text, {_LOOK.format('m')} {base}{page_where}"
                    " ORDER BY m.id DESC LIMIT :n"
                ),
                {**params, "n": limit + 1},
            )
        out["more"] = len(rows) > limit
        rows = rows[:limit]
        snippets = _SCRATCH.snippets([(int(r[0]), r[7]) for r in rows], match, nonce)
        out["hits"] = [
            {
                "id": int(r[0]),
                "room_id": int(r[1]),
                "ts": float(r[2]),
                "sender_name": r[3],
                "sender_kind": r[4],
                "sender_harness": r[5],
                "host": r[6],
                "snippet": snippets.get(int(r[0]), ""),
                "look": r[8],
            }
            for r in rows
        ]
        return out

    def _search_catch_up(self) -> int:
        """Write the words of every line the trigger marked and nothing has written yet (a line added or
        edited other than by ``insert_message``, and the lines already there when schema 66 made the
        index), so a search never misses one. Returns how many; none, almost always."""
        done = 0
        while True:
            rows = self.sql.all(PG_SEARCH_PENDING, {"n": PG_SEARCH_PENDING_BATCH})
            if not rows:
                return done
            vectors = [search.ts_vector(t) for t in _SCRATCH.tokens([r[1] for r in rows])]
            for r, words in zip(rows, vectors, strict=True):
                self.sql.run(PG_SEARCH_WORDS, {"id": int(r[0]), "words": words})
            done += len(rows)

    # ------------------------------------------------------------ the home page (#626, §55)
    def home_lines(
        self,
        room_id: int,
        me: str,
        question_since: float,
        done_since: float,
        window: int,
        skip_head: str,
        seen_id: int = 0,
    ) -> tuple[list[tuple[Message, bool]], list[Message]]:
        """What the home page reads from one room, in one pass over its newest ``window`` chat messages (the
        index walks them from the end, so the cost does not grow with the room's history) and SQL doing the
        finding, so only the few rows that matter are made into messages.

        Returns ``(questions, done)``. ``questions`` are the messages after ``me``'s own last one
        (in the window; one older than the window leaves them all) that name them or ``@humans``, or that
        reply to something they said, as ``(message, replies_to_me)``, oldest first. The name test is on the
        JSON text of ``mentions`` and is only a prefilter: the caller makes the exact check, so it never
        shows more than before. ``seen_id`` is how far ``me`` has read the room (``home_seen``): only messages
        after it are questions (#663). ``done`` is each agent's latest message since ``done_since`` that does
        not name ``me`` or ``@humans`` and does not start with ``skip_head`` (the review board's lines)."""
        rows = self.sql.all(
            HOME_LINES,
            {
                "room": room_id,
                "n": max(1, min(int(window), 500)),
                "me": me.lower(),
                "mention": f'"{me.lower()}"',
                "qs": question_since,
                "ds": done_since,
                "board": skip_head,
                "hl": len(skip_head),
                "seen": int(seen_id),
            },
        )
        questions = [(Message.from_row(r), bool(r["to_me"])) for r in rows if r["tag"] == "q"]
        done = [Message.from_row(r) for r in rows if r["tag"] == "d"]
        return questions, done

    def home_seen_marks(self, person_key: int) -> dict[int, int]:
        """How far a person has read each room (``room_id`` to the newest message id they were shown)."""
        return {int(r[0]): int(r[1]) for r in self.sql.all(HOME_SEEN_MARKS, {"person": person_key})}

    def home_mark_seen(self, person_key: int, room_id: int, seen_id: int) -> int:
        """Move a person's mark in a room forward to ``seen_id``, never back and never past the room's
        newest message (the caller has checked they may see the room). Returns the mark now."""
        with self.sql.tx():
            newest = self.last_message_id(room_id)
            upto = max(0, min(int(seen_id), newest))
            self.sql.run(HOME_MARK_SEEN, {"person": person_key, "room": room_id, "seen": upto})
            r = self.sql.one(HOME_SEEN_MARK, {"person": person_key, "room": room_id})
        assert r is not None  # just written, in the same transaction
        return int(r[0])

    def home_snoozes(self, person_key: int) -> dict[tuple[int, int], float]:
        """The boards a person set aside, ``(room_id, review_id)`` to when they pressed Not now."""
        return {
            (int(r[0]), int(r[1])): float(r[2]) for r in self.sql.all(HOME_SNOOZES, {"person": person_key})
        }

    def home_snooze(self, person_key: int, room_id: int, review_id: int, at: float) -> None:
        """Set a board aside for a person as of ``at`` (pressing it again moves the moment forward)."""
        with self.sql.tx():
            self.sql.run(HOME_SNOOZE, {"person": person_key, "room": room_id, "review": review_id, "at": at})

    def live_agents(self, now: float) -> tuple[list[Any], list[Any], dict[int, int]]:
        """What the home page's Live now needs from every room at once, in three queries: the members that
        are busy or hold a live claim, the live claims, and how many members each room has. It leaves out what
        ``members`` works out for the Members pane (queues, the wake time, the engine's parked state), none
        of which Live shows."""
        claim_rows = self.sql.all(LIVE_CLAIMS, {"now": now})
        member_rows = self.sql.all(LIVE_MEMBERS, {"now": now})
        counts = {int(r[0]): int(r[1]) for r in self.sql.all(ROOM_MEMBER_COUNTS)}
        return member_rows, claim_rows, counts

    def agent_sessions(self) -> list[Any]:
        """Every active membership with its session's state and clock facts, in one query, for the agents
        overview (§55.9): the status and its line, when it last changed state, and its newest signs of life
        (``last_seen``, ``last_say_at``, ``hooks_seen_at``). Rows that already exist, across every room (the
        caller keeps the rooms a person may see); nothing is written. Like ``live_agents``, it leaves out what
        ``members`` works out for one room's pane (queues, claims, the engine's parked state), because a
        build for fifty rooms asks for this once and not once for each room."""
        return self.sql.all(AGENT_SESSIONS)

    def meetings_ended_since(self, since: float) -> list[Meeting]:
        """Calls that ended at or after ``since``, in any room (the caller filters by who may see)."""
        return [Meeting.from_row(r) for r in self.sql.all(MEETINGS_ENDED_SINCE, {"since": since})]

    def meeting_lines(self, meeting_id: int) -> tuple[int, list[str]]:
        """How many lines a call posted, and the members those lines addressed (who it woke)."""
        rows = self.sql.all(MEETING_LINE_MENTIONS, {"id": meeting_id})
        woke: list[str] = []
        for (raw,) in rows:
            try:
                names = json.loads(raw or "[]")
            except ValueError:
                names = []
            for n in names:
                if isinstance(n, str) and n not in woke:
                    woke.append(n)
        return len(rows), woke

    # ------------------------------------------------------------ pinned decisions (#292, §48)
    def pins(self, room_id: int) -> list[Pin]:
        """A room's pins, in message order (the order they were said in)."""
        rows = self.sql.all(PINS, {"room": room_id})
        return [Pin(Message.from_row(r), r["pinned_by"], r["pinned_at"]) for r in rows]

    def pin_add(self, room_id: int, message_id: int, pinned_by: str, *, limit: int = MAX_PINS) -> bool:
        """Pin ``message_id`` in its room: False if it already was, ``Conflict`` once the room has
        ``limit`` pins. The count and the insert are one transaction, so two pins at once can't
        both take the last place."""
        with self.sql.tx():
            if self.sql.one(PIN_EXISTS, {"room": room_id, "message": message_id}):
                return False
            got = self.sql.one(PINS_COUNT, {"room": room_id})
            n = int(got[0]) if got is not None else 0
            if n >= limit:
                raise Conflict(f"{n} messages are pinned already")
            self.sql.run(
                PIN_INSERT,
                {"room": room_id, "message": message_id, "by": pinned_by[:100], "now": self.clock.now()},
            )
            return True

    def pin_remove(self, room_id: int, message_id: int) -> bool:
        """False if it wasn't pinned."""
        with self.sql.tx():
            return self.sql.run(PIN_DELETE, {"room": room_id, "message": message_id}) == 1

    # ---------------------------------------------------- memberships (reads)
    def active_names(self, room_id: int) -> list[str]:
        return [r[0] for r in self.sql.all(ACTIVE_NAMES, {"room": room_id})]

    def room_agent_names_ever(self, room_id: int) -> set[str]:
        """Names held by an agent in this room, including ended memberships (§37.6)."""
        return {r[0] for r in self.sql.all(ROOM_AGENT_NAMES_EVER, {"room": room_id})}

    def members(self, room_id: int) -> list[Member]:
        rows = self.sql.all(MEMBERS, {"room": room_id})
        return [
            Member(
                membership_id=r["membership_id"],
                participant_id=r["participant_id"],
                room_id=r["room_id"],
                name=r["screen_name"],
                harness=r["harness"],
                status=r["status"],
                tier=r["tier"],
                tier_note=r["tier_note"],
                away=r["away"],
                approval_mode=r["approval_mode"],
                held=bool(r["held"]),
                quiet=bool(r["quiet"]),
                coordinator=None if r["coordinator"] is None else _split_actions(r["coordinator"]),
                listen=bool(r["listen"]),
                call_voice=r["call_voice"],
                look=r["look"],
                own_look=r["own_look"],
                joined_at=r["joined_at"],
                queued=r["queued"],
                inflight=r["inflight"],
                host=r["host"],
                heard_at=r["heard_at"] or None,
                status_line=r["status_line"],
                status_line_at=r["status_line_at"],
                status_line_stale=bool(
                    r["status_line"]
                    and r["status_line_at"] is not None
                    and self.clock.now() - r["status_line_at"] >= STATUS_LINE_STALE_S
                ),
                status_line_remaining_s=(
                    max(0.0, STATUS_LINE_STALE_S - max(0.0, self.clock.now() - r["status_line_at"]))
                    if r["status_line"] and r["status_line_at"] is not None
                    else None
                ),
            )
            for r in rows
        ]

    def set_call_voice(self, membership_id: int, voice: str | None) -> None:
        """Pin the Kokoro voice this member speaks with on calls, or None for its default (§52.6). The shape
        is checked here and by the table; a bad one raises ``ValueError`` and changes nothing."""
        if voice is not None and not voices.valid(voice):
            raise ValueError("a voice is a-z, 0-9 and _, 1 to 32 characters")
        with self.sql.tx():
            self.sql.run(MEMBERSHIP_SET_CALL_VOICE, {"voice": voice, "id": membership_id})

    def find_member(self, room_id: int, name: str) -> Member | None:
        for m in self.members(room_id):
            if m.name.lower() == name.lower():
                return m
        return None

    def claims_for_room(self, room_id: int, now: float | None = None) -> list[claims.Claim]:
        """Active claims for the buddy list and claim policy, with their current holder.
        ``now`` defaults to the clock; a caller that has already read it passes it, so one
        instant decides what is live."""
        rows = self.sql.all(
            ROOM_LIVE_CLAIMS, {"room": room_id, "now": self.clock.now() if now is None else now}
        )
        return [claims.Claim(r[0], r[1], r[2], r[3], r[4]) for r in rows]

    def claims_elsewhere(
        self, room_id: int, participant_id: int, key_norm: str, now: float
    ) -> list[claims.Claim]:
        """Active claims on ``key_norm`` held in other rooms by other sessions (#817): what a new claim of
        this room's member must not collide with. A session in two rooms is one holder, so its own
        claims in another room are left out. Each carries its room and the holder's device."""
        rows = self.sql.all(
            CLAIMS_ELSEWHERE,
            {"key_norm": key_norm, "room": room_id, "participant": participant_id, "now": now},
        )
        return [claims.Claim(r[0], r[1], r[2], r[3], r[4], r[5], r[6] or "") for r in rows]

    def move_claim(
        self, room_id: int, membership_id: int, key: str, ttl: int, note: str = ""
    ) -> claims.Decision:
        """Apply the pure policy in one transaction; expired or ended claims cannot block.

        ``note`` is already cleaned. Empty on a renewal keeps the stored note. A key is one name across
        every room (#817): another session's live claim on it in another room refuses a new claim.
        """
        now = self.clock.now()
        key_norm = key.casefold()
        with self.sql.tx():
            self.sql.run(CLAIMS_PURGE, {"now": now})
            mine = self.sql.one(MEMBERSHIP_PARTICIPANT, {"id": membership_id})
            decision = claims.decide(
                self.claims_for_room(room_id),
                membership_id,
                key,
                ttl,
                now,
                note,
                self.claims_elsewhere(room_id, mine[0], key_norm, now) if mine is not None else [],
            )
            where = {"room": room_id, "key_norm": key_norm, "membership": membership_id}
            if decision.action == "acquired":
                self.sql.run(
                    CLAIM_INSERT, {**where, "key": key, "expires": decision.expires_at, "note": decision.note}
                )
            elif decision.action == "renewed":
                self.sql.run(CLAIM_RENEW, {**where, "expires": decision.expires_at, "note": decision.note})
            elif decision.action == "released":
                self.sql.run(CLAIM_RELEASE, where)
        return decision

    def set_held(self, membership_id: int, held: bool) -> None:
        now = self.clock.now()
        with self.sql.tx():
            self.sql.run(
                MEMBERSHIP_SET_HELD, {"held": int(held), "at": now if held else None, "id": membership_id}
            )

    def set_listen(self, membership_id: int, on: bool, call_id: int, limit: int = 40) -> bool:
        """Set listening for an open call. Switching off/on never resets that call's cap (§52.1), and
        neither does leaving and joining again: a membership new to this call starts from the most an
        earlier membership of the same participant or name in this room spent on it (§52.3)."""
        with self.sql.tx():
            got = self.sql.one(LISTEN_SPENT, {"call": call_id, "id": membership_id})
            spent = got[0] if got is not None else 0
            n = self.sql.run(
                MEMBERSHIP_SET_LISTEN,
                {"on": int(on), "call": call_id, "spent": spent, "id": membership_id, "limit": limit},
            )
            return n == 1

    def count_listen_wake(self, membership_id: int, limit: int) -> bool:
        """Spend a listening turn when offered, even if lost. True only when it reaches the cap."""
        with self.sql.tx():
            n = self.sql.run(LISTEN_WAKE_COUNT, {"limit": limit, "id": membership_id})
            row = self.sql.one(MEMBERSHIP_LISTEN, {"id": membership_id})
            return n == 1 and row is not None and not row[0]

    def set_quiet(self, membership_id: int, quiet: bool) -> None:
        """Wake this member only for what is addressed to it (#548, §50), or not."""
        with self.sql.tx():
            self.sql.run(MEMBERSHIP_SET_QUIET, {"quiet": int(quiet), "id": membership_id})

    # ------------------------------------------------ the room's coordinator (#976, §50.2)
    def coordinator(self, room_id: int) -> Coordinator | None:
        """The room's coordinator, if its membership is still in the room: a row whose membership has ended
        is not one (a resumed join moves it, ``move_coordinator``; any other end removes it)."""
        r = self.sql.one(COORDINATOR_OF_ROOM, {"room": room_id})
        if r is None:
            return None
        return Coordinator(
            room_id=r["room_id"],
            membership_id=r["membership_id"],
            name=r["screen_name"],
            actions=_split_actions(r["actions"]),
            named_by=r["named_by"],
            named_by_person=r["named_by_person"],
            named_at=r["named_at"],
        )

    def coordinator_of(self, membership_id: int) -> Coordinator | None:
        """``membership_id``'s coordinator role, in the room it was named in, or None."""
        r = self.sql.one(COORDINATOR_ROOM_OF, {"membership": membership_id})
        if r is None:
            return None
        got = self.coordinator(r["room_id"])
        return got if got is not None and got.membership_id == membership_id else None

    def set_coordinator(
        self,
        room_id: int,
        membership_id: int,
        actions: Sequence[str],
        named_by: str,
        named_by_person: int | None,
    ) -> None:
        """Name the room's coordinator, or change its actions; another member replaces the first (one a
        room). The membership must be this room's and still in it. The keys are the caller's to have checked
        (``commands``); the table refuses an overlong list."""
        with self.sql.tx():
            ok = self.sql.one(MEMBERSHIP_IN_ROOM, {"id": membership_id, "room": room_id})
            if ok is None:
                raise StoreError("the coordinator must be a member of the room")
            self.sql.run(COORDINATOR_DELETE_FOR, {"room": room_id, "membership": membership_id})
            self.sql.run(
                COORDINATOR_INSERT,
                {
                    "room": room_id,
                    "membership": membership_id,
                    "actions": ",".join(actions),
                    "named_by": named_by[:100],
                    "named_by_person": named_by_person,
                    "now": self.clock.now(),
                },
            )

    def clear_coordinator(self, room_id: int) -> bool:
        """Remove the room's coordinator. True when there was one."""
        with self.sql.tx():
            return self.sql.run(COORDINATOR_CLEAR, {"room": room_id}) > 0

    def move_coordinator(self, old_membership_id: int, new_membership_id: int) -> None:
        """A resumed join (#304, #974) takes over its old membership's role, in the transaction that creates
        the new membership, so the room is never without it between the two."""
        with self.sql.tx():
            self.sql.run(COORDINATOR_MOVE, {"new": new_membership_id, "old": old_membership_id})

    def coordinator_uses(self, membership_id: int, since: float) -> list[float]:
        """When this coordinator ran a command since ``since``, oldest first: what its rate limit counts."""
        return [r[0] for r in self.sql.all(COORDINATOR_USES, {"membership": membership_id, "since": since})]

    def end_membership(self, membership_id: int, reason: str) -> None:
        """Leave, removal or session end: revoke the open deliveries and the claims. The coordinator role
        goes with the membership, except for the endings a resumed join can take back (``ROLE_KEPT_ON_END``),
        where it stays until that join moves it (#976)."""
        now = self.clock.now()
        with self.sql.tx():
            self.sql.run(CLAIMS_DELETE_OF, {"membership": membership_id})
            if reason not in ROLE_KEPT_ON_END:
                self.sql.run(COORDINATOR_DELETE_OF, {"membership": membership_id})
            self.sql.run(MEMBERSHIP_END, {"now": now, "reason": reason, "id": membership_id})
            self.sql.run(DELIVERIES_REVOKE_OF, {"membership": membership_id})
            self.sql.run(BATCHES_CANCEL_OF, {"now": now, "reason": reason, "membership": membership_id})

    def membership_delivery_counts(self, membership_id: int) -> dict[str, int]:
        rows = self.sql.all(DELIVERY_STATE_COUNTS, {"membership": membership_id})
        return {r[0]: r[1] for r in rows}

    # --------------------------------------------- member detail (the Inspector, §29)
    # Read-only queries behind the web UI's Inspector (GET /api/rooms/{slug}/members/{name}).
    # None of them selects message text: the Inspector shows ids and times, and the browser
    # resolves ids against the history it already holds. RoomService.member_detail whitelists
    # every field before it leaves the broker.
    def member_times(self, membership_id: int) -> dict[str, Any] | None:
        """One membership's clock facts: ``joined_at`` and ``held_at`` (the membership), the
        participant's ``status_at``, ``status_src``, ``last_seen`` and ``last_say_at``, and
        ``last_pass_at`` (its newest ``pass`` event in this membership). None if no such row."""
        r = self.sql.one(MEMBER_TIMES, {"id": membership_id})
        return {k: r[k] for k in r.keys()} if r is not None else None

    def pending_deliveries(self, membership_id: int, limit: int = 50) -> list[tuple[int, int]]:
        """``(message_id, prio)`` of the member's queued (pending) deliveries, oldest first."""
        rows = self.sql.all(PENDING_DELIVERIES, {"membership": membership_id, "n": limit})
        return [(int(r[0]), int(r[1])) for r in rows]

    # The events the Inspector's delivery timeline shows (the delivery engine's and pass()).
    TIMELINE_EVENT_KINDS = (
        "offer",
        "expire",
        "cancel",
        "parked",
        "unparked",
        "rearm",
        "requeue",
        "watchdog_remind",
        "watchdog_escalate",
        "pass",
    )

    def member_timeline(self, membership_id: int, since: float, limit: int = 6) -> list[dict[str, Any]]:
        """The newest ``limit`` delivery events of a membership since ``since``, plus its own
        chat messages as ``said`` entries (id and time only, never text), oldest first.
        Each entry: ``{"ts", "kind", "data": dict, "id": message id for 'said' else None}``.
        The caller whitelists ``data``: it is engine-internal and never leaves as is."""
        kinds = {f"k{i}": k for i, k in enumerate(self.TIMELINE_EVENT_KINDS)}
        rows = self.sql.all(
            _member_timeline(len(kinds)), {"membership": membership_id, "since": since, "n": limit, **kinds}
        )
        out = []
        for r in reversed(rows):
            try:
                data = json.loads(r["data"]) if r["data"] else {}
            except ValueError:  # pragma: no cover - the broker writes events as JSON only
                data = {}
            out.append(
                {
                    "ts": r["ts"],
                    "kind": r["kind"],
                    "data": data if isinstance(data, dict) else {},
                    "id": r["mid"],
                }
            )
        return out

    def offer_senders(
        self, membership_id: int, message_ids: Sequence[int]
    ) -> list[tuple[int, str, str | None]]:
        """``(prio, sender_name, sender_host)`` of the member's deliveries of these messages,
        in id order (the Inspector's "from" list of an offer). At most 20 ids are looked up."""
        ids = {f"k{i}": m for i, m in enumerate([int(i) for i in message_ids][:20])}
        if not ids:
            return []
        rows = self.sql.all(_offer_senders(len(ids)), {"membership": membership_id, **ids})
        return [(int(r[0]), r[1], r[2]) for r in rows]

    def batch_expiry_counts(self, membership_id: int) -> dict[str, int]:
        rows = self.sql.all(BATCH_EXPIRY_COUNTS, {"membership": membership_id})
        return {r[0]: r[1] for r in rows}

    def count_active_members(self) -> int:
        r = self.sql.one(ACTIVE_MEMBERS_COUNT)
        assert r is not None  # a COUNT always has its row
        return int(r[0])

    # ----------------------------------------------------------------- events
    def add_event(
        self,
        kind: str,
        *,
        room_id: int | None = None,
        membership_id: int | None = None,
        participant_id: int | None = None,
        data: dict[str, Any] | None = None,
    ) -> int:
        now = self.clock.now()
        with self.sql.tx():
            row = self.sql.all(
                EVENT_INSERT,
                {
                    "now": now,
                    "room": room_id,
                    "membership": membership_id,
                    "participant": participant_id,
                    "kind": kind,
                    "data": json.dumps(data or {}),
                },
            )[0]
            return int(row[0])

    def recent_events(
        self,
        *,
        room_id: int | None = None,
        kinds: Iterable[str] | None = None,
        limit: int = 10,
    ) -> list[Event]:
        args: dict[str, Any] = {"n": limit}
        if room_id is not None:
            args["room"] = room_id
        n_kinds = None
        if kinds is not None:
            listed = list(kinds)
            if not listed:
                return []  # no kind is any of none (SQLite's ``IN ()``, which Postgres can't parse)
            n_kinds = len(listed)
            args |= {f"k{i}": k for i, k in enumerate(listed)}
        stmt = _recent_events(room_id is not None, n_kinds)
        return [Event.from_row(r) for r in self.sql.all(stmt, args)]

    # ------------------------------------------------------------ web sessions
    def web_session_create(
        self, id_hash: str, ttl_s: float, via: str | None = None, person_id: int | None = None
    ) -> None:
        """``via`` (schema 3, DESIGN.md §31.2): how the session was made, ``login-link``,
        ``claim``, ``passkey:<name>`` or ``password``. ``person_id`` (schema 4, §32.2): whose
        it is, None for the owner (and for everyone on a desktop broker)."""
        now = self.clock.now()
        with self.sql.tx():
            self.sql.run(
                WEB_SESSION_INSERT,
                {"id_hash": id_hash, "now": now, "expires": now + ttl_s, "via": via, "person": person_id},
            )

    def web_session_person(self, id_hash: str) -> int | None:
        """Whose session this is: a person's id, or None for the owner."""
        r = self.sql.one(WEB_SESSION_PERSON, {"id_hash": id_hash})
        return int(r[0]) if r and r[0] is not None else None

    def web_sessions_of(self, person_id: int | None) -> list[str]:
        """The id hashes of one person's sessions (None: the owner's)."""
        if person_id is None:
            rows = self.sql.all(WEB_SESSIONS_OF_OWNER)
        else:
            rows = self.sql.all(WEB_SESSIONS_OF, {"person": person_id})
        return [str(r[0]) for r in rows]

    def web_session_delete_person(self, person_id: int | None) -> list[str]:
        """Sign one person out everywhere (None: the owner): their sessions' id hashes."""
        with self.sql.tx():
            gone = self.web_sessions_of(person_id)
            for h in gone:
                self.sql.run(WEB_SESSION_DELETE, {"id_hash": h})
        return gone

    def web_session_via(self, id_hash: str) -> str | None:
        r = self.sql.one(WEB_SESSION_VIA, {"id_hash": id_hash})
        return r[0] if r else None

    def web_session_active(self, id_hash: str) -> bool:
        """Check a notification recipient without sliding a session's expiry (DESIGN.md §57.1)."""
        return self.sql.one(WEB_SESSION_ACTIVE, {"id_hash": id_hash, "now": self.clock.now()}) is not None

    def web_session_touch(self, id_hash: str, ttl_s: float) -> bool:
        """True when the session exists and hasn't expired; slides its expiry."""
        now = self.clock.now()
        with self.sql.tx():
            r = self.sql.one(WEB_SESSION_EXPIRES, {"id_hash": id_hash})
            if r is None:
                return False
            if r[0] <= now:
                self.sql.run(WEB_SESSION_DELETE, {"id_hash": id_hash})
                return False
            self.sql.run(WEB_SESSION_SLIDE, {"now": now, "expires": now + ttl_s, "id_hash": id_hash})
            return True

    def web_session_delete(self, id_hash: str) -> int:
        with self.sql.tx():
            return self.sql.run(WEB_SESSION_DELETE, {"id_hash": id_hash})

    def web_session_delete_all(self) -> int:
        with self.sql.tx():
            return self.sql.run(WEB_SESSIONS_DELETE_ALL)

    def web_session_purge(self) -> int:
        now = self.clock.now()
        with self.sql.tx():
            return self.sql.run(WEB_SESSIONS_PURGE, {"now": now})

    def web_session_valid(self, id_hash: str) -> bool:
        """Non-sliding check (used to drop WebSockets of expired or revoked sessions)."""
        r = self.sql.one(WEB_SESSION_EXPIRES, {"id_hash": id_hash})
        return r is not None and r[0] > self.clock.now()

    def web_session_count(self) -> int:
        return int(self.sql.all(WEB_SESSIONS_COUNT)[0][0])

    # ------------------------------------------------------------------- meta
    def meta_get(self, key: str) -> str | None:
        r = self.sql.one(META_GET, {"key": key})
        return str(r[0]) if r else None

    def ping(self) -> None:
        """One cheap read that reaches the database, for ``/readyz`` (§30.3): raises one of ``store_engine.
        DB_ERRORS`` when it can't be read. On Postgres it is a round trip to the server; on SQLite,
        ``_ping_sqlite``."""
        if self.sql.backend == store_engine.POSTGRES:
            self.sql.one(PING_POSTGRES)
            return
        self._ping_sqlite()

    def _ping_sqlite(self) -> None:
        """SQLite's probe. The connection's page cache goes first: a warm connection answers this SELECT from
        memory, and says all is well with every disk read failing (#953). Only the event loop uses this
        connection, so the shorter wait for a lock is the probe's alone, and it is put back."""
        busy_ms = self.con.execute("PRAGMA busy_timeout").fetchone()[0]
        self.con.execute(f"PRAGMA busy_timeout={PING_BUSY_MS}").fetchall()
        try:
            self.con.execute("PRAGMA shrink_memory").fetchall()
            self.con.execute("SELECT 1 FROM meta LIMIT 1").fetchone()
        finally:
            self.con.execute(f"PRAGMA busy_timeout={int(busy_ms)}").fetchall()

    def checkpoint(self, mode: str = "PASSIVE") -> None:
        """SQLite's WAL checkpoint (``db.checkpoint``: the maintenance loop's ``PASSIVE``, the shutdown's
        ``TRUNCATE``); nothing on Postgres, whose server keeps its own log."""
        if self.sql.backend == store_engine.POSTGRES:
            return
        self._checkpoint_sqlite(mode)

    def _checkpoint_sqlite(self, mode: str) -> None:
        db.checkpoint(self.con, mode)

    def meta_set(self, key: str, value: str) -> None:
        with self.sql.tx():
            self.sql.run(META_SET, {"key": key, "value": value})

    INSTANCE_KEY = "instance_id"

    def instance_id(self) -> str | None:
        """This home's immutable instance id (§57.3), or None before ``db.ensure_instance_id`` ran (a
        database an older release made)."""
        v = self.meta_get(self.INSTANCE_KEY)
        return v if v and re.fullmatch(r"[0-9a-f]{32}", v) else None

    def meta_delete(self, key: str) -> None:
        with self.sql.tx():
            self.sql.run(META_DELETE, {"key": key})

    # ---------------------------------------------------------- the owner (§31)
    # A hosted broker has one owner: whoever claimed it (DESIGN.md §31.3). ``owner_handle``
    # is WebAuthn's user id for that one owner (16 random bytes, hex in ``meta``); the
    # passkeys are the owner's. ``reset_owner`` is SWITCHBOARD_RESET_OWNER, once per value.
    def owner_handle(self) -> bytes | None:
        v = self.meta_get("owner_handle")
        return bytes.fromhex(v) if v else None

    def owner_claimed_at(self) -> float | None:
        v = self.meta_get("owner_claimed_at")
        return float(v) if v else None

    def claim_owner(self, handle: bytes) -> None:
        if len(handle) != 16:
            raise ValueError("an owner handle is 16 bytes")
        now = self.clock.now()
        with self.sql.tx():
            self.meta_set("owner_handle", handle.hex())
            self.meta_set("owner_claimed_at", repr(now))

    def reset_owner_applied(self) -> str | None:
        return self.meta_get("reset_owner_applied")

    def reset_owner(self, applied: str) -> dict[str, int]:
        """The owner reset (DESIGN.md §31.5), in one transaction: every passkey and web
        session is deleted, the owner is cleared, and ``applied`` (the hash of the
        SWITCHBOARD_RESET_OWNER value acted on) is recorded, so the same value never resets
        again. Returns what it removed or changed."""
        now = self.clock.now()
        with self.sql.tx():
            n_keys = self.sql.run(PASSKEYS_DELETE_ALL)
            n_sess = self.sql.run(WEB_SESSIONS_DELETE_ALL)
            n_people = self.sql.run(PEOPLE_REMOVE_ALL, {"now": now})
            self.meta_delete("owner_password")
            self.meta_delete("owner_email")
            self.meta_delete("owner_first_name")
            self.meta_delete("owner_last_name")
            self.meta_delete("owner_name")
            self.meta_delete("owner_handle")
            self.meta_delete("owner_claimed_at")
            self.meta_set("reset_owner_applied", applied)
        return {"passkeys": n_keys, "sessions": n_sess, "people": n_people}

    # --------------------------------------------------------------- passkeys
    def passkey_add(
        self,
        credential_id: bytes,
        public_key: bytes,
        name: str,
        aaguid: str | None,
        sign_count: int = 0,
        person_id: int | None = None,
    ) -> PasskeyRow:
        """``person_id``: whose passkey (None: the owner's)."""
        if not credential_id or len(credential_id) > 1023 or not public_key:
            raise ValueError("a passkey needs a credential id and a public key")
        now = self.clock.now()
        with self.sql.tx():
            self.sql.run(
                PASSKEY_INSERT,
                {
                    "credential_id": credential_id,
                    "public_key": public_key,
                    "sign_count": int(sign_count),
                    "name": name,
                    "aaguid": aaguid,
                    "now": now,
                    "person": person_id,
                },
            )
        got = self.passkey(credential_id)
        assert got is not None
        return got

    def passkey(self, credential_id: bytes) -> PasskeyRow | None:
        r = self.sql.one(PASSKEY, {"credential_id": credential_id})
        return PasskeyRow.from_row(r) if r else None

    def passkeys(self) -> list[PasskeyRow]:
        return [PasskeyRow.from_row(r) for r in self.sql.all(PASSKEYS)]

    def passkey_count(self) -> int:
        """Everyone's: whether anyone can sign in with a passkey here."""
        return int(self.sql.all(PASSKEYS_COUNT)[0][0])

    def passkeys_of(self, person_id: int | None) -> list[PasskeyRow]:
        """One person's passkeys (None: the owner's)."""
        if person_id is None:
            rows = self.sql.all(PASSKEYS_OF_OWNER)
        else:
            rows = self.sql.all(PASSKEYS_OF, {"person": person_id})
        return [PasskeyRow.from_row(r) for r in rows]

    def passkey_used(self, credential_id: bytes, sign_count: int) -> bool:
        """A sign-in with this passkey succeeded now: its last use and the counter it sent."""
        now = self.clock.now()
        with self.sql.tx():
            n = self.sql.run(
                PASSKEY_USED, {"sign_count": int(sign_count), "now": now, "credential_id": credential_id}
            )
            return n == 1

    # ----------------------------------------------------------------- people
    # Everyone but the owner (DESIGN.md §32): the owner adds them by name in the admin
    # section, with a one-time password to hand over. A removed person keeps their row, so
    # their messages keep their name, and loses their password, passkeys and sessions at once.
    def person(self, person_id: int) -> PersonRow | None:
        r = self.sql.one(PERSON, {"id": person_id})
        return PersonRow.from_row(r) if r else None

    def person_named(self, name: str) -> PersonRow | None:
        """The active person with this name (any case)."""
        r = self.sql.one(PERSON_NAMED, {"name": name})
        return PersonRow.from_row(r) if r else None

    def person_by_handle(self, handle: bytes) -> PersonRow | None:
        r = self.sql.one(PERSON_BY_HANDLE, {"handle": handle})
        return PersonRow.from_row(r) if r else None

    # ------------------------------------------------------- emails (#192, §39)
    # Each person, and the owner (a meta row), may have one email: who they are when they sign
    # in, with a password or with Google. One active person per email; the owner's is apart.
    def owner_email(self) -> str | None:
        return self.meta_get("owner_email")

    def owner_name(self) -> str | None:
        """The owner's name in the rooms as renamed in Settings (#114), or None: then config's."""
        return self.meta_get("owner_name")

    def set_owner_name(self, name: str) -> None:
        self.meta_set("owner_name", name)

    def person_rename(self, person_id: int, name: str) -> None:
        """A person's new name in the rooms (#114). Raises ValueError when an active person has
        it already."""
        with self.sql.tx():
            other = self.person_named(name)
            if other is not None and other.id != person_id:
                raise ValueError("that name is taken")
            self.sql.run(PERSON_RENAME, {"name": name, "id": person_id})

    def active_agent_names(self) -> list[str]:
        """Every screen name an agent holds in an open membership, in any room."""
        return [r[0] for r in self.sql.all(ACTIVE_AGENT_NAMES)]

    def agent_name_reserved(self, name: str, since: float) -> bool:
        """An agent holds this name in any room, or left it within the reuse window."""
        return self.sql.one(AGENT_NAME_RESERVED, {"name": name, "since": since}) is not None

    def owner_names(self) -> tuple[str | None, str | None]:
        """The owner's first and last name (#192, §39.6), or None for each not set."""
        return self.meta_get("owner_first_name"), self.meta_get("owner_last_name")

    def set_names(self, person_id: int | None, first_name: str | None, last_name: str | None) -> None:
        """Set (or clear, with None) a person's first and last name, or the owner's (None)."""
        with self.sql.tx():
            if person_id is None:
                for key, value in (("owner_first_name", first_name), ("owner_last_name", last_name)):
                    if value is None:
                        self.meta_delete(key)
                    else:
                        self.meta_set(key, value)
            else:
                self.sql.run(
                    PERSON_SET_NAMES, {"first_name": first_name, "last_name": last_name, "id": person_id}
                )

    def person_by_email(self, email: str) -> PersonRow | None:
        r = self.sql.one(PERSON_BY_EMAIL, {"email": email})
        return PersonRow.from_row(r) if r else None

    def retire_one_time(self, person_id: int) -> None:
        """A person who signed in with Google no longer needs the one-time password they were
        invited with: it stops working, and they're never asked to choose a password."""
        with self.sql.tx():
            self.sql.run(PERSON_RETIRE_ONE_TIME, {"id": person_id})

    def set_email(self, person_id: int | None, email: str | None) -> None:
        """Set (or clear, with None) the email of a person, or of the owner (None). Raises
        Conflict when someone else already has it."""
        with self.sql.tx():
            if email is not None:
                if person_id is None:
                    taken = self.sql.one(EMAIL_HELD, {"email": email})
                else:
                    taken = self.sql.one(EMAIL_HELD_BY_OTHER, {"email": email, "person": person_id})
                owner = self.meta_get("owner_email")
                if taken is not None or (person_id is not None and owner == email):
                    raise Conflict("someone else already has that email")
            if person_id is None:
                if email is None:
                    self.meta_delete("owner_email")
                else:
                    self.meta_set("owner_email", email)
            else:
                self.sql.run(PERSON_SET_EMAIL, {"email": email, "id": person_id})

    def people(self) -> list[PersonRow]:
        """The active people, in the order they were added."""
        return [PersonRow.from_row(r) for r in self.sql.all(PEOPLE)]

    def person_add(
        self,
        name: str,
        handle: bytes,
        one_time_hash: str,
        ttl_s: float,
        email: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> PersonRow:
        """A new person with a one-time password (its hash), good for ``ttl_s``, and their
        email and first and last name if given (#192). Raises ValueError when an active person
        has that name already, and Conflict when someone (the owner included) has that email."""
        if len(handle) != 16:
            raise ValueError("a person's handle is 16 bytes")
        now = self.clock.now()
        with self.sql.tx():
            if self.person_named(name) is not None:
                raise ValueError("that name is taken")
            if email is not None and (self.person_by_email(email) is not None or self.owner_email() == email):
                raise Conflict("someone else already has that email")
            pid = int(
                self.sql.all(
                    PERSON_INSERT,
                    {
                        "name": name,
                        "handle": handle,
                        "one_time_hash": one_time_hash,
                        "expires": now + ttl_s,
                        "now": now,
                        "email": email,
                        "first_name": first_name,
                        "last_name": last_name,
                    },
                )[0][0]
            )
        got = self.person(pid)
        assert got is not None
        return got

    def person_one_time_password(self, person_id: int, one_time_hash: str, ttl_s: float) -> list[str] | None:
        """The owner's reset: a new one-time password replaces the person's password, and
        their sessions end (they sign in with it and choose a new one; their passkeys stay).
        Returns the ended sessions' id hashes, or None if there is no such active person."""
        now = self.clock.now()
        with self.sql.tx():
            args = {"hash": one_time_hash, "expires": now + ttl_s, "id": person_id}
            if self.sql.run(PERSON_ONE_TIME_PASSWORD, args) != 1:
                return None
            return self.web_session_delete_person(person_id)

    def person_set_password(self, person_id: int, password_hash: str | None) -> bool:
        """The person chose their own password (or, with None, a passkey instead of one):
        the one-time password is gone and nothing is left to reset."""
        with self.sql.tx():
            return self.sql.run(PERSON_SET_PASSWORD, {"hash": password_hash, "id": person_id}) == 1

    def person_remove(self, person_id: int) -> list[str] | None:
        """In one transaction: the person is removed, their password and passkeys deleted, their
        agent tokens revoked (§49.1) and their sessions ended. Returns the ended sessions' id
        hashes, or None if there was no such active person."""
        now = self.clock.now()
        with self.sql.tx():
            if self.sql.run(PERSON_REMOVE, {"now": now, "id": person_id}) != 1:
                return None
            self.sql.run(PASSKEYS_DELETE_OF, {"person": person_id})
            self.sql.run(AGENT_TOKENS_REVOKE_OF, {"now": now, "person": person_id})
            self.sql.run(MCP_SESSIONS_DELETE_OF, {"person": person_id})
            self.sql.run(ROUTINE_WAKES_DELETE_OF, {"person": person_id})  # their routine wakes go too (#1060)
            return self.web_session_delete_person(person_id)

    def person_set_admin(self, person_id: int, admin: bool) -> bool:
        """Set or clear a person's admin (#569, §51). Returns False when there is no such
        active person. Removing them clears it too (``person_remove``), and a later add is
        a new row, so it starts off."""
        with self.sql.tx():
            return self.sql.run(PERSON_SET_ADMIN, {"admin": 1 if admin else 0, "id": person_id}) == 1

    # ------------------------------------------------------ agent tokens (#382, §49.1)
    # NULL ``person_id`` is the owner, as on passkeys and machines. One live token per device.
    def agent_token_add(
        self,
        person_id: int | None,
        device: str,
        token_hash: str,
        via: str = "token",
        client_name: str | None = None,
        *,
        cloud: bool = False,
        signed_in_from: str | None = None,
    ) -> AgentTokenRow | None:
        """A new live token for ``device``, or None when a live one has that name already. ``via`` is
        how it was made: ``token`` (typed in Settings) or ``oauth`` (a browser sign-in, §49.9, with
        the name the agent gave itself). ``cloud``: a cloud agent's token (§49.16), typed in Settings or
        signed in through an https address an admin allows (#1055), whose host is ``signed_in_from``."""
        if not valid_host(device) or len(token_hash) != 64 or via not in ("token", "oauth"):
            raise ValueError("an agent token needs a device name and a sha256")
        if cloud and via == "oauth" and not signed_in_from:
            raise ValueError("a cloud agent's sign-in names the host it was signed in from")
        if signed_in_from is not None and not (cloud and via == "oauth" and 0 < len(signed_in_from) <= 200):
            raise ValueError("only a cloud agent's sign-in has a host it was signed in from")
        with self.sql.tx():
            r = self.sql.one(
                AGENT_TOKEN_INSERT,
                {
                    "person": person_id,
                    "device": device,
                    "token_hash": token_hash,
                    "now": self.clock.now(),
                    "via": via,
                    "client_name": client_name,
                    "cloud": 1 if cloud else 0,
                    "signed_in_from": signed_in_from,
                },
            )
        return AgentTokenRow.from_row(r) if r is not None else None

    def agent_tokens_of(self, person_id: int | None) -> list[AgentTokenRow]:
        """One person's live tokens (None: the owner's), oldest first."""
        if person_id is None:
            rows = self.sql.all(AGENT_TOKENS_OF_OWNER)
        else:
            rows = self.sql.all(AGENT_TOKENS_OF, {"person": person_id})
        return [AgentTokenRow.from_row(r) for r in rows]

    def agent_token_for_device(self, device: str) -> AgentTokenRow | None:
        """The live token named ``device``, whoever's it is."""
        r = self.sql.one(AGENT_TOKEN_FOR_DEVICE, {"device": device})
        return AgentTokenRow.from_row(r) if r else None

    def agent_token_by_id(self, token_id: int) -> AgentTokenRow | None:
        """The token with this id, revoked or not (a hosted call names the token that opened it)."""
        r = self.sql.one(AGENT_TOKEN_BY_ID, {"id": token_id})
        return AgentTokenRow.from_row(r) if r else None

    def agent_token_by_hash(self, token_hash: str) -> AgentTokenRow | None:
        """The live token whose sha256 this is."""
        r = self.sql.one(AGENT_TOKEN_BY_HASH, {"token_hash": token_hash})
        return AgentTokenRow.from_row(r) if r else None

    def agent_token_revoke(self, token_id: int, person_id: int | None) -> AgentTokenRow | None:
        """Revoke one of ``person_id``'s live tokens; the row, revoked, or None when it isn't
        theirs or isn't live."""
        now = self.clock.now()
        with self.sql.tx():
            if person_id is None:
                n = self.sql.run(AGENT_TOKEN_REVOKE_OWNER, {"now": now, "id": token_id})
            else:
                n = self.sql.run(AGENT_TOKEN_REVOKE_OF, {"now": now, "id": token_id, "person": person_id})
            if n != 1:
                return None
            # a revoked token opens nothing again: what its MCP sessions were goes with it (#823)
            self.sql.run(MCP_SESSIONS_DELETE_TOKEN, {"token": token_id})
            self.sql.run(ROUTINE_WAKE_DELETE_TOKEN, {"token": token_id})  # and its routine wake (#1060)
            r = self.sql.all(AGENT_TOKEN_BY_ID, {"id": token_id})[0]
        return AgentTokenRow.from_row(r)

    def agent_token_revoke_id(self, token_id: int) -> AgentTokenRow | None:
        """Revoke a live token whoever's it is: for the broker's own reasons (a sign-in's code was
        used twice, §49.9), never on a person's say-so. The row, revoked, or None when it isn't live."""
        with self.sql.tx():
            if self.sql.run(AGENT_TOKEN_REVOKE_ID, {"now": self.clock.now(), "id": token_id}) != 1:
                return None
            # a revoked token opens nothing again: what its MCP sessions were goes with it (#823)
            self.sql.run(MCP_SESSIONS_DELETE_TOKEN, {"token": token_id})
            self.sql.run(ROUTINE_WAKE_DELETE_TOKEN, {"token": token_id})  # and its routine wake (#1060)
            r = self.sql.all(AGENT_TOKEN_BY_ID, {"id": token_id})[0]
        return AgentTokenRow.from_row(r)

    def agent_token_used(self, token_id: int) -> None:
        """An agent used this token now (the list shows when it was last used)."""
        with self.sql.tx():
            self.sql.run(AGENT_TOKEN_USED, {"now": self.clock.now(), "id": token_id})

    # ------------------------------------------- a cloud agent's routine wake (#1060, #1064, §49.17)
    # One row a cloud token's named agent: the wake belongs to the agent, not its token.
    def routine_wake_get(self, token_id: int, name: str) -> dict[str, Any] | None:
        """The ``routine_wakes`` row of a token's agent as a dict, or None."""
        row = self.sql.one(ROUTINE_WAKE_GET, {"token": token_id, "name": name})
        return None if row is None else {k: row[k] for k in row.keys()}

    def routine_wakes_of(self, token_id: int) -> list[dict[str, Any]]:
        """The ``routine_wakes`` rows of a token's agents as dicts, by name."""
        return [
            {k: r[k] for k in r.keys()} for r in self.sql.all(ROUTINE_WAKES_OF_TOKEN, {"token": token_id})
        ]

    def routine_wakes_live(self) -> list[dict[str, Any]]:
        """Every routine wake whose token is a live cloud agent's, with the token's ``device``."""
        return [{k: r[k] for k in r.keys()} for r in self.sql.all(ROUTINE_WAKES_LIVE)]

    def routine_wake_set(
        self, token_id: int, name: str, person_id: int | None, routine_id: str, secret: str
    ) -> bool:
        """Save the routine wake of the agent ``name`` on ``person_id``'s own live cloud token: a new save
        clears a broken wake and its last result. False (nothing written) when the token is not theirs, not
        live or not a cloud agent's."""
        with self.sql.tx():
            if not self._routine_wake_token_of(token_id, person_id):
                return False
            self.sql.run(
                ROUTINE_WAKE_UPSERT,
                {
                    "token": token_id,
                    "name": name,
                    "routine": routine_id,
                    "secret": secret,
                    "now": self.clock.now(),
                },
            )
        return True

    def _routine_wake_token_of(self, token_id: int, person_id: int | None) -> bool:
        if person_id is None:
            return self.sql.one(ROUTINE_WAKE_TOKEN_OF_OWNER, {"token": token_id}) is not None
        return self.sql.one(ROUTINE_WAKE_TOKEN_OF, {"token": token_id, "person": person_id}) is not None

    def routine_wake_remove(self, token_id: int, name: str, person_id: int | None) -> bool:
        """Remove the routine wake of the agent ``name`` of ``person_id``'s own live cloud token. False when
        the token isn't theirs."""
        with self.sql.tx():
            if not self._routine_wake_token_of(token_id, person_id):
                return False
            self.sql.run(ROUTINE_WAKE_DELETE_AGENT, {"token": token_id, "name": name})
        return True

    def routine_wake_tried(
        self,
        token_id: int,
        name: str,
        routine_id: str,
        secret: str,
        *,
        result: str,
        broken: str | None,
        fired: bool,
        message_id: int,
    ) -> None:
        """Record a try of the agent's wake that was ``routine_id`` and ``secret`` when it was sent: a wake
        saved again or removed meanwhile is left as it is now."""
        with self.sql.tx():
            self.sql.run(
                ROUTINE_WAKE_TRIED,
                {
                    "token": token_id,
                    "name": name,
                    "routine": routine_id,
                    "secret": secret,
                    "now": self.clock.now(),
                    "result": result,
                    "broken": broken,
                    "fired": 1 if fired else 0,
                    "message": message_id,
                },
            )

    # ------------------------------------------- MCP sessions a restart reopens (#823, §49.2)
    # Only the sha256 of a session's ID is kept: the ID is the client's handle, and nothing it opens.
    def mcp_session_opened(
        self, token_id: int, sid_hash: str, name: str, version: str, protocol: str, keep: int, idle_s: float
    ) -> None:
        """Record which client opened one of ``token_id``'s MCP sessions. A new one first removes the rows
        older than ``idle_s`` and the token's oldest past ``keep``, so a client that opens a session at every
        start can't grow the table without end. A token revoked since its request was let in (a revoke, a
        person's removal, while the library answered the initialize) writes nothing: the check is in the same
        transaction as the insert, so a revoked token keeps no row (#903, F11)."""
        now = self.clock.now()
        with self.sql.tx():
            if self.sql.one(AGENT_TOKEN_LIVE, {"id": token_id}) is None:
                return
            self.sql.run(MCP_SESSIONS_DELETE_IDLE, {"before": now - idle_s})
            self.sql.run(MCP_SESSIONS_DELETE_OLDEST, {"token": token_id, "skip": max(keep - 1, 0)})
            self.sql.run(
                MCP_SESSION_PUT,
                {
                    "token": token_id,
                    "sid_hash": sid_hash,
                    "name": name,
                    "version": version,
                    "protocol": protocol,
                    "now": now,
                },
            )

    def mcp_session(self, token_id: int, sid_hash: str, idle_s: float) -> McpSessionRow | None:
        """The client that opened this token's session whose ID has this sha256, or None. One opened (or
        opened again) more than ``idle_s`` ago is past its time whether or not a sweep ran: it is deleted,
        and None."""
        key = {"token": token_id, "sid_hash": sid_hash}
        with self.sql.tx():
            self.sql.run(MCP_SESSION_DELETE_STALE, {**key, "before": self.clock.now() - idle_s})
            r = self.sql.one(MCP_SESSION, key)
        return McpSessionRow.from_row(r) if r is not None else None

    def mcp_session_reopened(self, token_id: int, sid_hash: str, protocol: str) -> bool:
        """The broker opened this session again after a restart, with the protocol the MCP library
        answered: its month starts again from now, so a session in use through several restarts is not
        swept while its client still holds the ID. False when the record is gone (the client deleted the
        session, or its token was revoked, while it was being opened), or when the token isn't live (checked
        in the same transaction, should a row ever outlive its token): it must not be opened then."""
        with self.sql.tx():
            return (
                self.sql.run(
                    MCP_SESSION_REOPENED,
                    {"now": self.clock.now(), "protocol": protocol, "token": token_id, "sid_hash": sid_hash},
                )
                == 1
            )

    def mcp_session_forget(self, token_id: int, sid_hash: str) -> None:
        """The client ended this session (an MCP DELETE): it is never opened again."""
        with self.sql.tx():
            self.sql.run(MCP_SESSION_FORGET, {"token": token_id, "sid_hash": sid_hash})

    # ------------------------------------------- listener keys (#488, §49.11)
    # Only the sha256 of a key is kept: the key itself is made on the agent's machine and never sent.
    def listener_key_claim(
        self, token_id: int, key_hash: str, keep: int, idle_s: float, harness: str = "claude"
    ) -> bool:
        """Record that ``token_id`` (a signed-in connection) claims the key whose sha256 this is. True when
        it is this token's now: new, or claimed by it before (its use is noted). False when another token
        holds that hash, which is never taken over. A new one first removes the keys idle for ``idle_s``
        and the token's oldest past ``keep``, so a connection that makes a key each time can't grow the
        table without end. The key that a session in a room now used last is neither removed nor counted in
        ``keep``, so there is at most one more for each such session."""
        now = self.clock.now()
        with self.sql.tx():
            held = self.sql.one(LISTENER_KEY_HOLDER, {"key_hash": key_hash})
            if held is not None:
                if held["token_id"] != token_id:
                    return False
                self.sql.run(LISTENER_KEY_RECLAIM, {"now": now, "harness": harness, "key_hash": key_hash})
                return True
            self.sql.run(LISTENER_KEYS_DELETE_IDLE, {"before": now - idle_s})
            self.sql.run(LISTENER_KEYS_DELETE_OLDEST, {"token": token_id, "skip": max(keep - 1, 0)})
            self.sql.run(
                LISTENER_KEY_INSERT, {"token": token_id, "key_hash": key_hash, "now": now, "harness": harness}
            )
        return True

    def listener_key(self, key_hash: str) -> tuple[ListenerKeyRow, AgentTokenRow] | None:
        """The key whose sha256 this is and the token that claimed it, revoked or not (the caller says
        which: a revoked sign-in is told so)."""
        r = self.sql.one(LISTENER_KEY, {"key_hash": key_hash})
        if r is None:
            return None
        t = self.sql.one(AGENT_TOKEN_BY_ID, {"id": r["token_id"]})
        return (ListenerKeyRow.from_row(r), AgentTokenRow.from_row(t)) if t is not None else None

    def listener_key_used(self, key_id: int) -> None:
        with self.sql.tx():
            self.sql.run(LISTENER_KEY_USED, {"now": self.clock.now(), "id": key_id})

    def listener_key_bind(self, key_id: int, session_id: str) -> str | None:
        """Pin a key to ``session_id`` if it has no session yet; the session it is for now. Used by the
        key's own first request, before any signed-in hook has named a session (§49.11)."""
        with self.sql.tx():
            self.sql.run(LISTENER_KEY_BIND, {"session": session_id, "id": key_id})
            r = self.sql.one(LISTENER_KEY_SESSION, {"id": key_id})
        return r["session_id"] if r is not None else None

    def listener_key_name_session(self, token_id: int, key_hash: str, session_id: str) -> bool:
        """A signed-in hook of ``token_id``'s connection, which carries this key's hash, named
        ``session_id``: the key is for that session now (a ``/clear`` or a resume moves it). True when
        that changed anything."""
        with self.sql.tx():
            return (
                self.sql.run(
                    LISTENER_KEY_NAME_SESSION,
                    {"session": session_id, "now": self.clock.now(), "token": token_id, "key_hash": key_hash},
                )
                == 1
            )

    def listener_key_name_codex_session(self, token_id: int, key_hash: str, session_id: str) -> None:
        """Pin a locally made key to its first authenticated Codex thread. A second thread of the
        connection, or a claimed Claude key that already has a session, cannot move it (§49.11)."""
        with self.sql.tx():
            self.sql.run(
                LISTENER_KEY_NAME_CODEX_SESSION,
                {"session": session_id, "now": self.clock.now(), "token": token_id, "key_hash": key_hash},
            )

    # ------------------------------------------------- OAuth clients (#386, §49.9)
    def oauth_client_add(
        self, client_id: str, client_name: str, redirect_uris: list[str], keep: int, max_age_s: float
    ) -> OAuthClientRow:
        """Record a client that registered. In the same transaction, clients older than ``max_age_s``
        go (a sign-in starts within minutes of registering), and so do the oldest past ``keep`` rows,
        so anyone who can reach the server can't grow the table without end."""
        now = self.clock.now()
        with self.sql.tx():
            self.sql.run(OAUTH_CLIENTS_DELETE_OLD, {"before": now - max_age_s})
            self.sql.run(OAUTH_CLIENTS_DELETE_OLDEST, {"skip": max(keep - 1, 0)})
            self.sql.run(
                OAUTH_CLIENT_INSERT,
                {
                    "client_id": client_id,
                    "client_name": client_name,
                    "redirect_uris": json.dumps(redirect_uris),
                    "now": now,
                },
            )
            r = self.sql.all(OAUTH_CLIENT, {"client_id": client_id})[0]
        return OAuthClientRow.from_row(r)

    def oauth_client(self, client_id: str) -> OAuthClientRow | None:
        r = self.sql.one(OAUTH_CLIENT, {"client_id": client_id})
        return OAuthClientRow.from_row(r) if r else None

    def oauth_client_count(self) -> int:
        return int(self.sql.all(OAUTH_CLIENTS_COUNT)[0][0])

    # ------------------------------------------- agent avatars (#498, DESIGN.md §29.11)
    @staticmethod
    def _icon_row(r: Any) -> AgentIcon:
        return AgentIcon(
            harness=r["harness"],
            scheme=r["scheme"],
            mime=r["mime"],
            width=r["width"],
            height=r["height"],
            size=r["size"],
            sha256=r["sha256"],
            updated_at=r["updated_at"],
        )

    def agent_icon_set(
        self, harness: str, scheme: str, mime: str, data: bytes, width: int, height: int, sha256: str
    ) -> AgentIcon:
        """Store the avatar an admin uploaded for ``harness`` in ``scheme``, replacing the one there. The
        caller (``broker.agent_icons.check``) has read the bytes; what is checked here is only that no
        argument could be a row the schema refuses, so a bug elsewhere is a ValueError, not a stored
        SVG. The old row goes in the same transaction, so a refused write keeps the old icon."""
        if (
            harness not in ICON_SLOTS
            or scheme not in ICON_SCHEMES
            or mime not in ICON_TYPES
            or not 0 < len(data) <= ICON_MAX_BYTES
            or not (0 < width <= ICON_MAX_SIDE and 0 < height <= ICON_MAX_SIDE)
            or len(sha256) != 64
        ):
            raise ValueError("not an avatar the broker stores")
        now = self.clock.now()
        with self.sql.tx():
            self.sql.run(
                AGENT_ICON_SET,
                {
                    "harness": harness,
                    "scheme": scheme,
                    "mime": mime,
                    "data": data,
                    "width": width,
                    "height": height,
                    "sha256": sha256,
                    "now": now,
                },
            )
        return AgentIcon(harness, scheme, mime, width, height, len(data), sha256, now)

    def agent_icon(self, harness: str, scheme: str) -> tuple[AgentIcon, bytes] | None:
        """One avatar and its bytes, or None when the admin has not set it."""
        r = self.sql.one(AGENT_ICON, {"harness": harness, "scheme": scheme})
        return (self._icon_row(r), bytes(r["data"])) if r else None

    def agent_icons(self) -> list[AgentIcon]:
        """Every avatar that is set, without its bytes, harness by harness and light before dark."""
        rows = self.sql.all(AGENT_ICONS)
        order = {(h, s): i for i, (h, s) in enumerate((h, s) for h in ICON_SLOTS for s in ICON_SCHEMES)}
        return sorted((self._icon_row(r) for r in rows), key=lambda i: order[(i.harness, i.scheme)])

    def agent_icon_reset(self, harness: str) -> int:
        """Remove ``harness``'s avatars, light and dark: the built-in one comes back. How many went."""
        if harness not in ICON_SLOTS:
            raise ValueError("not a harness or a platform with an icon")
        with self.sql.tx():
            return self.sql.run(AGENT_ICON_RESET, {"harness": harness})

    # ------------------------------------------- an agent's own picture (#1281, DESIGN.md §29.12)
    def agent_picture_set(
        self, picture: str, scheme: str, mime: str, data: bytes, width: int, height: int, sha256: str
    ) -> AgentIcon:
        """Store one scheme of the picture ``picture``, replacing the one there. As ``agent_icon_set``, what
        is checked here is only that no argument could be a row the schema refuses."""
        if (
            parse_picture(picture) is None
            or scheme not in ICON_SCHEMES
            or mime not in ICON_TYPES
            or not 0 < len(data) <= ICON_MAX_BYTES
            or not (0 < width <= ICON_MAX_SIDE and 0 < height <= ICON_MAX_SIDE)
            or len(sha256) != 64
        ):
            raise ValueError("not a picture the broker stores")
        now = self.clock.now()
        with self.sql.tx():
            self.sql.run(
                AGENT_PICTURE_SET,
                {
                    "picture": picture,
                    "scheme": scheme,
                    "mime": mime,
                    "data": data,
                    "width": width,
                    "height": height,
                    "sha256": sha256,
                    "now": now,
                },
            )
        return AgentIcon(picture, scheme, mime, width, height, len(data), sha256, now)

    def agent_picture_copy(self, picture: str, new: str, but: str) -> None:
        """Copy the files of ``picture`` to the id ``new``, all but the scheme ``but``."""
        with self.sql.tx():
            self.sql.run(AGENT_PICTURE_COPY, {"picture": picture, "new": new, "scheme": but})

    def agent_picture(self, picture: str, scheme: str) -> tuple[AgentIcon, bytes] | None:
        """One file of a picture and its bytes, or None."""
        r = self.sql.one(AGENT_PICTURE, {"picture": picture, "scheme": scheme})
        return (self._icon_row(r), bytes(r["data"])) if r else None

    def agent_pictures(self, picture: str | None = None) -> list[AgentIcon]:
        """Every stored picture's files, or those of one, without their bytes, light before dark."""
        if picture is None:
            rows = self.sql.all(AGENT_PICTURES)
        else:
            rows = self.sql.all(AGENT_PICTURES_OF, {"picture": picture})
        return [self._icon_row(r) for r in rows]

    def agent_picture_count(self) -> int:
        """How many pictures (ids) agents have; a connection's agents may share one."""
        return int(self.sql.all(AGENT_PICTURE_COUNT)[0][0])

    def agent_picture_drop(self, picture: str) -> int:
        """Delete the picture's files, if no membership refers to it. How many went."""
        with self.sql.tx():
            return self.sql.run(AGENT_PICTURE_DROP, {"picture": picture})

    def picture_rooms(self, picture: str) -> list[int]:
        """The ids of every room an agent with that picture is or was in."""
        return [int(r[0]) for r in self.sql.all(PICTURE_ROOMS, {"picture": picture})]

    # ------------------------------------------------------------ preferences
    # 0 is the owner (desktop or hosted); positive ids belong to the people table.
    # Only the web route chooses the id, from its authenticated session.
    def preferences(self, person_id: int | None) -> dict[str, Any]:
        key = person_id if person_id is not None else 0
        row = self.sql.one(PREFERENCES, {"person": key})
        return {
            "theme": row["theme"] if row else "system",
            "text_size": row["text_size"] if row else "default",
            "room_rules": row["room_rules"] if row else "",
            # NULL (never set, or explicitly cleared): a new room falls back to config.toml,
            # then the built-in default (#131); unlike the fields above, there is no in-between
            # default to fall back to here, since 0 is itself a meaningful budget/hop value.
            "budget_per_hour": row["budget_per_hour"] if row else None,
            "hop_limit": row["hop_limit"] if row else None,
            "read_aloud": bool(row["read_aloud"]) if row else True,  # the reply to a spoken message (§65)
        }

    def set_preferences(self, person_id: int | None, changes: dict[str, Any]) -> dict[str, Any]:
        fields = {"theme", "text_size", "room_rules", "budget_per_hour", "hop_limit", "read_aloud"}
        if not changes or set(changes) - fields:
            raise ValueError("invalid preferences")
        if "theme" in changes and changes["theme"] not in ("system", "light", "dark"):
            raise ValueError("invalid theme")
        if "text_size" in changes and changes["text_size"] not in ("small", "default", "large", "larger"):
            raise ValueError("invalid text size")
        if "room_rules" in changes and (
            not isinstance(changes["room_rules"], str) or len(changes["room_rules"]) > 2000
        ):
            raise ValueError("room rules must be at most 2000 characters")
        if (
            "budget_per_hour" in changes
            and changes["budget_per_hour"] is not None
            and (
                isinstance(changes["budget_per_hour"], bool)
                or not isinstance(changes["budget_per_hour"], int)
                or not 0 <= changes["budget_per_hour"] <= MAX_BUDGET
            )
        ):
            raise ValueError(f"budget per hour must be an integer from 0 to {MAX_BUDGET}, or null")
        if (
            "hop_limit" in changes
            and changes["hop_limit"] is not None
            and (
                isinstance(changes["hop_limit"], bool)
                or not isinstance(changes["hop_limit"], int)
                or not 0 <= changes["hop_limit"] <= MAX_HOPS
            )
        ):
            raise ValueError(f"hop limit must be an integer from 0 to {MAX_HOPS}, or null")
        if "read_aloud" in changes and not isinstance(changes["read_aloud"], bool):
            raise ValueError("read_aloud must be true or false")
        key = person_id if person_id is not None else 0
        with self.sql.tx():
            saved = self.preferences(person_id) | changes
            self.sql.run(
                PREFERENCES_SET,
                {
                    "person": key,
                    "theme": saved["theme"],
                    "text_size": saved["text_size"],
                    "room_rules": saved["room_rules"],
                    "budget_per_hour": saved["budget_per_hour"],
                    "hop_limit": saved["hop_limit"],
                    "read_aloud": int(saved["read_aloud"]),
                },
            )
        return self.preferences(person_id)

    # ------------------------------------------------------- the owner's password
    def owner_password_hash(self) -> str | None:
        return self.meta_get("owner_password")

    def set_owner_password(self, password_hash: str | None) -> None:
        with self.sql.tx():
            if password_hash is None:
                self.meta_delete("owner_password")
            else:
                self.meta_set("owner_password", password_hash)

    # --------------------------------------------------------------- recovery
    def recover_on_start(self) -> dict[str, int]:
        """Restart semantics (§4): expire open offers and mark everyone offline. A session over HTTPS
        is not tied to a process the broker could probe (§49.3), so none ends here: each comes back
        with its next hook or call, and one that never does is ended by its device (the token's
        revocation, a removal, a closed room). Remember the last idle state so a returning listener can
        repark without overriding a busy or approval-blocked session."""
        now = self.clock.now()
        with self.sql.tx():
            reverted = self.sql.run(RECOVER_DELIVERIES)
            expired = self.sql.run(RECOVER_BATCHES, {"now": now})
            offline = self.sql.run(RECOVER_PARTICIPANTS, {"now": now})
        return {
            "batches_expired": expired,
            "deliveries_reverted": reverted,
            "participants_offline": offline,
        }

    # ============================================================ M2: agents
    # ----------------------------------------------------------- participants
    _PARTICIPANT_COLS = frozenset(
        {
            "session_id",
            "status",
            "status_at",
            "status_src",
            "tier",
            "tier_note",
            "approval_mode",
            "away",
            "status_line",
            "status_line_at",
            "boundary_seq",
            "gen",
            "gen_tainted",
            "rearms_in_gen",
            "hooks_seen_at",
            "last_say_at",
            "last_seen",
            "ended_at",
            "session_key",
            "host",
        }
    )

    def get_participant(self, participant_id: int) -> Participant | None:
        return cast(
            "Participant | None",
            self._cached("participants", participant_id, lambda: self._get_participant(participant_id)),
        )

    def _get_participant(self, participant_id: int) -> Participant | None:
        r = self.sql.one(PARTICIPANT_BY_ID, {"id": participant_id})
        return Participant.from_row(r) if r else None

    def find_participant(self, harness: str, session_key: str) -> Participant | None:
        r = self.sql.one(PARTICIPANT_BY_KEY, {"harness": harness, "session_key": session_key})
        return Participant.from_row(r) if r else None

    def cloud_agents_of(self, prefix: str) -> list[dict[str, Any]]:
        """A cloud token's agents (#1064): its cloud sessions whose key starts with ``prefix``
        (``adapters.cloud.token_prefix``) and that are in a room now, each ``{name, participant_id, rooms}``,
        by name."""
        out: dict[int, dict[str, Any]] = {}
        for r in self.sql.all(CLOUD_AGENTS_OF, {"n": len(prefix), "prefix": prefix}):
            key = str(r["session_key"])
            agent = out.setdefault(
                int(r["participant_id"]),
                {"name": key[len(prefix) :], "participant_id": int(r["participant_id"]), "rooms": []},
            )
            agent["rooms"].append(str(r["room"]))
        return sorted(out.values(), key=lambda a: a["name"])

    def cloud_signed_in_from(self, membership_ids: Sequence[int]) -> dict[int, str]:
        """Where the connector sign-in answered, for the cloud agents among these memberships (#1072): the
        ``signed_in_from`` of the token each one's session key names. A membership with none (a token made in
        Settings, a token gone) is left out."""
        ids = sorted(set(membership_ids))
        keys: dict[int, int] = {}
        for at in range(0, len(ids), FILES_BY_MESSAGE_CHUNK):
            part = ids[at : at + FILES_BY_MESSAGE_CHUNK]
            sql = text(MEMBERSHIP_CLOUD_KEYS.format(ids=", ".join(f":m{i}" for i in range(len(part)))))
            for r in self.sql.all(sql, {f"m{i}": m for i, m in enumerate(part)}):
                got = _CLOUD_KEY_TOKEN.search(str(r["session_key"]))
                if got:
                    keys[int(r["membership_id"])] = int(got.group(1))
        hosts = self._tokens_signed_in_from(set(keys.values()))
        return {m: hosts[t] for m, t in keys.items() if t in hosts}

    def cloud_signed_in_from_by_name(self, room_ids: Sequence[int]) -> dict[tuple[int, str], str]:
        """``cloud_signed_in_from`` for what carries a room and a name, not a membership id (a search hit, a
        usage row), keyed ``(room id, lower-cased name)``; the newest membership of a name wins (#1072)."""
        ids = sorted(set(_room_ids(room_ids)))
        keys: dict[tuple[int, str], int] = {}
        for at in range(0, len(ids), FILES_BY_MESSAGE_CHUNK):
            part = ids[at : at + FILES_BY_MESSAGE_CHUNK]
            sql = text(ROOM_CLOUD_KEYS.format(ids=", ".join(f":m{i}" for i in range(len(part)))))
            for r in self.sql.all(sql, {f"m{i}": m for i, m in enumerate(part)}):
                got = _CLOUD_KEY_TOKEN.search(str(r["session_key"]))
                key = (int(r["room_id"]), str(r["name"]).casefold())
                if got:
                    keys[key] = int(got.group(1))
                else:
                    keys.pop(key, None)
        hosts = self._tokens_signed_in_from(set(keys.values()))
        return {k: hosts[t] for k, t in keys.items() if t in hosts}

    def _tokens_signed_in_from(self, token_ids: set[int]) -> dict[int, str]:
        """The connector sign-in host of each cloud token among ``token_ids``, one chunk a query."""
        ids = sorted(token_ids)
        hosts: dict[int, str] = {}
        for at in range(0, len(ids), FILES_BY_MESSAGE_CHUNK):
            part = ids[at : at + FILES_BY_MESSAGE_CHUNK]
            sql = text(TOKENS_SIGNED_IN_FROM.format(ids=", ".join(f":t{i}" for i in range(len(part)))))
            for r in self.sql.all(sql, {f"t{i}": t for i, t in enumerate(part)}):
                hosts[int(r["id"])] = str(r["signed_in_from"])
        return hosts

    def upsert_participant(self, harness: str, session_key: str, **fields: Any) -> Participant:
        """Create the participant, or refresh an existing one (and re-activate it)."""
        bad = set(fields) - self._PARTICIPANT_COLS
        if bad:
            raise ValueError(f"unknown participant fields: {sorted(bad)}")
        host = fields.pop("host", LOCAL_HOST)
        if host != LOCAL_HOST and not valid_host(host):
            raise ValueError(f"not a host name: {host!r}")
        now = self.clock.now()
        with self.sql.tx():
            cur = self.find_participant(harness, session_key)
            if cur is None:
                # a session key names its host (§27.5.4): '<h>:...' here, '<h>@<host>:...' remote
                if not session_key.startswith(make_session_key(harness, host, "")):
                    raise ValueError(f"session key {session_key!r} is not a {harness} key of host {host!r}")
                values = {
                    "harness": harness,
                    "session_key": session_key,
                    "created_at": now,
                    "last_seen": now,
                    "host": host,
                    **_participant_values(fields),
                }
                row = self.sql.one(_participant_insert(tuple(values)), values)
                if row is None:
                    raise StoreError("participant insert returned no id")
                pid = int(row[0])
            else:
                if cur.host != host:
                    raise ValueError("a session never moves between hosts")
                pid = cur.id
                upd = {**fields, "ended_at": None, "last_seen": now}
                self._update_participant(pid, upd)
        got = self.get_participant(pid)
        assert got is not None
        return got

    def _update_participant(self, participant_id: int, fields: dict[str, Any]) -> None:
        if not fields:
            return
        bad = set(fields) - self._PARTICIPANT_COLS
        if bad:
            raise ValueError(f"unknown participant fields: {sorted(bad)}")
        if "host" in fields:
            raise ValueError("a participant's host is set when it is created and never changes")
        values = _participant_values(fields)
        self.sql.run(_participant_update(tuple(values)), {**values, "id": participant_id})

    def update_participant(self, participant_id: int, **fields: Any) -> Participant:
        with self.sql.tx():
            self._update_participant(participant_id, fields)
        got = self.get_participant(participant_id)
        assert got is not None
        return got

    def set_status(
        self, participant_id: int, status: str, src: str, *, bump_boundary: bool = False
    ) -> tuple[Participant, Participant]:
        """Set the observed status; ``bump_boundary`` increments boundary_seq (busy->idle)."""
        now = self.clock.now()
        with self.sql.tx():
            before = self.get_participant(participant_id)
            if before is None:
                raise NotFound(f"participant {participant_id} not found")
            self.sql.run(
                PARTICIPANT_SET_STATUS,
                {
                    "status": status,
                    "now": now,
                    "src": src,
                    "bump": 1 if bump_boundary else 0,
                    "id": participant_id,
                },
            )
        after = self.get_participant(participant_id)
        assert after is not None
        return before, after

    def bump_boundary(self, participant_id: int) -> None:
        """A turn boundary that isn't a status change (a new wait() call)."""
        with self.sql.tx():
            self.sql.run(PARTICIPANT_BUMP_BOUNDARY, {"id": participant_id})

    def active_participants(self) -> list[Participant]:
        return [Participant.from_row(r) for r in self.sql.all(PARTICIPANTS_ACTIVE)]

    def joined_participants(self) -> list[Participant]:
        """Active participants with at least one active membership."""
        return [Participant.from_row(r) for r in self.sql.all(PARTICIPANTS_JOINED)]

    def end_participant(self, participant_id: int, reason: str = "session_end") -> list[Membership]:
        """End a session: leave every room, revoke creds and deliveries. Returns the ended memberships."""
        now = self.clock.now()
        ended: list[Membership] = []
        with self.sql.tx():
            for m in self.participant_memberships(participant_id):
                self.end_membership(m.id, reason)
                ended.append(m)
            self.sql.run(PARTICIPANT_END, {"now": now, "reason": reason, "id": participant_id})
        return ended

    # ------------------------------------------------------------ memberships
    def create_membership(
        self,
        room_id: int,
        participant_id: int,
        screen_name: str,
        join_code_hash: str | None = None,
        quiet: bool = False,
        takes_role_of: int | None = None,
    ) -> Membership:
        """``quiet`` is a resumed join's old flag, carried over from the membership it replaces (#974, §50),
        or else the room's own setting (#975, §50.1), written in the same insert. ``takes_role_of`` is the
        resumed membership's id: the room's coordinator role moves to this one in the same transaction. The
        new row takes the agent's look and picture from its newest membership anywhere (#1281); a cloud
        agent with no membership yet takes its connection's picture (#1296)."""
        now = self.clock.now()
        with self.sql.tx():
            last = self.last_message_id(room_id)
            row = self.sql.one(
                MEMBERSHIP_INSERT,
                {
                    "room": room_id,
                    "participant": participant_id,
                    "name": screen_name,
                    "now": now,
                    "last": last,
                    "code": join_code_hash,
                    "quiet": int(quiet),
                },
            )
            if row is None:
                raise StoreError("membership insert returned no id")
            mid = int(row[0])
            if takes_role_of is not None:  # a resumed join keeps the coordinator role (#976)
                self.move_coordinator(takes_role_of, mid)
        got = self.get_membership(mid)
        assert got is not None
        return got

    def set_look(self, screen_name: str, harness: str, host: str, look: str | None) -> None:
        """Set or clear the look of every membership of ``screen_name`` (any case), for one harness on one
        device, in every room (#1281, §29.12). ``look`` is ``models.parse_look``'s answer."""
        with self.sql.tx():
            self.sql.run(
                MEMBERSHIP_SET_LOOK, {"look": look, "name": screen_name, "harness": harness, "host": host}
            )

    def set_picture(self, screen_name: str, harness: str, host: str, picture: str | None) -> None:
        """Set or clear the picture id of every membership of that agent, by ``set_look``'s rule (§29.12)."""
        with self.sql.tx():
            self.sql.run(
                MEMBERSHIP_SET_PICTURE,
                {"picture": picture, "name": screen_name, "harness": harness, "host": host},
            )

    def picture_shared(self, picture: str, screen_name: str, harness: str, host: str) -> bool:
        """Whether an agent other than that one has the picture id too."""
        args = {"picture": picture, "name": screen_name, "harness": harness, "host": host}
        return self.sql.one(PICTURE_SHARED, args) is not None

    def agent_rooms(self, screen_name: str, harness: str, host: str) -> list[tuple[str, bool]]:
        """Every room the agent of that name, harness and device is or was in, and whether it is there now."""
        rows = self.sql.all(AGENT_ROOMS, {"name": screen_name, "harness": harness, "host": host})
        return [(str(r["name"]), bool(r["here"])) for r in rows]

    def get_membership(self, membership_id: int) -> Membership | None:
        return cast(
            "Membership | None",
            self._cached("memberships", membership_id, lambda: self._get_membership(membership_id)),
        )

    def _get_membership(self, membership_id: int) -> Membership | None:
        r = self.sql.one(MEMBERSHIP_BY_ID, {"id": membership_id})
        return Membership.from_row(r) if r else None

    def mark_rules_seen(self, membership_id: int, version: int) -> None:
        """Record only the version actually included in a join or delivery frame."""
        with self.sql.tx():
            self.sql.run(MEMBERSHIP_RULES_SEEN, {"version": version, "id": membership_id})

    def active_membership(self, room_id: int, participant_id: int) -> Membership | None:
        r = self.sql.one(MEMBERSHIP_ACTIVE, {"room": room_id, "participant": participant_id})
        return Membership.from_row(r) if r else None

    def active_membership_by_name(self, room_id: int, name: str) -> Membership | None:
        r = self.sql.one(MEMBERSHIP_ACTIVE_BY_NAME, {"room": room_id, "name": name})
        return Membership.from_row(r) if r else None

    def participant_memberships(self, participant_id: int) -> list[Membership]:
        rows = self.sql.all(MEMBERSHIPS_OF_PARTICIPANT, {"participant": participant_id})
        return [Membership.from_row(r) for r in rows]

    def last_ended_membership(self, participant_id: int) -> Membership | None:
        """The participant's most recently ended membership, if any (§49.4)."""
        r = self.sql.one(MEMBERSHIP_LAST_ENDED, {"participant": participant_id})
        return Membership.from_row(r) if r else None

    def room_memberships(self, room_id: int) -> list[Membership]:
        return [Membership.from_row(r) for r in self.sql.all(MEMBERSHIPS_OF_ROOM, {"room": room_id})]

    def all_active_memberships(self) -> list[Membership]:
        return [Membership.from_row(r) for r in self.sql.all(MEMBERSHIPS_ACTIVE)]

    def set_join_code(self, membership_id: int, join_code_hash: str) -> None:
        """A new join code for a membership that's still in its room (a reminder after a
        compaction or /clear hands the session a fresh one, #304); the earlier code stops working."""
        with self.sql.tx():
            self.sql.run(MEMBERSHIP_SET_JOIN_CODE, {"code": join_code_hash, "id": membership_id})

    def last_holder_of(self, room_id: int, name: str, participant_id: int, since: float) -> Membership | None:
        """The latest membership of another participant that held ``name`` in this room at any
        time since ``since`` (the one a join code can reclaim the name from, #304)."""
        r = self.sql.one(
            NAME_LAST_HOLDER, {"room": room_id, "name": name, "participant": participant_id, "since": since}
        )
        return Membership.from_row(r) if r else None

    def name_used_by_other(self, room_id: int, name: str, participant_id: int, since: float) -> bool:
        """True if another participant held ``name`` in this room at any time since ``since``."""
        r = self.sql.one(
            NAME_USED_BY_OTHER, {"room": room_id, "name": name, "participant": participant_id, "since": since}
        )
        return r is not None

    # ------------------------------------------------------------- deliveries
    def pending_items(self, membership_id: int) -> list[Item]:
        return [Item.from_row(r) for r in self.sql.all(ITEMS_PENDING, {"membership": membership_id})]

    def visible_items_since(self, membership_id: int, since: int, limit: int = 51) -> list[Item]:
        """Chat delivered to this member after an id, including messages already read.

        Delivery rows exclude its own posts, notices, messages before it joined and any chat
        explicitly withheld from it (such as a /catchup request about it).
        """
        rows = self.sql.all(ITEMS_VISIBLE_SINCE, {"membership": membership_id, "since": since, "n": limit})
        return [Item.from_row(r) for r in rows]

    def answers_to(
        self, room_id: int, question_id: int, not_membership_id: int, limit: int = 50
    ) -> list[Answer]:
        """The agent chat posts after a person's message, other than one member's own, whose author was
        sent that message (§8.8), oldest first, with when the author had it in context. An author that
        never was sent it (it joined later, or a /catchup request withheld it) isn't answering it."""
        rows = self.sql.all(
            ANSWERS_TO,
            {"question": question_id, "room": room_id, "not_membership": not_membership_id, "n": limit},
        )
        out = []
        for r in rows:
            try:
                mentions = tuple(str(x) for x in json.loads(r["mentions"] or "[]"))
            except (ValueError, TypeError):
                mentions = ()
            out.append(
                Answer(r["id"], r["sender_name"], r["ts"], r["reply_to"], mentions, r["in_context_at"])
            )
        return out

    def batch_items(self, batch_id: int) -> list[Item]:
        return [Item.from_row(r) for r in self.sql.all(ITEMS_OF_BATCH, {"batch": batch_id})]

    def delivery_state(self, membership_id: int, message_id: int) -> str | None:
        r = self.sql.one(DELIVERY_STATE, {"membership": membership_id, "message": message_id})
        return r[0] if r else None

    def deliveries(self, membership_id: int) -> list[dict[str, Any]]:
        rows = self.sql.all(DELIVERIES_OF, {"membership": membership_id})
        return [{k: r[k] for k in r.keys()} for r in rows]

    def unhandled_priority(self, membership_id: int) -> int:
        return int(self.sql.all(UNHANDLED_PRIORITY, {"membership": membership_id})[0][0])

    def question_batch(self, membership_id: int) -> int | None:
        """The id of this member's last batch when it holds a message that @mentions the member or replies
        to its own message, else None: a line it says now answers a question put to it (§52.2). Decided
        from rows, never from a line's text. Chatter that replies to the member arrives already handled
        (§8.2), so any delivery state counts."""
        r = self.sql.one(QUESTION_BATCH, {"membership": membership_id})
        return int(r[0]) if r else None

    def batch_has_message(self, batch_id: int, message_id: int) -> bool:
        """Whether this batch delivered that message (a reply to one of its lines, §52.2)."""
        return self.sql.one(BATCH_HAS_MESSAGE, {"batch": batch_id, "message": message_id}) is not None

    def listened_call_lines(self, membership_id: int) -> tuple[int, list[str]] | None:
        """The last batch's id and the texts of its lines from the call this member is listening to
        (§52.1), or None when it isn't listening or the batch holds none. The caller decides which of
        them ask (``rules.asks``): this stays SQL."""
        r = self.sql.one(LAST_BATCH, {"membership": membership_id})
        if r is None:
            return None
        rows = self.sql.all(LISTENED_CALL_LINES, {"batch": int(r[0])})
        return (int(r[0]), [x[0] for x in rows]) if rows else None

    def handle_expired_reply(self, membership_id: int, message_id: int) -> None:
        """A posted reply is evidence for its own expired, full human message only (#1187).

        A failed offer leaves its inline flag and increments attempts. Never consume a stub, cut
        text, a fresh unread message or a batch still awaiting confirmation.
        """
        with self.sql.tx():
            if self.sql.run(
                EXPIRED_REPLY_HANDLED,
                {"membership": membership_id, "message": message_id, "now": self.clock.now()},
            ):
                self._advance_cursor(membership_id)

    def mark_handled(self, membership_id: int) -> int:
        """say/pass: every in_context delivery of this member becomes handled.

        @mentions the member was only notified of (a "call read()" stub) stay
        pending for read(), but count as answered for the watchdog (§8.5):
        ``reminders = WATCHDOG_DONE``, also for one already escalated (so it no
        longer shows ``reminder=yes``)."""
        now = self.clock.now()
        with self.sql.tx():
            n = self.sql.run(DELIVERIES_HANDLED, {"now": now, "membership": membership_id})
            self.sql.run(DELIVERIES_STUBS_ANSWERED, {"done": WATCHDOG_DONE, "membership": membership_id})
            self._advance_cursor(membership_id)
        return n

    def handle_items(self, membership_id: int, message_ids: Iterable[int]) -> int:
        """Those of this member's in-context deliveries become handled, as ``mark_handled`` makes all of
        them (a reply held because another agent had already answered, §8.8). Returns how many."""
        now = self.clock.now()
        n = 0
        with self.sql.tx():
            for message_id in sorted(set(message_ids)):  # a question or two: one statement each
                n += self.sql.run(
                    DELIVERY_HANDLED, {"now": now, "membership": membership_id, "message": message_id}
                )
            self._advance_cursor(membership_id)
        return n

    def in_context_items(self, membership_id: int) -> list[Item]:
        """Deliveries that reached this member's context and aren't handled yet."""
        return [Item.from_row(r) for r in self.sql.all(ITEMS_IN_CONTEXT, {"membership": membership_id})]

    def reached_items(self, membership_id: int) -> list[Item]:
        """Deliveries that reached this member and aren't handled yet (#542): in context, or a
        notified stub. Oldest first. Pending items not yet notified are new, so ``read()``
        returns them instead of listing them here."""
        return [Item.from_row(r) for r in self.sql.all(ITEMS_REACHED, {"membership": membership_id})]

    def reached_by_others(self, room_id: int, membership_id: int) -> list[tuple[Item, str]]:
        """Deliveries of this member's own chat that reached another current member and
        aren't handled yet (#542). One row per addressee, oldest message first, with
        that addressee's screen name. ``mentioned`` and ``reply_to_me`` are theirs.
        Whether the message is addressed to them is ``rules.waiting_on``, not this query.
        No new index: ``room_id`` keeps the scan to this room's messages (messages_room_id)."""
        rows = self.sql.all(ITEMS_REACHED_BY_OTHERS, {"room": room_id, "membership": membership_id})
        return [(Item.from_row(r), str(r["addressee_name"])) for r in rows]

    def requeue(self, membership_id: int, message_ids: Iterable[int], *, redeliver: bool = False) -> int:
        """Put in-context deliveries back to pending for another wake (DESIGN.md §8.5).

        ``redeliver`` marks them re-delivered (the once-only re-delivery after a
        turn ended without say()/pass()); it is independent of ``attempts``.
        """
        ids = list(message_ids)
        if not ids:
            return 0
        with self.sql.tx():
            n = 0
            for mid in ids:
                n += self.sql.run(
                    DELIVERY_REQUEUE,
                    {"redeliver": int(redeliver), "membership": membership_id, "message": mid},
                )
        return n

    def memberships_with_pending(self) -> list[int]:
        return [r[0] for r in self.sql.all(MEMBERSHIPS_WITH_PENDING)]

    # ---------------------------------------------------------------- watchdog
    def watch_items(self, before: float) -> list[Item]:
        """@mentions of active members that reached the model (in context) or
        were notified as a stub at or before ``before``, and that the watchdog
        isn't done with yet (DESIGN.md §8.5)."""
        rows = self.sql.all(WATCH_ITEMS, {"done": WATCHDOG_DONE, "before": before})
        return [Item.from_row(r) for r in rows]

    def last_answer_at(self, membership_id: int) -> float | None:
        """When this member last said something in its room, or passed (say/pass)."""
        r = self.sql.one(LAST_ANSWER_AT, {"membership": membership_id})
        return r[0] if r and r[0] is not None else None

    def watchdog_requeue(self, membership_id: int, message_ids: Iterable[int]) -> int:
        """Bring unanswered @mentions back for another wake (a watchdog reminder):
        in-context or notified-stub deliveries go back to pending, wake-eligible
        again (notified_at cleared), with ``reminders + 1``."""
        ids = list(message_ids)
        n = 0
        with self.sql.tx():
            for mid in ids:
                n += self.sql.run(
                    WATCHDOG_REQUEUE,
                    {"membership": membership_id, "message": mid, "below": WATCHDOG_DONE - 1},
                )
        return n

    def watchdog_done(self, membership_id: int, message_ids: Iterable[int], *, keep_count: bool) -> int:
        """The watchdog is done with these @mentions: ``reminders += WATCHDOG_DONE``
        (escalated: ``keep_count``, the reminders sent still show) or
        ``= WATCHDOG_DONE`` (answered). An in-context item goes back to pending as
        a notified stub: read() still shows it, but it never wakes again. An
        escalated one is also marked ``redelivered``, so a later read() and an
        unanswered turn don't bring it back through the re-deliver-once rule."""
        ids = list(message_ids)
        now = self.clock.now()
        n = 0
        with self.sql.tx():
            for mid in ids:
                n += self.sql.run(
                    WATCHDOG_DONE_SET,
                    {
                        "keep": int(keep_count),
                        "done": WATCHDOG_DONE,
                        "now": now,
                        "membership": membership_id,
                        "message": mid,
                    },
                )
        return n

    # ---------------------------------------------------------------- batches
    def create_batch(
        self,
        membership_id: int,
        *,
        path: str,
        kind: str,
        items: Sequence[tuple[int, int]],
        wake_kind: str | None = None,
        wake_reason: str | None = None,
        counted: bool = False,
        peer_boundary: int | None = None,
    ) -> Batch:
        """One transaction: batch row, deliveries offered, budget decrement,
        peer_batch_boundary when chatter is included (DESIGN.md §8.2)."""
        now = self.clock.now()
        with self.sql.tx():
            m = self.sql.one(BATCH_MEMBERSHIP, {"id": membership_id})
            if m is None or m["left_at"] is not None:
                raise NotFound(f"membership {membership_id} is not active")
            bid = int(
                self.sql.all(
                    BATCH_INSERT,
                    {
                        "membership": membership_id,
                        "path": path,
                        "kind": kind,
                        "wake_kind": wake_kind,
                        "wake_reason": wake_reason,
                        "counted": int(counted),
                        "now": now,
                    },
                )[0][0]
            )
            for message_id, inline in items:
                n = self.sql.run(
                    DELIVERY_OFFER,
                    {"batch": bid, "inline": int(inline), "membership": membership_id, "message": message_id},
                )
                if n != 1:
                    raise StoreError(f"delivery {membership_id}/{message_id} is not pending")
            if counted:
                self.sql.run(ROOM_SPEND_BUDGET, {"id": m["room_id"]})
            if peer_boundary is not None:
                self.sql.run(MEMBERSHIP_PEER_BOUNDARY, {"boundary": peer_boundary, "id": membership_id})
        got = self.get_batch(bid)
        assert got is not None
        return got

    def mark_peer_batch(self, membership_id: int, boundary: int) -> None:
        """A peer (chatter) batch made at turn boundary ``boundary`` was confirmed:
        the next one waits for a later boundary (DESIGN.md §8.2)."""
        with self.sql.tx():
            self.sql.run(MEMBERSHIP_PEER_BOUNDARY_RAISE, {"boundary": int(boundary), "id": membership_id})

    def get_batch(self, batch_id: int) -> Batch | None:
        r = self.sql.one(BATCH_BY_ID, {"id": batch_id})
        return Batch.from_row(r) if r else None

    def offered_batches(
        self, membership_id: int | None = None, paths: Iterable[str] | None = None
    ) -> list[Batch]:
        args: dict[str, Any] = {}
        if membership_id is not None:
            args["membership"] = membership_id
        ps = None if paths is None else list(paths)
        if ps is not None:
            if not ps:  # no path is offered on none (SQLite's IN (), which Postgres can't parse)
                return []
            args.update({f"p{i}": p for i, p in enumerate(ps)})
        stmt = _offered_batches(membership_id is not None, None if ps is None else len(ps))
        return [Batch.from_row(r) for r in self.sql.all(stmt, args)]

    def inflight_offer(self, membership_id: int) -> bool:
        return self.sql.one(INFLIGHT_OFFER, {"membership": membership_id}) is not None

    def mark_posted(self, batch_id: int, t: float | None = None) -> None:
        with self.sql.tx():
            self.sql.run(BATCH_POSTED, {"t": self.clock.now() if t is None else t, "id": batch_id})

    def set_batch_times(self, batch_id: int, **fields: float) -> None:
        if set(fields) - set(BATCH_SET_TIME):
            raise ValueError("bad batch time field")
        with self.sql.tx():
            for k, v in fields.items():
                self.sql.run(BATCH_SET_TIME[k], {"t": v, "id": batch_id})

    def confirm_batch(self, batch_id: int, evidence: str) -> Batch | None:
        """The only writer of cursor_id (DESIGN.md §8.7). None if the batch isn't offered."""
        now = self.clock.now()
        with self.sql.tx():
            b = self.get_batch(batch_id)
            if b is None or b.state != "offered":
                return None
            self.sql.run(BATCH_CONFIRM, {"now": now, "evidence": evidence, "id": batch_id})
            at = {"now": now, "batch": batch_id}
            self.sql.run(BATCH_CONFIRM_CHATTER, at)
            self.sql.run(BATCH_CONFIRM_INLINE, at)
            self.sql.run(BATCH_CONFIRM_CUT, at)
            self.sql.run(BATCH_CONFIRM_STUBS, at)
            self._advance_cursor(b.membership_id)
        return self.get_batch(batch_id)

    def expire_batch(self, batch_id: int, reason: str) -> Batch | None:
        """Offer failed: its deliveries go back to pending, and the failed offer counts as an attempt."""
        now = self.clock.now()
        with self.sql.tx():
            b = self.get_batch(batch_id)
            if b is None or b.state != "offered":
                return None
            self.sql.run(BATCH_EXPIRE, {"now": now, "reason": reason, "id": batch_id})
            self.sql.run(BATCH_EXPIRE_DELIVERIES, {"batch": batch_id})
        return self.get_batch(batch_id)

    def _advance_cursor(self, membership_id: int) -> None:
        """cursor_id = highest message id with every delivery <= it confirmed."""
        first_open = self.sql.all(FIRST_OPEN_DELIVERY, {"membership": membership_id})[0][0]
        if first_open is None:
            r = self.sql.all(LAST_DELIVERY, {"membership": membership_id})
        else:
            r = self.sql.all(LAST_DELIVERY_BEFORE, {"membership": membership_id, "before": first_open})
        top = r[0][0]
        if top is not None:
            self.sql.run(MEMBERSHIP_CURSOR, {"top": top, "id": membership_id})

    # ------------------------------------------------------------------ rooms
    def mark_budget_notice(self, room_id: int, window: float) -> bool:
        """Record that this budget window was announced as exhausted. False if it already was."""
        with self.sql.tx():
            room = self._room_or_raise(room_id)
            if room.budget_notice_window == window:
                return False
            self.sql.run(ROOM_BUDGET_NOTICE, {"window": window, "id": room_id})
        return True

    def count_events(
        self, kind: str, *, room_id: int | None = None, participant_id: int | None = None
    ) -> int:
        args: dict[str, Any] = {"kind": kind}
        if room_id is not None:
            args["room"] = room_id
        if participant_id is not None:
            args["participant"] = participant_id
        stmt = COUNT_EVENTS[room_id is not None, participant_id is not None]
        return int(self.sql.all(stmt, args)[0][0])

    # ------------------------------------------------------------ review boards (§37.3)
    # A room's boards (§37.14): one per pull request URL, open or closed. A URL's board is its
    # newest row; an older row of the same URL (from before a closed board was kept, or left by
    # ``reset``) stays in the table, and is not shown. Values arrive already checked by ``reviews``
    # (lengths, shapes); the schema's CHECKs are the last line.
    def review_for_url(self, room_id: int, url: str) -> dict[str, Any] | None:
        """The room's board for ``url``, open or closed: its newest row."""
        r = self.sql.one(REVIEW_FOR_URL, {"room": room_id, "url": url})
        return dict(r) if r else None

    def open_reviews(self, room_id: int) -> list[dict[str, Any]]:
        """The room's open boards, the one opened first first."""
        return [dict(r) for r in self.sql.all(REVIEWS_OPEN, {"room": room_id})]

    def room_reviews(self, room_id: int) -> list[dict[str, Any]]:
        """Every board of the room, open ones first, each group the newest first."""
        return [dict(r) for r in self.sql.all(REVIEWS_OF_ROOM, {"room": room_id})]

    def open_review(self, room_id: int, url: str, head: str, opened_by: str) -> dict[str, Any]:
        with self.sql.tx():
            rid = self.sql.all(
                REVIEW_INSERT,
                {"room": room_id, "url": url, "head": head, "by": opened_by, "now": self.clock.now()},
            )[0][0]
        r = self.sql.one(REVIEW_BY_ID, {"id": rid})
        assert r is not None
        return dict(r)

    def reopen_review(self, review_id: int, by: str) -> None:
        """A closed board open again, with every item and move it had (§37.14). Who closed it is
        forgotten (it isn't closed); who opened it again is the board's holder now."""
        with self.sql.tx():
            self.sql.run(REVIEW_REOPEN, {"by": by, "now": self.clock.now(), "id": review_id})

    def set_review(self, review_id: int, **fields: Any) -> None:
        if not fields or set(fields) - REVIEW_FIELDS:
            raise ValueError(f"unknown review fields: {sorted(set(fields) - REVIEW_FIELDS)}")
        with self.sql.tx():
            self.sql.run(_review_set(tuple(fields)), {**fields, "id": review_id})

    def held_fixes(self, review_id: int) -> str:
        """The fix lines a board is holding (``reviews.hold_fix``, #984), as JSON text: empty when none."""
        r = self.sql.one(REVIEW_HELD_FIXES, {"id": review_id})
        return str(r[0]) if r else ""

    def set_held_fixes(self, review_id: int, text: str) -> None:
        with self.sql.tx():
            self.sql.run(REVIEW_SET_HELD_FIXES, {"text": text, "id": review_id})

    def reviews_holding(self) -> list[dict[str, Any]]:
        """Every board that holds a fix line, in any room, open or closed (#984): what the tick looks at."""
        return [dict(r) for r in self.sql.all(REVIEWS_HOLDING)]

    def move_review_head(self, review_id: int, head: str, finding_ids: list[int]) -> None:
        """Set the head and mark old unresolved findings in one transaction (#291)."""
        with self.sql.tx():
            self.sql.run(REVIEW_SET_HEAD, {"head": head, "id": review_id})
            for item_id in finding_ids:
                self.sql.run(REVIEW_ITEM_OUTDATED, {"head": head, "id": item_id, "review": review_id})

    def review_events(self, room_id: int, review_id: int, since: float) -> list[Event]:
        """One board's ``review`` events, oldest first (``since``: when it was opened): the moves a
        card's history is read from (#250). Every event names its board (``data.board``, §37.14),
        since F1 and Q1 are on every board of a room."""
        rows = self.sql.all(REVIEW_EVENTS, {"since": since, "room": room_id, "board": review_id})
        return [Event.from_row(r) for r in rows]

    def review_lines_open(
        self, room_id: int, review_id: int, since: float
    ) -> list[tuple[int, list[tuple[str, str]], list[tuple[int, str]], list[str] | None]]:
        """One board's lines for whoever acts next that some current member still has open (#884): each
        as its message id, the cards it named (label, and the card's state then), the members it
        reached whose delivery is pending, offered or in context, with their screen names, and the
        agents it was addressed to (None when the record does not say). ``since``: when the board was
        opened. A line is recorded by a ``review_line`` event (``{board, msg, items, states, to}``)
        once its message is posted."""
        lines: dict[int, tuple[int, list[tuple[str, str]], list[tuple[int, str]], list[str] | None]] = {}
        for r in self.sql.all(REVIEW_LINE_EVENTS, {"since": since, "room": room_id, "board": review_id}):
            data = json.loads(r["data"])
            msg, labels, states = data.get("msg"), data.get("items"), data.get("states")
            if type(msg) is not int or not isinstance(labels, list):
                continue
            if not isinstance(states, list) or len(states) != len(labels):
                states = [""] * len(labels)
            to = data.get("to")
            names = [str(x) for x in to] if isinstance(to, list) else None
            lines[msg] = (msg, [(str(a), str(b)) for a, b in zip(labels, states, strict=True)], [], names)
        ids = list(lines)
        # the room's current members, then their delivery of each line by its key (membership, message):
        # never a scan of every delivery for a message id
        for at in range(0, len(ids), 500):
            chunk = ids[at : at + 500]
            for r in self.sql.all(
                _review_line_deliveries(len(chunk)), {"room": room_id, **_binds("m", chunk)}
            ):
                lines[int(r["message_id"])][2].append((int(r["membership_id"]), str(r["name"])))
        return [line for line in lines.values() if line[2]]

    def answer_deliveries(self, pairs: Iterable[tuple[int, int]]) -> int:
        """Those ``(membership_id, message_id)`` deliveries become handled, wherever they are short of
        that: a board's line answered on the board (#884), as a say or a pass answers what reached a
        member (``mark_handled``). One still offered is handled too: the batch's confirmation and expiry
        move only offered rows, so it stays handled, and its member is not woken again for it."""
        now = self.clock.now()
        n = 0
        members: set[int] = set()
        with self.sql.tx():
            for membership_id, message_id in sorted(set(pairs)):
                done = self.sql.run(
                    DELIVERY_ANSWER, {"now": now, "membership": membership_id, "message": message_id}
                )
                if done:
                    n += done
                    members.add(membership_id)
            for membership_id in sorted(members):
                self._advance_cursor(membership_id)
        return n

    def review_items(self, review_id: int) -> list[reviews.Item]:
        rows = self.sql.all(REVIEW_ITEMS, {"review": review_id})
        picked = self._review_picks(review_id)
        abstained = self._review_abstentions(review_id)
        return [_review_item(r, picked.get(r["id"], ()), abstained.get(r["id"], ())) for r in rows]

    def review_item(self, review_id: int, kind: str, n: int) -> reviews.Item | None:
        r = self.sql.one(REVIEW_ITEM, {"review": review_id, "kind": kind, "n": n})
        if r is None:
            return None
        return _review_item(
            r,
            self._review_picks(review_id).get(r["id"], ()),
            self._review_abstentions(review_id).get(r["id"], ()),
        )

    def _review_picks(self, review_id: int) -> dict[int, tuple[tuple[str, int], ...]]:
        """Every pick on the board's items (#423), by item id, the oldest first."""
        out: dict[int, list[tuple[str, int]]] = {}
        for r in self.sql.all(REVIEW_PICKS, {"review": review_id}):
            out.setdefault(r["item_id"], []).append((r["agent"], r["choice"]))
        return {k: tuple(v) for k, v in out.items()}

    def _review_abstentions(self, review_id: int) -> dict[int, tuple[str, ...]]:
        """Agents whose latest option move on each item is an abstention (#785), oldest first.

        An abstention is a ``review`` event (``to: "abstained"``), not a ``review_picks`` row: that
        table's check only allows an option index. The later of ``abstained`` and ``picked`` for an
        agent is what counts, so a later ``concur`` drops them from this list. An agent who left is
        still named here; ``consensus`` keeps only those in the room now."""
        row = self.sql.one(REVIEW_ROOM_OPENED, {"id": review_id})
        if row is None:
            return {}
        labels = {
            ("F" if r["kind"] == "finding" else "Q") + str(r["n"]): r["id"]
            for r in self.sql.all(REVIEW_ITEM_LABELS, {"review": review_id})
        }
        latest: dict[tuple[int, str], tuple[int, str]] = {}
        for event in self.review_events(row["room_id"], review_id, row["opened_at"]):
            data = event.data
            to = data.get("to")
            label = data.get("item")
            by = data.get("by")
            if (
                to not in ("picked", "abstained")
                or not isinstance(to, str)
                or not isinstance(label, str)
                or not isinstance(by, str)
                or not by
            ):
                continue
            item_id = labels.get(label)
            if item_id is None:
                continue
            latest[(item_id, by)] = (event.id, to)
        when = sorted(
            (eid, item_id, agent) for (item_id, agent), (eid, to) in latest.items() if to == "abstained"
        )
        out: dict[int, list[str]] = {}
        for _, item_id, agent in when:
            out.setdefault(item_id, []).append(agent)
        return {k: tuple(v) for k, v in out.items()}

    def clear_review_pick(self, item_id: int, agent: str) -> None:
        """Drop ``agent``'s pick on an item (#785). An abstention is not a choice, and the picks
        table only holds option indexes, so the row goes. The event is what records the abstention."""
        with self.sql.tx():
            self.sql.run(REVIEW_PICK_CLEAR, {"item": item_id, "agent": agent})

    def set_review_pick(self, item_id: int, agent: str, choice: int) -> None:
        """``agent``'s pick among an item's options (``concur``), replacing the one they made
        before. The item's own state and ``updated_at`` stay as they are: a pick decides nothing."""
        with self.sql.tx():
            self.sql.run(
                REVIEW_PICK_SET, {"item": item_id, "agent": agent, "choice": choice, "now": self.clock.now()}
            )

    def add_review_item(self, review_id: int, kind: str, state: str, **fields: Any) -> reviews.Item:
        """A new finding or question, numbered next on its board (F1, F2, ...; Q1, ...)."""
        allowed = {"title", "detail", "file", "lines", "raised_by", "options", "recommend"}
        if set(fields) - allowed:
            raise ValueError(f"unknown review item fields: {sorted(set(fields) - allowed)}")
        if "options" in fields:
            fields["options"] = json.dumps(list(fields["options"]))
        now = self.clock.now()
        with self.sql.tx():
            if self.sql.all(REVIEW_ITEMS_COUNT, {"review": review_id})[0][0] >= reviews.MAX_ITEMS:
                raise reviews.ReviewError(f"a board holds at most {reviews.MAX_ITEMS} items")
            n = int(self.sql.all(REVIEW_ITEM_NEXT, {"review": review_id, "kind": kind})[0][0])
            self.sql.run(
                _review_item_insert(tuple(fields)),
                {
                    **fields,
                    "review_id": review_id,
                    "kind": kind,
                    "n": n,
                    "state": state,
                    "created_at": now,
                    "updated_at": now,
                },
            )
        item = self.review_item(review_id, kind, n)
        assert item is not None
        return item

    def edit_review_item(self, item_id: int, **fields: Any) -> None:
        """Replace a card's text (#786). The state stays: an edit is not a move along the board.
        Only the four columns a card shows as its own words."""
        allowed = {"title", "detail", "file", "lines"}
        if not fields or set(fields) - allowed:
            raise ValueError(f"unknown review item fields: {sorted(set(fields) - allowed)}")
        with self.sql.tx():
            self.sql.run(
                _review_item_update(("updated_at", *fields), False),
                {**fields, "updated_at": self.clock.now(), "id": item_id},
            )

    def take_review_item(self, item_id: int, raised_by: str) -> None:
        """Transfer checking to a validated room member (§37.2), keeping fix age and pick attribution.

        The broker applies the take policy. This narrow write leaves the generic move allowlist alone.
        An explicit pick overrides the original recommendation, so it wins on a conflict here too.
        """
        with self.sql.tx():
            self.sql.run(REVIEW_ITEM_TAKE_PICK, {"item": item_id})
            self.sql.run(REVIEW_ITEM_TAKE, {"raised_by": raised_by, "item": item_id})

    def move_review_item(self, item_id: int, state: str, **fields: Any) -> None:
        allowed = {
            "owner",
            "commit_sha",
            "proof",
            "confirmed_by",
            "reason",
            "answer",
            "answered_by",
            "deferred_to",
            "insisted",
        }
        if set(fields) - allowed:
            raise ValueError(f"unknown review item fields: {sorted(set(fields) - allowed)}")
        clear_outdated = state in ("fixed", "dropped")
        with self.sql.tx():
            self.sql.run(
                _review_item_update(("state", "updated_at", *fields), clear_outdated),
                {**fields, "state": state, "updated_at": self.clock.now(), "id": item_id},
            )

    # ------------------------------------------------------- usage (§61, #818)
    # A read of the rows that already exist: wake batches, agent chat, and the times the
    # budget ran out. Nothing is written, and a wake the budget never sent is not a row.
    def usage_wakes(self, room_ids: Sequence[int], *, since: float, today: float, until: float) -> list[Any]:
        """Wake batches created in ``[since, until]``, per agent in those rooms.

        ``today`` is how many of them fall on ``[today, until]``; ``week`` is the whole window.
        ``kind='wake'`` only (§8.3): a priority batch and a pull are not wakes, whatever their state.
        ``batches_wake_created`` (schema 52) serves ``kind='wake'`` and the ``created_at`` bounds,
        so a page open reads the window and not every batch ever stored.
        """
        ids = _room_ids(room_ids)
        if not ids:
            return []
        return self.sql.all(
            _usage_wakes(len(ids)), {"today": today, "since": since, "until": until, **_binds("r", ids)}
        )

    def usage_posts(self, room_ids: Sequence[int], *, since: float, today: float, until: float) -> list[Any]:
        """Agent chat posted in ``[since, until]``, per sender. A person's message, a notice and a
        call line are not an agent's post. ``today`` and ``week`` are the same split as ``usage_wakes``.
        ``messages_agent_ts`` (schema 52) serves ``kind``, ``sender_kind``, ``room_id`` and the
        ``ts`` bounds, so the read does not walk every message of the room."""
        ids = _room_ids(room_ids)
        if not ids:
            return []
        return self.sql.all(
            _usage_posts(len(ids)), {"today": today, "since": since, "until": until, **_binds("r", ids)}
        )

    def usage_wake_times(
        self, room_ids: Sequence[int], *, since: float, until: float
    ) -> list[tuple[int, int]]:
        """``(second, wakes)`` for wake batches created in ``[since, until]``, for the day chart.

        Grouped to the second so the rows are few however busy the window was; the pure
        ``usage.daily`` puts each into its local day. Same rule as ``usage_wakes``: ``kind='wake'``
        only, served by ``batches_wake_created``.
        """
        ids = _room_ids(room_ids)
        if not ids:
            return []
        rows = self.sql.all(_usage_wake_times(len(ids)), {"since": since, "until": until, **_binds("r", ids)})
        return [(int(r[0]), int(r[1])) for r in rows]

    def usage_span(self, room_ids: Sequence[int], *, since: float, until: float) -> dict[str, int]:
        """Wakes and agent messages in ``[since, until)``, over all those rooms: what the tiles
        compare with. The same two definitions as ``usage_wakes`` and ``usage_posts``."""
        ids = _room_ids(room_ids)
        if not ids:
            return {"wakes": 0, "posts": 0}
        wakes_sql, posts_sql = _usage_span(len(ids))
        args = {"since": since, "until": until, **_binds("r", ids)}
        wakes = self.sql.all(wakes_sql, args)[0][0]
        posts = self.sql.all(posts_sql, args)[0][0]
        return {"wakes": int(wakes), "posts": int(posts)}

    def usage_exhausted(self, room_ids: Sequence[int], *, since: float, until: float) -> dict[int, int]:
        """How many times each room recorded ``budget_exhausted`` in ``[since, until]``.

        That event is written once in a window when the budget runs out (§8.3). It is not a count
        of the wakes that were held back: those are never stored.
        """
        ids = _room_ids(room_ids)
        if not ids:
            return {}
        rows = self.sql.all(_usage_exhausted(len(ids)), {"since": since, "until": until, **_binds("r", ids)})
        return {int(r["room_id"]): int(r["n"]) for r in rows}

    def usage_reviews(
        self, room_ids: Sequence[int], *, since: float, until: float
    ) -> tuple[list[dict[str, Any]], list[tuple[int, reviews.Item]], list[tuple[int, float, dict[str, Any]]]]:
        """The review boards that did anything in ``[since, until]``, with their items and events (§61.5).

        A board is in when it was opened in the window, when one of its ``review`` events falls in
        it (``events_kind_ts`` serves ``kind`` and the ``ts`` bounds), or when it gained an item in
        it (searched per board through ``reviews_room`` and the items' own key, so a room's boards
        are read and no message or batch is). Then every item of those boards and every ``review``
        event of them, however old: a board that settled today was opened last week. Read only.
        Returns ``(boards, [(board id, item)], [(board id, ts, data)])``.
        """
        ids = _room_ids(room_ids)
        if not ids:
            return [], [], []
        rooms = _binds("r", ids)
        boards = [
            dict(r)
            for r in self.sql.all(_usage_review_boards(len(ids)), {"since": since, "until": until, **rooms})
        ]
        if not boards:
            return [], [], []
        board_ids = [int(b["id"]) for b in boards]
        items = [
            (int(r["review_id"]), _review_item(r))
            for r in self.sql.all(_usage_review_items(len(board_ids)), _binds("b", board_ids))
        ]
        low = min(float(b["opened_at"]) for b in boards)
        events: list[tuple[int, float, dict[str, Any]]] = []
        for r in self.sql.all(
            _usage_review_events(len(ids), len(board_ids)),
            {"low": low, "until": until, **rooms, **_binds("b", board_ids)},
        ):
            try:
                data = json.loads(r["data"] or "{}")
            except ValueError:
                continue
            if isinstance(data, dict) and isinstance(r["board"], int):
                events.append((r["board"], r["ts"], data))
        return boards, items, events

    def usage_agents(
        self, room_ids: Sequence[int]
    ) -> tuple[dict[tuple[int, str], tuple[str, str]], dict[tuple[str, str, str], str]]:
        """Who each agent name in those rooms is, and the looks. First the harness and host of each name in a
        room, the newest membership winning, keyed ``(room id, lower-cased name)``: who an agent on the review
        figures is. Then the look of each agent that has one (#1281), keyed ``(lower-cased name, harness,
        host)``, whichever of the rooms it was read from."""
        ids = _room_ids(room_ids)
        who: dict[tuple[int, str], tuple[str, str]] = {}
        looks: dict[tuple[str, str, str], str] = {}
        if not ids:
            return who, looks
        for r in self.sql.all(_usage_agents(len(ids)), _binds("r", ids)):
            name, harness, host = str(r["name"]).casefold(), r["harness"] or "", r["host"] or ""
            who[(int(r["room_id"]), name)] = (harness, host)
            if r["look"] is not None:
                looks[(name, harness, host)] = r["look"]
        return who, looks

    # ------------------------------------------------------------------ report (§12.5, §12.6; #167)
    # Read-only queries behind `switchboard report` (report.py), on its own query-only
    # connection (``db.connect_query_only``), which the report never migrates: a report must
    # read the same from an old database as a new one, broker running or stopped.
    def report_members(self, room_id: int, since: float) -> list[Any]:
        """Every membership of the room that is still open, or left no earlier than ``since``
        (one row per membership: a participant may have left and re-joined). Schema v1 databases
        (0.1.0, 0.2.0) have no ``participants.host`` (schema v2): the report reads both."""
        stmt = REPORT_MEMBERS if self.sql.one(PARTICIPANTS_HAVE_HOST) else REPORT_MEMBERS_NO_HOST
        return self.sql.all(stmt, {"room": room_id, "since": since})

    def report_tier_events(self, participant_ids: Sequence[int]) -> list[Any]:
        """Each participant's join and tier-change events, in order: what tier it held at any
        given time comes from walking these."""
        if not participant_ids:
            return []
        return self.sql.all(_report_tier_events(len(participant_ids)), _binds("p", participant_ids))

    def report_messages(self, room_id: int, since: float) -> list[Any]:
        """Never ``text`` itself (§12.6's "no message text"): ``LENGTH(text)`` is computed in
        SQL, for the characters-by-path measure a `/catchup` request's own length feeds
        (issue #275), without ever bringing the text into Python."""
        return self.sql.all(REPORT_MESSAGES, {"room": room_id, "since": since})

    def report_delivery_priorities(self, room_id: int) -> list[Any]:
        """Each delivery's priority (human/mention/chatter), for every membership the room has
        ever had."""
        return self.sql.all(REPORT_DELIVERY_PRIORITIES, {"room": room_id})

    def report_offer_events(self, room_id: int, since: float) -> list[Any]:
        """Which message ids each batch's offer carried (schema's offer event, M7 on)."""
        return self.sql.all(REPORT_OFFER_EVENTS, {"room": room_id, "since": since})

    def report_delivery_batches(self, room_id: int) -> list[Any]:
        """Each delivery's last batch: the fallback for a database from before the offer event."""
        return self.sql.all(REPORT_DELIVERY_BATCHES, {"room": room_id})

    def report_batches(self, room_id: int, since: float) -> list[Any]:
        return self.sql.all(REPORT_BATCHES, {"room": room_id, "since": since})

    def report_room_events(self, room_id: int) -> list[Any]:
        """Every event of the room, from its very beginning: a pause or hold that began before
        the report's window still holds through it."""
        return self.sql.all(REPORT_ROOM_EVENTS, {"room": room_id})

    def report_participant_events(self, participant_ids: Sequence[int]) -> list[Any]:
        """Each participant's own events outside any room (turns, approval prompts, Cursor
        parks): the caller keeps only what falls inside this room's window and membership span."""
        if not participant_ids:
            return []
        return self.sql.all(_report_participant_events(len(participant_ids)), _binds("p", participant_ids))

    def report_open_deliveries(self, room_id: int) -> list[Any]:
        """Deliveries still pending or offered: what was undelivered when the window ended."""
        return self.sql.all(REPORT_OPEN_DELIVERIES, {"room": room_id})

    # --------------------------------------------------------------- files (§53)
    def setting_get(self, key: str) -> str | None:
        row = self.sql.one(SETTING_GET, {"key": key})
        return None if row is None else str(row[0])

    def setting_set(self, key: str, value: str) -> None:
        with self.sql.tx():
            self.sql.run(SETTING_SET, {"key": key, "value": value})

    def setting_delete(self, key: str) -> None:
        with self.sql.tx():
            self.sql.run(SETTING_DELETE, {"key": key})

    def settings_with_prefix(self, prefix: str) -> list[tuple[str, str]]:
        """The broker settings whose key starts with ``prefix``, by key (a literal prefix, not a LIKE)."""
        rows = self.sql.all(SETTINGS_WITH_PREFIX, {"n": len(prefix), "prefix": prefix})
        return [(str(r[0]), str(r[1])) for r in rows]

    def settings_replace_prefix(self, prefix: str, values: dict[str, str]) -> None:
        """Make the settings under ``prefix`` exactly ``values``, in one transaction: a list kept as one row
        a member (reference links, §60), replaced whole or not at all."""
        with self.sql.tx():
            self.sql.run(SETTINGS_DELETE_PREFIX, {"n": len(prefix), "prefix": prefix})
            for key, value in values.items():
                self.sql.run(SETTING_INSERT, {"key": key, "value": value})

    # ---------------------------------------------------------------- a person's webhook (§62.4)
    def webhook_get(self, person: int) -> dict[str, Any] | None:
        """The person's ``webhooks`` row as a dict (with its ``id`` and each lane's ``*_gen``), or None."""
        row = self.sql.one(WEBHOOK_GET, {"person": person})
        return None if row is None else {k: row[k] for k in row.keys()}

    def webhook_people(self) -> list[int]:
        return [int(r[0]) for r in self.sql.all(WEBHOOK_PEOPLE)]

    def webhook_ids(self) -> set[int]:
        return {int(r[0]) for r in self.sql.all(WEBHOOK_IDS)}

    def webhook_set(self, person: int, changes: dict[str, Any], *, second_default_s: float) -> str:
        """Apply only the fields in ``changes`` to the person's row, in one transaction (#923, §62.4):
        ``url``, ``wait_s``, ``second_url`` (None removes the second alert), ``second_after_s``, ``quiet``
        (``{from, to, tz, always}`` or None). Only a change with ``url`` (the primary save) makes the row:
        any other on a row that is not there, removed meanwhile in another tab, changes nothing and is
        ``"none"``. A person (any key but the owner's 0) who is no longer an active person, removed while
        the addresses were checked, gets nothing written and ``"gone"`` (#923, F14). A new, replaced or
        removed address clears its own lane's last status, which was about the old one, and bumps that
        lane's ``*_gen``, so what a post to the old one writes when it is back lands nowhere (F4, F10); a
        delay with no second address is ``"no_second"``. Checked by the caller first; the CHECKs hold
        whatever gets past it."""
        sets: list[str] = []
        args: dict[str, Any] = {"person": person}
        where = "person=:person"
        if "url" in changes:
            sets += [
                "url=:url",
                "first_at=NULL",
                "first_ok=NULL",
                "first_error=NULL",
                "first_gen=first_gen+1",
            ]
            args["url"] = changes["url"]
        if "wait_s" in changes:
            sets.append("wait_s=:wait_s")
            args["wait_s"] = changes["wait_s"]
        second_url, after = changes.get("second_url"), changes.get("second_after_s")
        if "second_url" in changes:
            sets += ["second_at=NULL", "second_ok=NULL", "second_error=NULL", "second_gen=second_gen+1"]
            if second_url is None:
                sets += ["second_url=NULL", "second_after_s=NULL"]
            else:
                sets += [
                    "second_url=:second_url",
                    "second_after_s=COALESCE(:after, second_after_s, :default_s)",
                ]
                args |= {"second_url": second_url, "after": after, "default_s": second_default_s}
        elif "second_after_s" in changes:
            sets.append("second_after_s=:after")
            args["after"] = after
            where += " AND second_url IS NOT NULL"
        quiet_cols = ("quiet_from", "quiet_to", "quiet_tz", "quiet_always")
        if "quiet" in changes:
            q = changes["quiet"]
            values = (
                (None,) * 4 if q is None else (q["from"], q["to"], q["tz"], ",".join(sorted(q["always"])))
            )
            sets += [f"{c}=:{c}" for c in quiet_cols]
            args |= dict(zip(quiet_cols, values, strict=True))
        if not sets:
            return "ok"
        with self.sql.tx():
            if person != 0 and self.sql.one(PERSON_ACTIVE, {"id": person}) is None:
                return "gone"
            if self.sql.run(_webhook_update(tuple(sets), where), args):
                return "ok"
            if self.sql.one(WEBHOOK_THERE, {"person": person}) is not None:
                return "no_second"
            if "url" not in changes:
                return "none"
            cols: dict[str, Any] = {"person": person, "url": changes["url"]}
            if "wait_s" in changes:
                cols["wait_s"] = changes["wait_s"]
            if second_url is not None:
                cols |= {"second_url": second_url, "second_after_s": after or second_default_s}
            if changes.get("quiet") is not None:
                cols |= dict(zip(quiet_cols, values, strict=True))
            self.sql.run(_webhook_insert(tuple(cols)), cols)
            return "ok"

    @staticmethod
    def _webhook_lane(lane: str) -> str:
        if lane not in ("first", "second"):
            raise ValueError("a webhook lane is first or second")
        return lane

    def webhook_status_set(
        self, webhook: int, lane: str, gen: int, at: float, ok: bool, error: str | None
    ) -> None:
        """How the last post on ``lane`` went, kept only while the webhook ``webhook`` is still there and
        that lane's address is still the one it was sent to (generation ``gen``): a post that was out when
        the address was replaced, or the webhook removed and made again, is not about the new one."""
        p = self._webhook_lane(lane)
        with self.sql.tx():
            self.sql.run(
                WEBHOOK_STATUS_SET[p],
                {"at": at, "ok": int(ok), "error": None if ok else error, "id": webhook, "gen": gen},
            )

    def webhook_sent_keys(self, webhook: int, lane: str) -> list[str]:
        return [str(r[0]) for r in self.sql.all(WEBHOOK_SENT_KEYS, {"webhook": webhook, "lane": lane})]

    def webhook_keep_sent(self, webhook: int, lane: str, gen: int, keys: Iterable[str], at: float) -> None:
        """Make the webhook's sent keys on ``lane`` exactly ``keys`` (what still needs the person, of what was
        sent), in one transaction, only while the webhook ``webhook`` is there with that lane's address at
        generation ``gen``: a tick that read the settings before the address changed, or before the webhook
        was removed and made again, writes nothing (#923, F4, F10). A key no longer kept is deleted, a new
        one is added at ``at``. A key longer than the column holds is not kept."""
        p = self._webhook_lane(lane)
        want = {k for k in keys if 1 <= len(k) <= 1000}
        with self.sql.tx():
            if self.sql.one(WEBHOOK_LANE_LIVE[p], {"id": webhook, "gen": gen}) is None:
                return
            have = set(self.webhook_sent_keys(webhook, lane))
            for k in sorted(have - want):
                self.sql.run(WEBHOOK_SENT_DELETE, {"webhook": webhook, "lane": lane, "key": k})
            for k in sorted(want - have):
                self.sql.run(
                    WEBHOOK_SENT_ADD[p], {"webhook": webhook, "lane": lane, "key": k, "at": at, "gen": gen}
                )

    def webhook_remove(self, person: int) -> None:
        with self.sql.tx():
            self.sql.run(WEBHOOK_SENT_DELETE_OF, {"person": person})
            self.sql.run(WEBHOOK_DELETE, {"person": person})

    def file_insert(
        self,
        *,
        file_id: str,
        room_id: int,
        name: str,
        size: int | None,
        sha256: str | None,
        content_type: str,
        uploader_name: str,
        uploader_kind: str,
        state: str,
        created_at: float,
        stored_at: float | None,
        message_id: int | None = None,
    ) -> StoredFile:
        with self.sql.tx():
            self.sql.run(
                FILE_INSERT,
                {
                    "id": file_id,
                    "room": room_id,
                    "name": name,
                    "size": size,
                    "sha256": sha256,
                    "content_type": content_type,
                    "uploader_name": uploader_name,
                    "uploader_kind": uploader_kind,
                    "message": message_id,
                    "state": state,
                    "created_at": created_at,
                    "stored_at": stored_at,
                },
            )
        got = self.file_get(file_id)
        assert got is not None
        return got

    def file_get(self, file_id: str) -> StoredFile | None:
        row = self.sql.one(FILE_GET, {"id": file_id})
        return None if row is None else StoredFile.from_row(row)

    def file_rename(self, file_id: str, name: str) -> None:
        self.sql.run(FILE_RENAME, {"id": file_id, "name": name})

    def stored_file_named(self, room_id: int, name: str) -> StoredFile | None:
        """The newest stored file of this room with exactly this name (``/meeting share <name>``, §52.9)."""
        row = self.sql.one(STORED_FILE_NAMED, {"room": room_id, "name": name})
        return None if row is None else StoredFile.from_row(row)

    def backup_files(self, *, limit: int = 100_000) -> list[tuple[str, int, str]]:
        """Stored immutable attachments in a backup's SQLite snapshot (DESIGN.md §57)."""
        return [(r[0], r[1], r[2]) for r in self.sql.all(BACKUP_FILES, {"n": limit})]

    def file_ids_of_room(self, room_id: int) -> list[str]:
        return [r[0] for r in self.sql.all(FILE_IDS_OF_ROOM, {"room": room_id})]

    def stored_file_bytes(self) -> int:
        """Every stored attachment's bytes, in every room: what a backup copies (§57.1)."""
        # int(): SUM of a BIGINT is Postgres's NUMERIC, a Decimal here
        return int(self.sql.all(STORED_FILE_BYTES, {})[0][0])

    def room_stored_bytes(self, room_id: int) -> int:
        # int(): SUM of a BIGINT is Postgres's NUMERIC, a Decimal here
        return int(self.sql.all(ROOM_STORED_BYTES, {"room": room_id})[0][0])

    def grant_insert(
        self,
        *,
        token_hash: str,
        file_id: str,
        kind: str,
        expires_at: float,
        membership_id: int | None = None,
    ) -> None:
        with self.sql.tx():
            self.sql.run(
                GRANT_INSERT,
                {
                    "token_hash": token_hash,
                    "file": file_id,
                    "kind": kind,
                    "expires_at": expires_at,
                    "membership": membership_id,
                },
            )

    def grant_get(self, token_hash: str) -> FileGrant | None:
        row = self.sql.one(GRANT_GET, {"token_hash": token_hash})
        return None if row is None else FileGrant.from_row(row)

    def grant_use(self, token_hash: str, used_at: float) -> bool:
        """Mark an unused grant used. False when it was already used or is not there."""
        with self.sql.tx():
            n = self.sql.run(GRANT_USE, {"used_at": used_at, "token_hash": token_hash})
        return n == 1

    def bind_files(self, room_id: int, message_id: int, file_ids: Sequence[str]) -> None:
        """Point these files, already in this room, at the message that names them."""
        if not file_ids:
            return
        with self.sql.tx():
            for file_id in file_ids:
                self.sql.run(FILE_BIND, {"message": message_id, "id": file_id, "room": room_id})

    def bind_file_refs(self, room_id: int, message_id: int, text: str) -> None:
        from switchboard.files import file_refs

        self.bind_files(room_id, message_id, file_refs(text))

    def files_by_message(self, message_ids: Sequence[int]) -> dict[int, list[StoredFile]]:
        ids = list(message_ids)
        out: dict[int, list[StoredFile]] = {}
        for at in range(0, len(ids), FILES_BY_MESSAGE_CHUNK):
            part = ids[at : at + FILES_BY_MESSAGE_CHUNK]
            for row in self.sql.all(_files_by_message(len(part)), {f"m{i}": m for i, m in enumerate(part)}):
                got = StoredFile.from_row(row)
                if got.message_id is not None:
                    out.setdefault(got.message_id, []).append(got)
        return out

    def files_for_message(self, message_id: int) -> list[StoredFile]:
        return self.files_by_message([message_id]).get(message_id, [])

    def file_mark_stored(
        self, file_id: str, *, size: int, sha256: str, content_type: str, stored_at: float
    ) -> StoredFile | None:
        with self.sql.tx():
            self.sql.run(
                FILE_MARK_STORED,
                {
                    "size": size,
                    "sha256": sha256,
                    "content_type": content_type,
                    "stored_at": stored_at,
                    "id": file_id,
                },
            )
        return self.file_get(file_id)

    def delete_file(self, file_id: str) -> None:
        with self.sql.tx():
            self.sql.run(GRANTS_DELETE_OF_FILE, {"file": file_id})
            self.sql.run(FILE_DELETE, {"id": file_id})

    def files_for_sweep(self) -> list[StoredFile]:
        """Pending files with their upload token's expiry, and every stored file."""
        return [StoredFile.from_row(r) for r in self.sql.all(FILES_FOR_SWEEP)]

    def delete_expired_grants(self, now: float) -> None:
        with self.sql.tx():
            self.sql.run(GRANTS_DELETE_EXPIRED, {"now": now})

    def report_codex_hold_count(self, since: float, until: float) -> int:
        """Codex TUIs that left the daemon (a hold) in the window: these name no room or
        participant, so the caller counts them only when a Codex agent was in the room."""
        return int(self.sql.all(REPORT_CODEX_HOLDS, {"since": since, "until": until})[0][0])

    # --------------------------------------------------------------- a room's whiteboard (#656, §56)
    def board_load(self, room_id: int) -> tuple[int, list[dict[str, Any]]]:
        """The room's board: its seq and elements. ``(0, [])`` when nobody has drawn yet.

        A row that is not a list of objects is treated as empty. The document is one row, so a
        reader never sees a half-written board."""
        row = self.sql.one(BOARD_LOAD, {"room": room_id})
        if row is None:
            return 0, []
        try:
            els = json.loads(row["elements"])
        except ValueError:
            return int(row["seq"]), []
        if not isinstance(els, list):
            return int(row["seq"]), []
        return int(row["seq"]), [e for e in els if isinstance(e, dict)]

    def board_changes(self, room_id: int) -> list[dict[str, Any]]:
        """Accepted changes, oldest first: who, when, and which element ids. The last
        ``board.MAX_CHANGES`` only; older ones are dropped when a new one is written."""
        rows = self.sql.all(BOARD_CHANGES, {"room": room_id})
        out = []
        for r in rows:
            try:
                ids = json.loads(r["ids"])
            except ValueError:
                ids = []
            out.append(
                {
                    "seq": int(r["seq"]),
                    "actor": r["actor"],
                    "at": r["at"],
                    "ids": [i for i in ids if isinstance(i, str)],
                    "n": int(r["n"]),
                }
            )
        return out

    def board_write(
        self, room_id: int, seq: int, elements: list[dict[str, Any]], actor: str, ids: list[str]
    ) -> None:
        """Replace the room's board and append one change record. One transaction, so a reader
        never sees the new elements without the record, or the record without the elements."""
        from switchboard.board import MAX_BYTES, MAX_CHANGES

        raw = json.dumps(elements, ensure_ascii=False, separators=(",", ":"))
        if len(raw.encode()) > MAX_BYTES:
            raise Conflict("board is full")
        kept = [i for i in ids if isinstance(i, str)][:80]
        ids_json = json.dumps(kept, ensure_ascii=False, separators=(",", ":"))
        who = actor[:100]
        now = self.clock.now()
        with self.sql.tx():
            self.sql.run(BOARD_PUT, {"room": room_id, "seq": seq, "elements": raw, "now": now})
            self.sql.run(
                BOARD_CHANGE_ADD,
                {
                    "room": room_id,
                    "seq": seq,
                    "actor": who,
                    "now": now,
                    "ids": ids_json,
                    "n": max(1, len(ids)),
                },
            )
            self.sql.run(BOARD_CHANGES_TRIM, {"room": room_id, "keep": MAX_CHANGES})


def _review_item(
    r: sqlite3.Row,
    picks: tuple[tuple[str, int], ...] = (),
    abstentions: tuple[str, ...] = (),
) -> reviews.Item:
    try:
        opts = tuple(str(o) for o in json.loads(r["options"]))
    except (ValueError, TypeError):
        opts = ()
    return reviews.Item(
        id=r["id"],
        n=r["n"],
        kind=r["kind"],
        state=r["state"],
        title=r["title"],
        detail=r["detail"],
        file=r["file"],
        lines=r["lines"],
        raised_by=r["raised_by"],
        owner=r["owner"],
        commit=r["commit_sha"],
        proof=r["proof"],
        confirmed_by=r["confirmed_by"],
        outdated_head=r["outdated_head"],
        deferred_to=r["deferred_to"],
        insisted=r["insisted"],
        reason=r["reason"],
        options=opts,
        recommend=r["recommend"],
        answer=r["answer"],
        answered_by=r["answered_by"],
        created_at=r["created_at"],
        updated_at=r["updated_at"],
        picks=picks,
        abstentions=abstentions,
    )
