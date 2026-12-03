"""Connector sign-in in a real browser (#1055, DESIGN.md §49.10): the admin's list of https sign-in addresses
in Settings → Agents, where Suggest only fills the field; the consent card of a connector, which names the
site the token goes to; Approve handing the code to that site's callback; the page opening no other host;
and the sign-in listed as a cloud agent's, signed in from the site. A hosted broker of its own with its
admin signed in (``test_oauth_consent_ui.hosted``); the connector is httpx, and its callback is a route the
page's navigation is answered by, so nothing reaches the internet. Marker ``e2e``; any console error, page
error or CSP violation fails."""

from __future__ import annotations

import json
import re
import urllib.parse
from collections.abc import Callable
from typing import Any

import pytest
from conftest import InProcBroker
from playwright.sync_api import BrowserContext, Page, Route, expect
from test_oauth_consent_ui import Agent, checked_now, revoke_all
from test_oauth_consent_ui import hosted as hosted  # noqa: F401  (a fixture)
from test_oauth_consent_ui import ui as ui  # noqa: F401  (a fixture)
from test_web_ui import PHONE, UI, open_settings

from switchboard.broker import cloud_agents, connector_redirects

pytestmark = pytest.mark.e2e

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
AT_THE_SITE = re.compile(re.escape(CALLBACK) + r"\?")


def allow(b: InProcBroker, on: bool, uris: list[str]) -> None:
    b.on_loop(cloud_agents.set_enabled, b.state, on, "admin")
    b.on_loop(connector_redirects.save, b.state.store, uris)


def answer_the_site(ctx: BrowserContext, got: list[str]) -> None:
    """Stand in for the connector's callback: the page's navigation there is answered here and kept."""

    def handle(route: Route) -> None:
        got.append(route.request.url)
        route.fulfill(status=200, content_type="text/html", body="<p>the connector's own page</p>")

    ctx.route("https://claude.ai/**", handle)


def answer_with(redirect: str) -> Callable[[Route], None]:
    """A stand-in for the broker's Approve that answers with ``redirect`` (one argument: Playwright passes a
    handler that takes two the request as well)."""

    def handle(route: Route) -> None:
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"redirect": redirect}))

    return handle


def open_app(ui: UI, hosted: tuple[InProcBroker, str], **options: Any) -> Page:  # noqa: F811
    b, cookie = hosted
    origin = b.state.web_origin.origin
    ctx = ui.context(**options)
    ctx.add_cookies([{"name": "switchboard_session", "value": cookie, "url": origin}])
    page = ctx.new_page()
    page.goto(origin + "/")
    expect(page.locator("#st-conn")).to_have_text("Connected")
    return page


@pytest.mark.parametrize("look", ["light", "dark", "phone"])
def test_the_admin_lists_sign_in_addresses_and_a_suggestion_saves_nothing(
    ui: UI,  # noqa: F811
    hosted: tuple[InProcBroker, str],  # noqa: F811
    look: str,
) -> None:
    """Settings → Agents has Connector sign-in, empty. Suggest Claude's fills the field with Claude's two
    callbacks and says nothing is allowed until Save, and the broker still has none; Save keeps them and says
    whether cloud agents are on; an http address is refused with the reason and nothing changes. On the phone
    the section fits the width. Fails if the list starts with anything, if Suggest saves, or if a bad address
    replaces a good list."""
    b, _ = hosted
    allow(b, False, [])
    options: dict[str, Any] = dict(PHONE) if look == "phone" else {"color_scheme": look}
    page = open_app(ui, hosted, **options)
    if not page.locator("#me-settings").is_visible():  # the phone: Settings is in the rooms drawer
        page.click("#rooms-toggle")
    open_settings(page, "agents")
    field = page.locator("#settings-connector-redirects")
    field.scroll_into_view_if_needed()
    expect(field).to_have_value("")
    expect(page.locator("#settings-connector-suggest")).to_be_enabled()
    page.click("#settings-connector-suggest")
    expect(field).to_have_value("\n".join(connector_redirects.SUGGESTED))
    expect(page.locator("#settings-connector-status")).to_have_text(
        "Claude’s callbacks are in the field. Nothing is allowed until you save."
    )
    assert b.on_loop(connector_redirects.load, b.state.store) == []
    if look == "phone":
        assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")

    page.click("#settings-connector-save")
    expect(page.locator("#settings-connector-status")).to_have_text(
        "Saved. 2 addresses, counted once cloud agents are on."
    )
    assert b.on_loop(connector_redirects.load, b.state.store) == list(connector_redirects.SUGGESTED)

    field.fill("http://claude.ai/api/mcp/auth_callback")
    page.click("#settings-connector-save")
    expect(page.locator("#settings-connector-status")).to_contain_text("is not a plain https address")
    assert b.on_loop(connector_redirects.load, b.state.store) == list(connector_redirects.SUGGESTED)
    allow(b, False, [])


