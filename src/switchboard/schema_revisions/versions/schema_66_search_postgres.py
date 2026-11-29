"""Search's index on Postgres: schema 66 (DESIGN.md §4.2, §58.7, #1028).

Revision schema_66, after schema_65. On Postgres it makes ``schema.POSTGRES_ONLY``: ``messages_search``, a
row for each searchable line (a chat line of a person, an agent or a call, as SQLite's ``search_source``
view has them) holding its words as a ``tsvector``, with a GIN index; and a trigger on ``messages`` that
adds a line's row on insert, and drops and adds it again when its text or kind changes, with no words yet.
The store writes the words (FTS5's tokens of the text, ``store._SearchScratch``), at once for a line it
adds and before a search for any other (``Store._search_catch_up``); a deleted message takes its row with
it (the foreign key). The lines already there are marked here, and written by the first search.

On SQLite it changes nothing but the version: its index is FTS5's (schema 50), exactly as it was.
``set_version`` must run last: it moves the version an older switchboard checks, so that release refuses
this database (tests/unit/test_schema.py).
"""

from __future__ import annotations

from alembic import op

from switchboard.schema_revisions import set_version

revision = "schema_66"
down_revision = "schema_65"
branch_labels = None
depends_on = None

SEARCHED = "kind = 'chat' AND sender_kind IN ('human', 'agent', 'meeting')"

POSTGRES = (
    "CREATE TABLE messages_search ("
    " id BIGINT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,"
    " words TSVECTOR)",
    "CREATE INDEX messages_search_words ON messages_search USING gin (words)",
    "CREATE INDEX messages_search_pending ON messages_search (id) WHERE words IS NULL",
    # a line's row, with no words: the store writes them (a trigger can't run FTS5's tokenizer)
    "CREATE FUNCTION messages_search_mark() RETURNS trigger LANGUAGE plpgsql AS $$"
    " BEGIN"
    "  IF TG_OP = 'UPDATE' THEN DELETE FROM messages_search WHERE id = OLD.id; END IF;"
    "  IF NEW.kind = 'chat' AND NEW.sender_kind IN ('human', 'agent', 'meeting') THEN"
    "   INSERT INTO messages_search(id) VALUES (NEW.id);"
    "  END IF;"
    "  RETURN NULL;"
    " END $$",
    "CREATE TRIGGER messages_search_ai AFTER INSERT ON messages"
    " FOR EACH ROW EXECUTE FUNCTION messages_search_mark()",
    "CREATE TRIGGER messages_search_au AFTER UPDATE OF text, kind, sender_kind ON messages"
    " FOR EACH ROW EXECUTE FUNCTION messages_search_mark()",
    f"INSERT INTO messages_search(id) SELECT id FROM messages WHERE {SEARCHED}",
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        for stmt in POSTGRES:
            bind.exec_driver_sql(stmt)
    set_version(66)


def downgrade() -> None:
    raise NotImplementedError("a schema is never moved back: restore the backup taken before the upgrade")
