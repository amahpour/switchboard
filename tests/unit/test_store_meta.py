"""The store's ``meta`` rows on each engine (DESIGN.md §4.1, #1024): the first area ported to Postgres.
On SQLite always; on Postgres too when ``SWITCHBOARD_TEST_POSTGRES_URL`` is set (CI's postgres-suite job)."""

from __future__ import annotations

import pytest

from switchboard.store import Store

pytestmark = pytest.mark.postgres


def test_meta_set_get_overwrite_and_delete(store_on: Store) -> None:
    """A key reads back what was set, a second set replaces it (the upsert both engines share), and
    a delete leaves nothing; a missing key is None. Fails if the ported statements differ by engine."""
    assert store_on.meta_get("passkey_rp_id") is None
    store_on.meta_set("passkey_rp_id", "switchboard.localhost")
    assert store_on.meta_get("passkey_rp_id") == "switchboard.localhost"
    store_on.meta_set("passkey_rp_id", "sb.example.com")
    assert store_on.meta_get("passkey_rp_id") == "sb.example.com"
    store_on.meta_set("other", "1")
    store_on.meta_delete("passkey_rp_id")
    store_on.meta_delete("never-set")
    assert store_on.meta_get("passkey_rp_id") is None
    assert store_on.meta_get("other") == "1"


def test_meta_writes_in_one_transaction_roll_back_together(store_on: Store) -> None:
    """``Store.sql.tx`` is one transaction on either engine: writes inside it are seen inside it, and
    an exception takes all of them back. Fails if a statement committed on its own inside it."""
    store_on.meta_set("kept", "1")
    with pytest.raises(RuntimeError):
        with store_on.sql.tx():
            store_on.meta_set("kept", "2")
            store_on.meta_set("new", "1")
            assert store_on.meta_get("kept") == "2"
            raise RuntimeError
    assert (store_on.meta_get("kept"), store_on.meta_get("new")) == ("1", None)
    with store_on.sql.tx():
        store_on.meta_set("new", "1")
        with store_on.sql.tx():  # a nested one joins
            store_on.meta_set("kept", "3")
    assert (store_on.meta_get("kept"), store_on.meta_get("new")) == ("3", "1")


def test_a_sqlite_only_call_fails_by_name_on_postgres(store_on: Store) -> None:
    """On Postgres a call that is SQLite's alone (SQLITE_ONLY) refuses with the issue's number if anything
    reaches it past its guard; on SQLite it works."""
    if store_on.sql.backend == "sqlite":
        assert store_on._ping_sqlite() is None
        return
    with pytest.raises(NotImplementedError, match=r"#1030"):
        store_on._ping_sqlite()  # SQLite's own health probe; ``ping`` reads Postgres itself (#1030)
