"""The store's people and sign-in on each engine (DESIGN.md §4.1, §31, §32, #1026): people, their names,
emails and passwords, passkeys, web sessions, the owner's claim and reset, and preferences. On SQLite
always; on Postgres too when ``SWITCHBOARD_TEST_POSTGRES_URL`` is set (CI's postgres-suite job).

What these catch: a statement ported to one engine's SQL only (a ``?``, ``IS ?``, ``lastrowid``, an
``INSERT OR``), a name that compares with case on Postgres where SQLite's NOCASE ignores it, and a write
of a method that lands outside its transaction."""

from __future__ import annotations

import pytest
from conftest import FakeClock
from sqlalchemy import text

from switchboard import store_engine
from switchboard.store import Conflict, Store

pytestmark = pytest.mark.postgres

H1, H2 = b"\x01" * 16, b"\x02" * 16
DAY = 86400.0


def add_token(store: Store, person_id: int | None, device: str) -> int:
    """A live agent token for ``person_id`` (agent tokens are part 4 of #1018: written here directly)."""
    return int(
        store.sql.all(
            text(
                "INSERT INTO agent_tokens(person_id, device, token_hash, created_at)"
                " VALUES(:person, :device, :hash, 0) RETURNING id"
            ),
            {"person": person_id, "device": device, "hash": device[0] * 64},
        )[0][0]
    )


def test_a_person_is_added_named_in_any_case_and_renamed(store_on: Store, clock: FakeClock) -> None:
    """A person comes back by id, by handle and by name in any case (NOCASE on SQLite, the nocase
    collation on Postgres), in the order they were added; a taken name is refused when adding and when
    renaming. Fails if Postgres compares names with case, or the insert's id isn't the row's."""
    bob = store_on.person_add("Bob", H1, "otp-hash", DAY, email="bob@example.com", first_name="Bob")
    clock.advance(1)
    carol = store_on.person_add("carol", H2, "otp-2", DAY)
    assert bob.id != carol.id
    assert store_on.person(bob.id) == bob and store_on.person_by_handle(H1) == bob
    named = store_on.person_named("BOB")
    assert named is not None and named.id == bob.id
    assert [p.name for p in store_on.people()] == ["Bob", "carol"]
    assert store_on.person(bob.id).must_reset and store_on.person(bob.id).password_hash == "otp-hash"
    with pytest.raises(ValueError, match="taken"):
        store_on.person_add("bob", b"\x03" * 16, "x", DAY)
    with pytest.raises(ValueError, match="taken"):
        store_on.person_rename(carol.id, "BOB")
    store_on.person_rename(bob.id, "Robert")
    assert store_on.person_named("robert").id == bob.id and store_on.person_named("bob") is None
    store_on.set_names(bob.id, "Rob", None)
    assert (store_on.person(bob.id).first_name, store_on.person(bob.id).last_name) == ("Rob", None)


def test_emails_are_one_each_and_the_owners_is_apart(store_on: Store) -> None:
    """One active person per email, the owner's (a meta row) included; a person may set their own again,
    and clearing frees it. Fails if the "anyone but this one" test (once ``id IS NOT ?``) lets someone
    take another's email, or refuses a person their own."""
    bob = store_on.person_add("bob", H1, "h", DAY, email="bob@example.com")
    carol = store_on.person_add("carol", H2, "h", DAY)
    with pytest.raises(Conflict):
        store_on.set_email(carol.id, "bob@example.com")
    with pytest.raises(Conflict):
        store_on.set_email(None, "bob@example.com")  # the owner can't take a person's
    store_on.set_email(bob.id, "bob@example.com")  # their own, again
    store_on.set_email(None, "owner@example.com")
    assert store_on.owner_email() == "owner@example.com"
    with pytest.raises(Conflict):
        store_on.set_email(carol.id, "owner@example.com")
    with pytest.raises(Conflict):
        store_on.person_add("dave", b"\x04" * 16, "h", DAY, email="owner@example.com")
    store_on.set_email(None, "owner2@example.com")  # the owner's own row is replaced, not added
    assert store_on.owner_email() == "owner2@example.com"
    store_on.set_email(bob.id, None)
    store_on.set_email(carol.id, "bob@example.com")
    assert store_on.person_by_email("bob@example.com").id == carol.id
    store_on.set_email(None, None)
    assert store_on.owner_email() is None


