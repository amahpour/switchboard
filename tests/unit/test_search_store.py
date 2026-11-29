"""The search index and ``Store.search`` (DESIGN.md §58, #724), on both engines (§58.7, #1028).

SQLite's index is FTS5, kept by triggers; Postgres's is ``messages_search``, a ``tsvector`` of FTS5's own
tokens that a trigger marks and the store writes. So these insert and delete through the store and the SQL
a hand edit or a room's deletion would run, and read through the one search method, on each engine
(``store_on``; the Postgres case runs with ``SWITCHBOARD_TEST_POSTGRES_URL``). What they catch: a notice or
system line in the index, an index that drifts from the messages (a delete that leaves a hit, an edit that
keeps the old words), a filter that is ignored, a cursor that repeats or skips, a search that reads a room
it was not given, and an engine that finds other lines, or writes another snippet, than the other does."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from conftest import FakeClock
from sqlalchemy import text

from switchboard import db, search, store_engine
from switchboard.broker import search as broker_search
from switchboard.broker.hub import Hub
from switchboard.broker.service import BrokerInfo, RoomService
from switchboard.config import Config
from switchboard.store import Store

NONCE = "abc123"

pytestmark = pytest.mark.postgres


@pytest.fixture
def st(store_on: Store) -> Store:
    return store_on


def sql(st: Store, statement: str, **params: object) -> int:
    """A statement the store never runs (a hand edit, a test's own time), on either engine."""
    return st.sql.run(text(statement), params)


def say(
    st: Store,
    room: int,
    text: str,
    *,
    name: str = "alice",
    kind: str = "human",
    ts: float | None = None,
    msg_kind: str = "chat",
    via: str = "web",
    harness: str | None = None,
) -> int:
    m = st.insert_message(
        room, sender_name=name, sender_kind=kind, via=via, text=text, kind=msg_kind, sender_harness=harness
    )
    if ts is not None:
        sql(st, "UPDATE messages SET ts=:ts WHERE id=:id", ts=ts, id=m.id)
    return m.id


def find(st: Store, rooms: list[int], q: str, **kw: object) -> list[int]:
    got = st.search(rooms, search.match_query(q) or "", nonce=NONCE, **kw)  # type: ignore[arg-type]
    return [h["id"] for h in got["hits"]]


def index_rows(st: Store) -> int:
    """How many lines the engine's index itself holds (the search joins the messages, so a stale entry
    would hide there): FTS5's documents, or Postgres's rows."""
    if st.sql.backend == store_engine.SQLITE:
        st.con.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
        return int(st.con.execute("SELECT COUNT(*) FROM messages_fts_docsize").fetchone()[0])
    return int(st.sql.one(text("SELECT COUNT(*) FROM messages_search"))[0])


def test_chat_lines_are_indexed_and_notices_and_system_lines_are_not(st: Store) -> None:
    """A person's, an agent's and a call's lines are found; a notice, a join line and a system chat line
    are not. Fails if the index covers everything in ``messages`` (a notice would be a result)."""
    r = st.create_room("#build", "alice", 60, 0).id
    a = say(st, r, "needle from a person")
    b = say(st, r, "needle from an agent", name="claude-1", kind="agent", via="mcp", harness="claude")
    c = say(st, r, "needle from a call", name="bob", kind="meeting", via="meeting")
    say(st, r, "needle in a notice", name="switchboard", kind="system", via="system", msg_kind="notice")
    say(st, r, "needle joined", name="claude-1", kind="agent", via="mcp", msg_kind="join")
    say(st, r, "needle from system chat", name="switchboard", kind="system", via="system")
    assert find(st, [r], "needle") == [c, b, a]


def test_the_index_follows_a_room_deletion_and_an_edit(st: Store) -> None:
    """A deleted message stops being a hit (the delete trigger), and an edit moves the hit to the new words
    (the update trigger; the store never edits a message, so the SQL is run by hand). Fails if the index
    keeps a deleted message, which a later 'delete' would also corrupt."""
    r = st.create_room("#build", "alice", 60, 0).id
    m = say(st, r, "alpha beta")
    sql(st, "UPDATE messages SET text='gamma delta' WHERE id=:id", id=m)
    assert find(st, [r], "alpha") == [] and find(st, [r], "gamma") == [m]
    sql(st, "UPDATE messages SET kind='notice' WHERE id=:id", id=m)
    assert find(st, [r], "gamma") == []
    sql(st, "UPDATE messages SET kind='chat' WHERE id=:id", id=m)
    assert find(st, [r], "gamma") == [m]
    sql(st, "DELETE FROM messages WHERE id=:id", id=m)
    assert find(st, [r], "gamma") == []
    assert index_rows(st) == 0


def test_a_line_written_by_hand_is_found(st: Store) -> None:
    """A chat line that reached ``messages`` other than through ``insert_message`` (a restore, a hand
    edit) is found, and a notice written so is not: SQLite's trigger indexes it, and on Postgres the trigger
    marks it and the search writes its words first. Fails if Postgres's index held only what the store
    wrote itself."""
    r = st.create_room("#build", "alice", 60, 0).id
    for kind, words in (("chat", "handwritten line"), ("notice", "handwritten notice")):
        sql(
            st,
            "INSERT INTO messages(room_id, ts, sender_name, sender_kind, via, kind, text, mentions)"
            " VALUES(:room, 1, 'alice', 'human', 'web', :kind, :text, '[]')",
            room=r,
            kind=kind,
            text=words,
        )
    assert len(find(st, [r], "handwritten")) == 1 and index_rows(st) == 1


def test_only_the_given_rooms_are_read(st: Store) -> None:
    """The rooms are the caller's to choose, and nothing outside them is returned or counted. Fails if the
    search reads every room and filters afterwards, or if the count includes another room's lines."""
    a = st.create_room("#a", "alice", 60, 0).id
    b = st.create_room("#b", "alice", 60, 0).id
    ia, ib = say(st, a, "shared word"), say(st, b, "shared word")
    assert find(st, [a], "shared") == [ia]
    assert find(st, [a, b], "shared") == [ib, ia]
    assert find(st, [], "shared") == []
    got = st.search([a], search.match_query("shared") or "", nonce=NONCE, count=True)
    assert got["total"] == 1


def test_filters_narrow_by_sender_time_and_calls(st: Store) -> None:
    """Sender (any case), a time window (since inclusive, until exclusive) and calls off each narrow the
    hits and combine. Fails if a filter is ignored or the bounds are off by one."""
    r = st.create_room("#build", "alice", 60, 0).id
    a = say(st, r, "deploy now", ts=100.0)
    b = say(st, r, "deploy later", name="codex-1", kind="agent", via="mcp", harness="codex", ts=200.0)
    c = say(st, r, "deploy on the call", name="bob", kind="meeting", via="meeting", ts=300.0)
    assert find(st, [r], "deploy", sender="CODEX-1") == [b]
    assert find(st, [r], "deploy", since=200.0) == [c, b]
    assert find(st, [r], "deploy", until=200.0) == [a]
    assert find(st, [r], "deploy", calls=False) == [b, a]
    assert find(st, [r], "deploy", since=150.0, until=300.0, calls=False) == [b]
    assert find(st, [r], "deploy", sender="nobody") == []


def test_pages_are_newest_first_with_a_cursor_that_neither_repeats_nor_skips(st: Store) -> None:
    """120 matches come as 50, 50 and 20, newest first, each page starting after the last id of the one
    before; ``more`` is false on the last. Fails if the cursor is inclusive or the page is not cut at 50."""
    r = st.create_room("#build", "alice", 60, 0).id
    ids = [say(st, r, f"page word {i}") for i in range(120)]
    m = search.match_query("page word") or ""
    seen: list[int] = []
    before = None
    sizes = []
    while True:
        got = st.search([r], m, nonce=NONCE, before=before, limit=999)
        sizes.append(len(got["hits"]))
        seen += [h["id"] for h in got["hits"]]
        if not got["more"]:
            break
        before = got["hits"][-1]["id"]
    assert sizes == [50, 50, 20]
    assert seen == ids[::-1]


def test_the_count_is_capped(st: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """A common word does not make the count walk the whole index: past the cap it says so."""
    r = st.create_room("#build", "alice", 60, 0).id
    for i in range(7):
        say(st, r, f"cap word {i}")
    monkeypatch.setattr(Store, "SEARCH_COUNT_CAP", 5)
    got = st.search([r], search.match_query("cap") or "", nonce=NONCE, count=True)
    assert (got["total"], got["capped"]) == (5, True)


def test_snippets_carry_markers_that_parse_to_offsets(st: Store) -> None:
    """The snippet is the index's text with the hits wrapped, and ``parse_snippet`` turns it into text and
    ranges that cover the matched words, diacritics and case folded and a prefix included."""
    r = st.create_room("#build", "alice", 60, 0).id
    say(st, r, "Plan: the migration fails, we need a ROLLBACK path with Café style naming")
    got = st.search([r], search.match_query("cafe rollb") or "", nonce=NONCE)
    text, marks = search.parse_snippet(got["hits"][0]["snippet"], NONCE)
    assert [text[a:b] for a, b in marks] == ["ROLLBACK", "Café"]


def test_matching_is_by_word_with_diacritics_and_case_folded(st: Store) -> None:
    r = st.create_room("#build", "alice", 60, 0).id
    m = say(st, r, "RÉSUMÉ of the schema 49 migration")
    assert find(st, [r], "resume") == [m]
    assert find(st, [r], '"schema 49"') == [m]
    assert find(st, [r], '"49 schema"') == []
    assert find(st, [r], "migr") == [m]
    assert find(st, [r], "igration") == []  # a prefix, not a substring


def test_around_a_message_is_a_window_of_its_own_room(st: Store) -> None:
    """20 before, the message, 20 after, any kind of line, oldest first; a message of another room is not
    found. Fails if the window crosses rooms or leaves out the notices the log shows."""
    r = st.create_room("#build", "alice", 60, 0).id
    other = st.create_room("#other", "alice", 60, 0).id
    ids = []
    for i in range(60):
        ids.append(say(st, r, f"line {i}", msg_kind="notice" if i == 29 else "chat"))
        say(st, other, f"elsewhere {i}")
    got = st.history_around(r, ids[30])
    assert [m.id for m in got] == ids[10:51]
    assert [m.id for m in st.history_around(r, ids[0])] == ids[:21]
    assert st.history_around(other, ids[30]) == []
    assert st.history_around(r, 999999) == []


def test_chat_around_is_chat_only_and_only_the_named_room(st: Store) -> None:
    """The agents' window (#741): each_side older chat lines, the message, each_side newer, notices left
    out as ``chat_history_before`` leaves them; another room's id, a missing id and a notice's id all give
    []; the web route's ``history_around`` keeps the notice. Fails if the window crosses rooms, includes
    system lines, or is not capped at 25 a side."""
    r = st.create_room("#build", "alice", 60, 0).id
    other = st.create_room("#other", "alice", 60, 0).id
    ids = []
    for i in range(70):
        ids.append(say(st, r, f"line {i}", msg_kind="notice" if i == 29 else "chat"))
        say(st, other, f"elsewhere {i}")
    chat = [i for n, i in enumerate(ids) if n != 29]
    mid = ids[35]
    assert [m.id for m in st.chat_around(r, mid, 2)] == [ids[33], ids[34], mid, ids[36], ids[37]]
    assert [m.id for m in st.chat_around(r, ids[30], 2)] == [ids[27], ids[28], ids[30], ids[31], ids[32]]
    assert [m.id for m in st.chat_around(r, mid, 1000)] == chat[chat.index(mid) - 25 : chat.index(mid) + 26]
    assert [m.id for m in st.chat_around(r, ids[0], 2)] == [ids[0], ids[1], ids[2]]
    assert [m.id for m in st.chat_around(r, mid, 0)] == [ids[34], mid, ids[36]]  # at least one a side
    assert st.chat_around(other, mid, 3) == [] and st.chat_around(r, 999999, 3) == []
    assert st.chat_around(r, ids[29], 3) == []  # a notice is not a chat message
    assert ids[29] in [m.id for m in st.history_around(r, ids[35])]  # the web route is unchanged


# ------------------------------------------------------------------ the same answers on both engines (#1028)

LONG = " ".join(f"w{i}" for i in range(40)) + " the needle sits here. " + " ".join(f"z{i}" for i in range(40))
CORPUS = {
    "plan": "Plan: the migration fails, we need a ROLLBACK path with Café style naming",
    "resume": "RÉSUMÉ of the schema-49 migration, see https://ci.example.com/run/49?x=1",
    "unicode": "naïve über straße 東京 tower; emoji 🚀 launch Ünïcödé",
    "mail": "deploy_now: the e-mail to alice@example.com said deploy now",
    "long": LONG,
}


def world(st: Store) -> tuple[Any, dict[str, int]]:
    """The corpus in a public room, with a line in a private room of someone else's, one in a closed room
    whose name is free (searchable, §58.4), one in a closed private room, a notice and a deleted line, and
    what ``broker.search.run`` needs to pick the rooms by the one rule (§44)."""
    room = st.create_room("#build", "alice", 60, 0).id
    ids = {key: say(st, room, line) for key, line in CORPUS.items()}
    say(st, room, "migration notice", name="switchboard", kind="system", via="system", msg_kind="notice")
    gone = say(st, room, "ghost migration words")
    sql(st, "DELETE FROM messages WHERE id=:id", id=gone)
    secret = st.create_room("#secret", "bob", 60, 0, private_for=7).id
    say(st, secret, "secret migration plan", name="bob")
    old = st.create_room("#old", "alice", 60, 0).id
    ids["closed"] = say(st, old, "migration in a closed room")
    st.rename_room(old, f"#old~closed-{old}", expect="#old")
    hidden = st.create_room("#hidden", "bob", 60, 0, private_for=7).id
    say(st, hidden, "closed private migration", name="bob")
    st.rename_room(hidden, f"#hidden~closed-{hidden}", expect="#hidden")
    service = RoomService(
        st, Hub(), Config(human_name="alice"), BrokerInfo(port=7419, test_mode=True), st.clock
    )
    return SimpleNamespace(store=st, service=service), ids


def hit(key: str, *words: str) -> tuple[str, str, list[str]]:
    """A hit whose snippet is its whole line (every line here is shorter than a snippet)."""
    return key, (CORPUS | {"closed": "migration in a closed room"})[key], list(words)


NEEDLE = "…w30 w31 w32 w33 w34 w35 w36 w37 w38 w39 the needle sits here. z0 z1 z2 z3 z4 z5 z6 z7 z8 z9…"

# what the owner (person 0) finds for each query, newest first: the line's key, the snippet's text and the
# words it marks. The same table on both engines is the same answer from both.
CASES: list[tuple[str, list[tuple[str, str, list[str]]]]] = [
    ("migration", [hit("closed", "migration"), hit("resume", "migration"), hit("plan", "migration")]),
    ("migr", [hit("closed", "migration"), hit("resume", "migration"), hit("plan", "migration")]),
    ("igration", []),
    ('"schema 49"', [hit("resume", "schema-49")]),
    ('"49 schema"', []),
    ("cafe", [hit("plan", "Café")]),
    ("CAFÉ", [hit("plan", "Café")]),
    ("resume", [hit("resume", "RÉSUMÉ")]),
    ("naive uber", [hit("unicode", "naïve", "über")]),
    ("straße", [hit("unicode", "straße")]),
    ("strasse", []),
    ("東京", [hit("unicode", "東京")]),
    ("unicode", [hit("unicode", "Ünïcödé")]),
    ("example", [hit("mail", "example"), hit("resume", "example")]),
    ("deploy_now", [hit("mail", "deploy", "now", "deploy", "now")]),
    ("e-mail", [hit("mail", "e", "mail")]),
    ('"deploy now"', [hit("mail", "deploy_now", "deploy now")]),
    ("🚀", []),
    ("ghost", []),
    ("secret", []),
    ("private", []),
    ("plan", [hit("plan", "Plan")]),
    ("needle", [("long", NEEDLE, ["needle"])]),
    ("rollback OR café", []),
    ('"rollback path', [hit("plan", "ROLLBACK", "path")]),
    ("NEAR(plan migration)", []),
    ("-plan", [hit("plan", "Plan")]),
    ("plan: migration", [hit("plan", "Plan", "migration")]),
]


@pytest.mark.parametrize(("q", "want"), CASES, ids=[q for q, _ in CASES])
def test_the_same_corpus_gives_the_same_hits_and_snippets_on_both_engines(
    st: Store, q: str, want: list[tuple[str, str, list[str]]]
) -> None:
    """The same lines, order, snippets and marks on SQLite and Postgres, through the route's own function
    (``broker.search.run``, so the rooms are §44's): quoting and phrases, a prefix and not a substring,
    punctuation (a URL, an e-mail address, an underscore and a dash split words as FTS5 splits them),
    accents and case folded, other scripts, an emoji alone, operators as words, a deleted line, a notice,
    a closed room (found) and private rooms of someone else's, open and closed (never found or counted).
    Fails if Postgres tokenized, matched or cut a snippet differently from FTS5."""
    state, ids = world(st)
    keys = {v: k for k, v in ids.items()}
    got = broker_search.run(state, 0, q=q)
    out = [(keys.get(h["id"], str(h["id"])), h["snippet"]["text"], marked(h["snippet"])) for h in got["hits"]]
    assert out == want
    assert got["total"] == len(want) and got["capped"] is False


def marked(snippet: dict[str, Any]) -> list[str]:
    """The words a snippet marks: its ranges count UTF-16 units, as the page's JavaScript does."""
    units = snippet["text"].encode("utf-16-le")
    return [units[2 * a : 2 * b].decode("utf-16-le") for a, b in snippet["marks"]]


def test_nothing_a_person_types_makes_either_engine_raise(st: Store) -> None:
    """Every hostile query of the query builder's tests, run through the store: FTS5 reads it, and
    Postgres casts it to a ``tsquery`` and matches it, and neither raises. Fails if a lexeme's quoting
    let a character through as tsquery syntax."""
    from test_search_query import HOSTILE

    r = st.create_room("#build", "alice", 60, 0).id
    say(st, r, "near or and not a b text col x café 😀a it's")
    for q in HOSTILE:
        st.search([r], search.match_query(q) or "", nonce=NONCE, count=True)


def test_a_long_line_is_indexed_whole_on_both_engines(st: Store) -> None:
    """A line of 4,000 characters (the default cap) with a word repeated 300 times and a phrase at its end
    is found by that phrase, and its snippet is the end's. Fails if Postgres dropped the line or its cast
    raised (a tsvector over Postgres's limits)."""
    r = st.create_room("#build", "alice", 60, 0).id
    line = ("echo " * 300 + "filler " * 300)[:3980] + " final phrase"
    m = say(st, r, line)
    got = st.search([r], search.match_query('"final phrase"') or "", nonce=NONCE)
    assert [h["id"] for h in got["hits"]] == [m]
    text_, marks = search.parse_snippet(got["hits"][0]["snippet"], NONCE)
    assert text_.endswith("final phrase") and len(marks) == 1
    assert find(st, [r], '"echo echo"') == [m]


@pytest.mark.postgres
def test_lines_already_there_when_schema_66_runs_are_found_on_postgres(postgres_engine: Any) -> None:
    """A Postgres database at schema 65 with chat lines and a notice in it, moved to 66: the revision
    marks the chat lines, and the first search writes their words and finds them (the notice is not
    held). Fails if the revision made an empty index, which would hide every older line."""
    from alembic import command

    from switchboard import schema_revisions

    with postgres_engine.connect() as c, c.begin():
        command.upgrade(schema_revisions.config(c), schema_revisions.BASELINE)
        c.execute(
            text(
                "INSERT INTO rooms(id, name, created_at, created_by, budget_per_hour, budget_remaining,"
                " budget_window_start, hop_limit) VALUES(1, '#build', 1, 'alice', 0, 0, 0, 20)"
            )
        )
        for i, (kind, words) in enumerate(
            (("chat", "older line"), ("notice", "older notice"), ("chat", "older again"))
        ):
            c.execute(
                text(
                    "INSERT INTO messages(id, room_id, ts, sender_name, sender_kind, via, kind, text,"
                    " mentions) VALUES(:id, 1, 1, 'alice', 'human', 'web', :kind, :text, '[]')"
                ),
                {"id": i + 1, "kind": kind, "text": words},
            )
    assert schema_revisions.upgrade_postgres(postgres_engine) == db.SCHEMA_VERSION
    sql_ = store_engine.PostgresStatements(postgres_engine)
    try:
        st = Store.on_postgres(sql_, FakeClock())
        assert st.sql.one(text("SELECT COUNT(*) FROM messages_search WHERE words IS NULL"))[0] == 2
        assert find(st, [1], "older") == [3, 1]
        assert st.sql.one(text("SELECT COUNT(*) FROM messages_search WHERE words IS NULL"))[0] == 0
    finally:
        sql_.close()