def test_a_connectors_card_names_its_site_and_approve_hands_the_code_there(
    ui: UI,  # noqa: F811
    hosted: tuple[InProcBroker, str],  # noqa: F811
) -> None:
    """A connector whose callback is on the list gets a card that says plainly where the token goes
    (claude.ai, a site on the internet) and what a cloud agent may do, with the cloud wording for the name;
    Approve sends the browser to the callback with the code and state; the code makes a cloud agent's token,
    which Settings → Agents lists as signed in from claude.ai. Fails if the card says "this computer" for an
    https site, if the browser is sent anywhere else, or if the row names the client's claim instead of the
    host."""
    b, cookie = hosted
    revoke_all(hosted)
    checked_now(hosted)
    allow(b, True, [CALLBACK])
    origin = b.state.web_origin.origin
    agent = Agent(origin, redirect=CALLBACK, name="Claude")
    ctx = ui.context()
    ctx.add_cookies([{"name": "switchboard_session", "value": cookie, "url": origin}])
    got: list[str] = []
    answer_the_site(ctx, got)
    page = ctx.new_page()
    page.goto(agent.url())
    expect(page.locator("#oauth-title")).to_have_text("Sign in a cloud agent")
    expect(page.locator("#consent-lead")).to_have_text(
        "A connector at claude.ai is asking to connect to this switchboard as a cloud agent."
    )
    expect(page.locator("#consent-redirect")).to_have_text(
        "claude.ai, a site on the internet, not this computer: the token goes there"
    )
    expect(page.locator("#consent-grant-cloud")).to_contain_text("Approving sends a token to claude.ai.")
    expect(page.locator("#consent-grant")).to_be_hidden()
    expect(page.locator("#consent-device-rule-cloud")).to_be_visible()
    expect(page.locator("#consent-device-rule")).to_be_hidden()

    page.fill("#consent-device", "phone-chat")
    page.click("#consent-approve")
    expect(page).to_have_url(AT_THE_SITE)
    assert len(got) == 1 and got[0].startswith(CALLBACK + "?"), got
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(got[0]).query)
    assert q["state"] == [agent.state] and set(q) == {"code", "state"}
    t = agent.exchange(q["code"][0])
    assert t.status_code == 200, t.text
    row = b.on_loop(lambda: b.state.store.agent_token_for_device("phone-chat"))
    assert row is not None and row.is_cloud and row.signed_in_from == "claude.ai"

    app = ctx.new_page()
    app.goto(origin + "/")
    expect(app.locator("#st-conn")).to_have_text("Connected")
    open_settings(app, "agents")
    item = app.locator(f"#agent-token-{row.id}")
    meta = item.locator(".agent-token-meta")
    expect(meta).to_contain_text("cloud agent · signed in from claude.ai · made")
    app.click(f"#agent-token-ask-{row.id}")
    app.click(f"#agent-token-revoke-{row.id}")
    expect(item).to_have_count(0)
    assert b.on_loop(lambda: b.state.store.agent_token_by_hash(row.token_hash)) is None
    allow(b, False, [])