def test_passwords_one_time_and_admin(store_on: Store, clock: FakeClock) -> None:
    """The one-time password's life: a reset by the owner ends the person's sessions, choosing a password
    retires it, a Google sign-in retires only a one-time one; admin is set and cleared. A person who isn't
    there is refused each time. Fails if a write touches a removed person or a session survives a reset."""
    bob = store_on.person_add("bob", H1, "otp", DAY)
    store_on.web_session_create("s1", DAY, via="password", person_id=bob.id)
    store_on.web_session_create("owner", DAY, via="passkey:mac")
    assert store_on.person_one_time_password(bob.id, "otp2", DAY) == ["s1"]
    assert store_on.web_sessions_of(None) == ["owner"] and store_on.web_sessions_of(bob.id) == []
    got = store_on.person(bob.id)
    assert (got.password_hash, got.must_reset, got.password_expires_at) == ("otp2", True, clock.now() + DAY)
    store_on.retire_one_time(bob.id)
    assert store_on.person(bob.id).password_hash is None and not store_on.person(bob.id).must_reset
    assert store_on.person_set_password(bob.id, "chosen")
    store_on.retire_one_time(bob.id)  # not a one-time password: kept
    assert store_on.person(bob.id).password_hash == "chosen"
    assert store_on.person_set_admin(bob.id, True) and store_on.person(bob.id).admin
    assert store_on.person_set_admin(bob.id, False) and not store_on.person(bob.id).admin
    assert not store_on.person_set_admin(999, True)
    assert not store_on.person_set_password(999, "x")
    assert store_on.person_one_time_password(999, "x", DAY) is None


def test_removing_a_person_takes_their_sign_ins_and_tokens_at_once(store_on: Store, clock: FakeClock) -> None:
    """One transaction: the row is kept (their messages keep their name) and loses its password, email
    and admin; their passkeys go, their agent tokens are revoked and their MCP sessions forgotten, and
    their web sessions end. Nobody else's are touched. Fails if any of it is left behind."""
    bob = store_on.person_add("bob", H1, "otp", DAY, email="bob@example.com")
    store_on.person_set_admin(bob.id, True)
    store_on.passkey_add(b"bob-key", b"pk", "phone", None, person_id=bob.id)
    store_on.passkey_add(b"owner-key", b"pk", "mac", None)
    store_on.web_session_create("bob-s", DAY, person_id=bob.id)
    store_on.web_session_create("owner-s", DAY)
    bob_token, owner_token = add_token(store_on, bob.id, "bobs-laptop"), add_token(store_on, None, "desk")
    for tid, sid in ((bob_token, "b" * 64), (owner_token, "o" * 64)):
        store_on.sql.run(
            text(
                "INSERT INTO mcp_sessions(token_id, sid_hash, client_name, client_version, protocol,"
                " opened_at) VALUES(:t, :s, 'claude-code', '2', '2025-06-18', 0)"
            ),
            {"t": tid, "s": sid},
        )
    clock.advance(5)
    assert store_on.person_remove(bob.id) == ["bob-s"]
    assert store_on.person_remove(bob.id) is None  # already removed
    gone = store_on.person(bob.id)
    assert gone is not None and gone.removed_at == clock.now() and gone.password_hash is None
    assert gone.email is None and not gone.admin
    assert store_on.people() == [] and store_on.person_named("bob") is None
    assert [k.credential_id for k in store_on.passkeys()] == [b"owner-key"]
    assert store_on.web_sessions_of(None) == ["owner-s"]
    revoked = store_on.sql.all(text("SELECT id, revoked_at FROM agent_tokens ORDER BY id"))
    assert [tuple(r) for r in revoked] == [(bob_token, clock.now()), (owner_token, None)]
    left = store_on.sql.all(text("SELECT token_id FROM mcp_sessions"))
    assert [r[0] for r in left] == [owner_token]


