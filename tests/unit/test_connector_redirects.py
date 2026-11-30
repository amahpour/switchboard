"""The admin's https sign-in addresses (#1055, DESIGN.md §49.10): parsed strictly, compared exactly, empty by
default, and counted only while cloud agents are on (§49.16)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import FakeClock

from switchboard import db
from switchboard.broker import cloud_agents, connector_redirects
from switchboard.store import Store

CALLBACK = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture
def store(tmp_home: Path, clock: FakeClock) -> Iterator[Store]:
    con = db.open_db(tmp_home / "switchboard.db")
    try:
        yield Store(con, clock)
    finally:
        con.close()


def test_an_address_is_compared_by_its_parts_never_as_a_prefix() -> None:
    """A plain https address parses to its host, port (443 when none is written) and path; anything with user
    info, a query, a fragment, http, no dot in the host or no path doesn't parse. Fails if a near miss parses
    to the same parts as the allowed address."""
    assert connector_redirects.parse(CALLBACK) == ("claude.ai", 443, "/api/mcp/auth_callback")
    assert connector_redirects.parse(
        "https://claude.ai:443/api/mcp/auth_callback"
    ) == connector_redirects.parse(CALLBACK)
    assert connector_redirects.parse("https://Claude.AI/api/mcp/auth_callback") == connector_redirects.parse(
        CALLBACK
    )
    for other in (
        "https://claude.ai/api/mcp/auth_callback/",
        "https://claude.ai/api/mcp/Auth_callback",
        "https://claude.ai:8443/api/mcp/auth_callback",
        "https://claude.ai.example.com/api/mcp/auth_callback",
        "https://claude.ai/api/mcp/auth%5Fcallback",
    ):
        got = connector_redirects.parse(other)
        assert got is not None and got != connector_redirects.parse(CALLBACK), other
    for bad in (
        "http://claude.ai/api/mcp/auth_callback",
        "https://u@claude.ai/api/mcp/auth_callback",
        "https://claude.ai/api/mcp/auth_callback?",
        "https://claude.ai/api/mcp/auth_callback#",
        "https://claude.ai",
        "https://localhost/cb",
        "https://claude.ai:/cb",
        "https://claude.ai:0/cb",
        "https://[::1]/cb",
        "https://8.8.8.8/cb",
        "https://claude.123/cb",
        "https://claude.ai/a b",
        "https://claude.ai\\@evil.example/cb",
        "https://claude.ai/" + "a" * 200,
        "",
        None,
        42,
    ):
        assert connector_redirects.parse(bad) is None, bad
    assert connector_redirects.host_of(CALLBACK) == "claude.ai"
    assert connector_redirects.host_of("https://chat.example.com:8443/cb") == "chat.example.com:8443"


def test_the_list_is_empty_by_default_and_counts_only_while_cloud_agents_are_on(store: Store) -> None:
    """Nothing is allowed on a new home; a saved address is allowed only while the switch says exactly ``on``;
    a stored row that no longer parses is left out. Fails if the list defaults to anything, if a missing or
    unknown switch value reads as on, or if a bad row on disk is trusted."""
    assert connector_redirects.load(store) == [] and connector_redirects.allowed(store) == []
    assert not connector_redirects.matches(store, CALLBACK)
    assert connector_redirects.save(store, [CALLBACK]) == [CALLBACK]
    assert connector_redirects.allowed(store) == []  # the switch is missing: off
    for value in ("yes", "ON", "1", "true", ""):
        store.setting_set(cloud_agents.KEY, value)
        assert not connector_redirects.matches(store, CALLBACK), value
    store.setting_set(cloud_agents.KEY, cloud_agents.ON)
    assert connector_redirects.matches(store, CALLBACK)
    assert connector_redirects.matches(store, "https://claude.ai:443/api/mcp/auth_callback")
    assert not connector_redirects.matches(store, CALLBACK + "/")
    assert not connector_redirects.matches(store, "https://claude.com/api/mcp/auth_callback")
    store.setting_set(connector_redirects.PREFIX + "1", "http://claude.com/api/mcp/auth_callback")
    assert connector_redirects.load(store) == [CALLBACK]


def test_saving_checks_every_address_and_keeps_all_or_nothing(store: Store) -> None:
    """A list is at most five plain https addresses, no two the same after parsing; a bad one saves nothing.
    The suggestions are Claude's two callbacks and are not saved by being suggested. Fails if a bad list
    replaces a good one, or if a suggestion is stored."""
    assert connector_redirects.SUGGESTED == (CALLBACK, "https://claude.com/api/mcp/auth_callback")
    assert connector_redirects.load(store) == []
    connector_redirects.save(store, [CALLBACK])
    for bad in (
        "x",
        [CALLBACK, "https://claude.ai:443/api/mcp/auth_callback"],
        [f"https://a{n}.example.com/cb" for n in range(6)],
        ["https://claude.ai/cb?x=1"],
        [None],
    ):
        with pytest.raises(connector_redirects.RedirectError):
            connector_redirects.save(store, bad)
        assert connector_redirects.load(store) == [CALLBACK]
    assert connector_redirects.save(store, []) == [] and connector_redirects.load(store) == []