def test_the_page_opens_only_the_site_the_card_named(
    ui: UI,  # noqa: F811
    hosted: tuple[InProcBroker, str],  # noqa: F811
) -> None:
    """The broker only answers with the registered callback, but the page checks the address anyway: for a
    connector's card it opens only an https address on the host it named, never another host or a loopback
    one. Fails if the page follows an address on a host the person was not shown."""
    b, cookie = hosted
    revoke_all(hosted)
    checked_now(hosted)
    allow(b, True, [CALLBACK])
    origin = b.state.web_origin.origin
    agent = Agent(origin, redirect=CALLBACK, name="Claude")
    for decoy in (
        "https://claude.ai.example.com/api/mcp/auth_callback?code=x",
        "http://localhost:1/cb?code=x",
    ):
        ctx = ui.context()
        ctx.add_cookies([{"name": "switchboard_session", "value": cookie, "url": origin}])
        got: list[str] = []
        answer_the_site(ctx, got)
        page = ctx.new_page()
        page.goto(agent.url())
        page.route("**/api/oauth/approve", answer_with(decoy))
        page.fill("#consent-device", "decoy")
        page.click("#consent-approve")
        expect(page.locator("#consent-error")).to_contain_text("won’t open")
        assert page.url.startswith(origin + "/oauth/authorize") and got == [], decoy
    allow(b, False, [])


def test_the_page_opens_the_named_site_however_its_callback_is_written(
    ui: UI,  # noqa: F811
    hosted: tuple[InProcBroker, str],  # noqa: F811
) -> None:
    """A callback the broker matched to the list after parsing (capitals in the host, the default port
    written out) answers at the same site, and the page opens it as the browser reads it. Fails if the page
    compares the address as it was typed and refuses, after Approve, a callback the broker accepted."""
    b, cookie = hosted
    revoke_all(hosted)
    checked_now(hosted)
    allow(b, True, [CALLBACK])
    origin = b.state.web_origin.origin
    agent = Agent(origin, redirect="https://Claude.AI:443/api/mcp/auth_callback", name="Claude")
    ctx = ui.context()
    ctx.add_cookies([{"name": "switchboard_session", "value": cookie, "url": origin}])
    got: list[str] = []
    answer_the_site(ctx, got)
    page = ctx.new_page()
    page.goto(agent.url())
    expect(page.locator("#oauth-title")).to_have_text("Sign in a cloud agent")
    page.fill("#consent-device", "phone-chat")
    page.click("#consent-approve")
    expect(page).to_have_url(AT_THE_SITE)
    assert len(got) == 1 and got[0].startswith(CALLBACK + "?"), got
    revoke_all(hosted)
    allow(b, False, [])


def test_a_read_that_answers_after_an_address_was_typed_does_not_replace_it(
    ui: UI,
    hosted: tuple[InProcBroker, str],  # noqa: F811
) -> None:
    """The list's first read answers late on a slow broker, after the admin typed an address. The address
    stays: the read is older than the page. Fails if the late (empty) answer clears the field."""
    b, _ = hosted
    allow(b, False, [])
    page = open_app(ui, hosted)
    if not page.locator("#me-settings").is_visible():
        page.click("#rooms-toggle")
    held: list[Any] = []

    def hold(route: Route) -> None:
        if route.request.method == "GET" and not held:
            held.append((route, route.fetch()))  # answered now, delivered after the typing
        else:
            route.continue_()

    pattern = "**/api/settings/connector-redirects"
    page.route(pattern, hold)
    open_settings(page, "agents")
    assert len(held) == 1
    field = page.locator("#settings-connector-redirects")
    field.fill("https://example.com/callback")
    route, response = held[0]
    route.fulfill(response=response)
    page.evaluate("() => new Promise((done) => setTimeout(done, 0))")  # the page has handled the answer
    page.unroute(pattern)
    expect(field).to_have_value("https://example.com/callback")
