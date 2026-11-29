"""A person's webhook (§62.4), the broker's settings and the report's count of Codex holds in the store, on
each engine (DESIGN.md §4.1, #1027): SQLite always, Postgres when ``SWITCHBOARD_TEST_POSTGRES_URL`` is set.

What these catch: a statement built per call that only one engine accepts (``webhook_set``'s UPDATE and
INSERT of the fields a save changes), a NULL bind Postgres can't type, a lane's generation not guarding
what an old post writes, and a prefix read as a LIKE."""

from __future__ import annotations

import pytest
from conftest import FakeClock

from switchboard.store import Store

pytestmark = pytest.mark.postgres

URL, URL2, URL3 = "https://example.com/a", "https://example.com/b", "https://example.com/c"
QUIET = {"from": "22:00", "to": "07:00", "tz": "Europe/Paris", "always": ["question", "approval"]}


def test_a_webhook_is_made_by_its_url_and_changed_field_by_field(store_on: Store) -> None:
    """Only a save with ``url`` makes the row; each field changes alone; a second address takes the given
    delay, else the one there, else the default; removing it clears both; quiet hours are kept sorted; a
    delay with no second address is ``no_second``. Fails if a partial save makes a row, or the COALESCE of
    a missing delay can't be typed on Postgres."""
    assert store_on.webhook_set(0, {"wait_s": 120}, second_default_s=600.0) == "none"
    assert store_on.webhook_get(0) is None
    assert (
        store_on.webhook_set(0, {"url": URL, "wait_s": 120, "quiet": QUIET}, second_default_s=600.0) == "ok"
    )
    row = store_on.webhook_get(0)
    assert row is not None
    assert (row["url"], row["wait_s"], row["second_url"], row["first_gen"]) == (URL, 120, None, 0)
    assert (row["quiet_from"], row["quiet_tz"], row["quiet_always"]) == (
        "22:00",
        "Europe/Paris",
        "approval,question",
    )
    assert store_on.webhook_set(0, {"second_after_s": 900}, second_default_s=600.0) == "no_second"
    assert store_on.webhook_set(0, {"second_url": URL2}, second_default_s=600.0) == "ok"
    row = store_on.webhook_get(0)
    assert row is not None and (row["second_url"], row["second_after_s"], row["second_gen"]) == (URL2, 600, 1)
    assert store_on.webhook_set(0, {"second_after_s": 900}, second_default_s=600.0) == "ok"
    assert store_on.webhook_set(0, {"second_url": URL3}, second_default_s=600.0) == "ok"  # keeps 900
    row = store_on.webhook_get(0)
    assert row is not None and (row["second_url"], row["second_after_s"]) == (URL3, 900)
    assert (
        store_on.webhook_set(0, {"second_url": URL2, "second_after_s": 1200}, second_default_s=600.0) == "ok"
    )
    assert store_on.webhook_get(0)["second_after_s"] == 1200  # type: ignore[index]
    assert store_on.webhook_set(0, {"second_url": None, "quiet": None}, second_default_s=600.0) == "ok"
    row = store_on.webhook_get(0)
    assert row is not None and (row["second_url"], row["second_after_s"], row["quiet_from"]) == (
        None,
        None,
        None,
    )
    assert store_on.webhook_set(0, {"url": URL2}, second_default_s=600.0) == "ok"
    assert store_on.webhook_get(0)["first_gen"] == 1  # type: ignore[index]
    assert store_on.webhook_set(0, {}, second_default_s=600.0) == "ok"


def test_a_new_webhook_with_a_second_address_and_a_gone_person(store_on: Store) -> None:
    """A first save may carry the second address (with its delay, or the default) and quiet hours; a person
    removed meanwhile gets nothing written; the list of people and ids is every row. Fails if the INSERT of
    the fields given misses one, or a removed person keeps a webhook."""
    bob = store_on.person_add("bob", b"\x01" * 16, "otp", 3600.0).id
    carol = store_on.person_add("carol", b"\x02" * 16, "otp", 3600.0).id
    changes = {"url": URL, "second_url": URL2, "second_after_s": None, "quiet": QUIET}
    assert store_on.webhook_set(bob, changes, second_default_s=600.0) == "ok"
    row = store_on.webhook_get(bob)
    assert row is not None and (row["second_url"], row["second_after_s"], row["quiet_to"]) == (
        URL2,
        600,
        "07:00",
    )
    assert store_on.person_remove(carol) is not None
    assert store_on.webhook_set(carol, {"url": URL}, second_default_s=600.0) == "gone"
    assert store_on.webhook_set(0, {"url": URL3}, second_default_s=600.0) == "ok"
    assert store_on.webhook_people() == [0, bob]
    assert store_on.webhook_ids() == {store_on.webhook_get(0)["id"], row["id"]}  # type: ignore[index]