def test_passkeys_add_read_use_and_refuse_a_second_of_one_id(store_on: Store, clock: FakeClock) -> None:
    """A passkey reads back by its id (bytes on both engines), the owner's and a person's apart, in the
    order they were added; a sign-in records the counter and the time. A credential id used twice is one
    of ``INTEGRITY_ERRORS`` on either engine, and the store goes on working after it. Fails if a BLOB
    comes back as another type, or Postgres's failed insert leaves its transaction broken."""
    bob = store_on.person_add("bob", H1, "h", DAY)
    mac = store_on.passkey_add(b"\x00cred-1", b"public", "mac", "aaguid-1", sign_count=3)
    clock.advance(1)
    phone = store_on.passkey_add(b"cred-2", b"public2", "phone", None, person_id=bob.id)
    assert mac.credential_id == b"\x00cred-1" and mac.public_key == b"public" and mac.sign_count == 3
    assert store_on.passkey(b"cred-2") == phone and store_on.passkey(b"nope") is None
    assert [k.name for k in store_on.passkeys()] == ["mac", "phone"] and store_on.passkey_count() == 2
    assert store_on.passkeys_of(None) == [mac] and store_on.passkeys_of(bob.id) == [phone]
    clock.advance(1)
    assert store_on.passkey_used(b"cred-2", 9) and not store_on.passkey_used(b"nope", 1)
    used = store_on.passkey(b"cred-2")
    assert (used.sign_count, used.last_used_at) == (9, clock.now())
    with pytest.raises(store_engine.INTEGRITY_ERRORS):
        store_on.passkey_add(b"cred-2", b"other", "again", None)
    assert store_on.passkey_count() == 2
    with pytest.raises(ValueError):
        store_on.passkey_add(b"", b"pk", "x", None)


def test_web_sessions_by_person_and_without_sliding(store_on: Store, clock: FakeClock) -> None:
    """Whose a session is and how it was made; ``web_session_active`` never slides the expiry, and signing
    one person out leaves the others. Fails if the owner's sessions (no person) and a person's mix."""
    bob = store_on.person_add("bob", H1, "h", DAY)
    store_on.web_session_create("o1", 100, via="claim")
    store_on.web_session_create("o2", 100, via="login-link")
    store_on.web_session_create("b1", 100, via="password", person_id=bob.id)
    assert store_on.web_session_person("b1") == bob.id and store_on.web_session_person("o1") is None
    assert store_on.web_session_person("nope") is None
    assert (store_on.web_session_via("o2"), store_on.web_session_via("nope")) == ("login-link", None)
    clock.advance(99)
    assert store_on.web_session_active("o1")
    clock.advance(1)
    assert not store_on.web_session_active("o1")  # it didn't slide
    store_on.web_session_create("o3", 100)
    assert sorted(store_on.web_session_delete_person(None)) == ["o1", "o2", "o3"]
    assert store_on.web_session_count() == 1 and store_on.web_sessions_of(bob.id) == ["b1"]