def test_a_lanes_status_and_sent_keys_are_kept_only_for_its_address(store_on: Store) -> None:
    """A post's status and the sent keys land only while the lane's address is the one it was sent to (its
    generation); the sent keys become exactly what is kept, and a key too long for the column isn't; removing
    the webhook takes its keys. Fails if a post to a replaced address writes over the new one's status."""
    store_on.webhook_set(0, {"url": URL, "second_url": URL2}, second_default_s=600.0)
    w = store_on.webhook_get(0)
    assert w is not None
    wid, gen = w["id"], w["first_gen"]
    store_on.webhook_status_set(wid, "first", gen, 10.0, False, "timed out")
    row = store_on.webhook_get(0)
    assert row is not None and (row["first_at"], row["first_ok"], row["first_error"]) == (
        10.0,
        0,
        "timed out",
    )
    store_on.webhook_status_set(wid, "first", gen, 11.0, True, "ignored")
    row = store_on.webhook_get(0)
    assert row is not None and (row["first_ok"], row["first_error"]) == (1, None)
    store_on.webhook_keep_sent(wid, "first", gen, ["b", "a", "x" * 1001], 12.0)
    store_on.webhook_keep_sent(wid, "second", w["second_gen"], ["s"], 12.0)
    assert store_on.webhook_sent_keys(wid, "first") == ["a", "b"]
    store_on.webhook_keep_sent(wid, "first", gen, ["b", "c"], 13.0)
    assert store_on.webhook_sent_keys(wid, "first") == ["b", "c"]
    store_on.webhook_set(0, {"url": URL3}, second_default_s=600.0)  # a new address: a new generation
    store_on.webhook_status_set(wid, "first", gen, 14.0, False, "late")
    store_on.webhook_keep_sent(wid, "first", gen, ["z"], 14.0)
    row = store_on.webhook_get(0)
    assert row is not None and row["first_at"] is None
    assert store_on.webhook_sent_keys(wid, "first") == ["b", "c"]
    with pytest.raises(ValueError):
        store_on.webhook_status_set(wid, "third", gen, 15.0, True, None)
    store_on.webhook_remove(0)
    assert store_on.webhook_get(0) is None and store_on.webhook_sent_keys(wid, "second") == []


def test_settings_are_set_read_and_replaced_by_a_literal_prefix(store_on: Store) -> None:
    """A setting is set, replaced and deleted; a prefix is a literal one (``_`` and ``%`` match only
    themselves, as a LIKE's wouldn't); replacing a prefix makes it exactly the values given and leaves the
    rest. Fails if a prefix is read as a pattern or a replace leaves an old row."""
    store_on.setting_set("ref_link.1", "a")
    store_on.setting_set("ref_link.1", "b")
    store_on.setting_set("refXlink.2", "c")
    store_on.setting_set("ref_link%3", "d")
    store_on.setting_set("other", "e")
    assert store_on.setting_get("ref_link.1") == "b" and store_on.setting_get("nope") is None
    assert store_on.settings_with_prefix("ref_link.") == [("ref_link.1", "b")]
    store_on.settings_replace_prefix("ref_link.", {"ref_link.5": "x", "ref_link.6": "y"})
    assert store_on.settings_with_prefix("ref_link") == [
        ("ref_link%3", "d"),
        ("ref_link.5", "x"),
        ("ref_link.6", "y"),
    ]
    store_on.setting_delete("other")
    assert store_on.setting_get("other") is None and store_on.setting_get("refXlink.2") == "c"


def test_the_report_counts_codex_holds_in_its_window(store_on: Store, clock: FakeClock) -> None:
    """Codex holds name no room, so the report counts them by time alone, both ends inclusive. Fails if a
    hold outside the window, or another kind of event, counts."""
    for t in (100.0, 200.0, 300.0):
        clock.t = t
        store_on.add_event("codex_hold")
    store_on.add_event("pass")
    assert store_on.report_codex_hold_count(100.0, 200.0) == 2
    assert store_on.report_codex_hold_count(301.0, 400.0) == 0