def test_the_owner_is_claimed_once_and_reset_by_one_value_once(store_on: Store, clock: FakeClock) -> None:
    """A claim records the owner's handle and when; the reset (§31.5) deletes every passkey and session,
    removes everyone else, clears the owner's rows and records the value it acted on, in one transaction.
    Fails if a part of the reset is missed or lands outside its transaction."""
    assert store_on.owner_handle() is None and store_on.owner_claimed_at() is None
    with pytest.raises(ValueError):
        store_on.claim_owner(b"short")
    clock.advance(7)
    store_on.claim_owner(H1)
    assert (store_on.owner_handle(), store_on.owner_claimed_at()) == (H1, clock.now())
    store_on.set_owner_password("owner-hash")
    store_on.set_owner_name("Alice A")
    store_on.set_names(None, "Alice", "Anders")
    store_on.set_email(None, "alice@example.com")
    assert store_on.owner_password_hash() == "owner-hash" and store_on.owner_name() == "Alice A"
    assert store_on.owner_names() == ("Alice", "Anders")
    bob = store_on.person_add("bob", H2, "h", DAY, email="bob@example.com")
    store_on.passkey_add(b"k1", b"pk", "mac", None)
    store_on.web_session_create("s", DAY)
    assert store_on.reset_owner("applied-hash") == {"passkeys": 1, "sessions": 1, "people": 1}
    assert store_on.reset_owner_applied() == "applied-hash"
    assert store_on.owner_handle() is None and store_on.owner_password_hash() is None
    assert store_on.owner_email() is None and store_on.owner_names() == (None, None)
    assert store_on.owner_name() is None
    assert store_on.person(bob.id).removed_at == clock.now() and store_on.person(bob.id).email is None
    store_on.set_owner_password(None)
    assert store_on.owner_password_hash() is None


def test_preferences_default_save_and_update_in_place(store_on: Store) -> None:
    """Nothing saved reads the defaults; a change keeps the fields it doesn't name (the upsert on both
    engines), the owner (None) is row 0 apart from a person's, and a budget can be cleared back to None.
    Fails if a second save adds a row or loses a field."""
    assert store_on.preferences(None) == {
        "theme": "system",
        "text_size": "default",
        "room_rules": "",
        "budget_per_hour": None,
        "hop_limit": None,
        "read_aloud": True,
    }
    store_on.set_preferences(None, {"theme": "dark", "budget_per_hour": 30})
    got = store_on.set_preferences(None, {"text_size": "large", "hop_limit": 0, "read_aloud": False})
    assert got == {
        "theme": "dark",
        "text_size": "large",
        "room_rules": "",
        "budget_per_hour": 30,
        "hop_limit": 0,
        "read_aloud": False,
    }
    assert store_on.set_preferences(None, {"budget_per_hour": None})["budget_per_hour"] is None
    store_on.set_preferences(5, {"room_rules": "be brief"})
    assert (
        store_on.preferences(5)["room_rules"] == "be brief" and store_on.preferences(None)["room_rules"] == ""
    )
    assert store_on.sql.all(text("SELECT COUNT(*) FROM preferences"))[0][0] == 2
    with pytest.raises(ValueError):
        store_on.set_preferences(None, {"theme": "neon"})
    with pytest.raises(ValueError):
        store_on.set_preferences(None, {"read_aloud": 0})


def test_agent_names_held_and_reserved(store_on: Store, clock: FakeClock) -> None:
    """The names agents hold in any room, once each and in order; a name is reserved while held and
    for the reuse window after it is left, in any case. Fails if Postgres's names compare with case."""
    from test_store import add_agent

    r1 = store_on.create_room("#a", "alice", 60, 0)
    r2 = store_on.create_room("#b", "alice", 60, 0)
    add_agent(store_on, r1.id, "codex-1")
    add_agent(store_on, r2.id, "codex-1", harness="codex")
    _, gone = add_agent(store_on, r2.id, "claude-1")
    store_on.sql.run(text("UPDATE memberships SET left_at=10 WHERE id=:id"), {"id": gone})
    assert store_on.active_agent_names() == ["codex-1"]
    assert store_on.agent_name_reserved("CODEX-1", since=0)
    assert store_on.agent_name_reserved("claude-1", since=10)
    assert not store_on.agent_name_reserved("claude-1", since=11)
