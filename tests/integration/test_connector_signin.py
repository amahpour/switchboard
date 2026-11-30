"""Connector sign-in (#1055, DESIGN.md §49.10, §49.16): a chat app's connector signs in through the browser
and answers at an ``https`` callback an admin allows, and its token is a cloud agent's.

Driven the way Anthropic's connector docs describe Claude's custom connector (2026-11-29): the discovery
documents, dynamic client registration (the server offers no client ID metadata documents) with the redirect
``https://claude.ai/api/mcp/auth_callback``, PKCE S256, ``state`` and ``resource``, and a form-encoded token
request. Then a plain Streamable-HTTP MCP client with the token, as the connector would be.

Most of what is checked is what must not work: an address off the list, a near miss of one on it, any https
address while cloud agents are off (one registered while they were on included), and a token after Revoke.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Iterator

import httpx
import pytest
from conftest import InProcBroker
from test_cloud_agents import Cloud, admin_switch, room_switch
from test_oauth_signin import Agent, approve, code_of

from switchboard.broker import agent_tokens, cloud_agents, connector_redirects

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
DEVICE = "phone-chat"
NEAR_MISSES = (
    "https://claude.ai/api/mcp/other_callback",  # another path
    "https://claude.ai:8443/api/mcp/auth_callback",  # another port
    "http://claude.ai/api/mcp/auth_callback",  # http
    "https://claude.ai/api/mcp/auth_callback/",  # a trailing slash
    "https://user@claude.ai/api/mcp/auth_callback",  # user info
    "https://claude.ai/api/mcp/auth_callback?x=1",  # a query
    "https://claude.ai/api/mcp/auth_callback#x",  # a fragment
    "https://claude.ai.example.com/api/mcp/auth_callback",  # a lookalike host
    "https://evil-claude.ai/api/mcp/auth_callback",  # another lookalike host
    "https://claude.ai/api/mcp/auth_callbackx",  # the address as a prefix
)


def set_list(broker: InProcBroker, web: httpx.Client, uris: list[str]) -> httpx.Response:
    """The admin's list, saved the way Settings saves it."""
    return web.put(
        "/api/settings/connector-redirects", json={"redirects": uris}, headers=broker.write_headers()
    )


@pytest.fixture
def connector(broker: InProcBroker) -> Iterator[Agent]:
    c = httpx.Client(base_url=broker.base, timeout=10.0)
    try:
        yield Agent(c, broker.base, redirect=CALLBACK, name="Claude")
    finally:
        c.close()


@pytest.fixture
def rooms(broker: InProcBroker) -> InProcBroker:
    broker.call("room.create", {"name": "#build"})
    broker.call("room.create", {"name": "#ops"})
    return broker


def test_the_list_is_empty_by_default_and_a_suggestion_allows_nothing(
    broker: InProcBroker, web: httpx.Client, connector: Agent
) -> None:
    """A new broker allows no https address: the list is empty, Claude's callbacks are only suggested, and
    with cloud agents on and nothing saved Claude's callback still doesn't register. Fails if the list starts
    with anything on it, or if a suggestion counts before an admin saves it."""
    got = web.get("/api/settings/connector-redirects")
    assert got.status_code == 200, got.text
    assert got.json() == {
        "redirects": [],
        "max": connector_redirects.MAX,
        "suggested": [CALLBACK, "https://claude.com/api/mcp/auth_callback"],
        "on": False,
    }
    admin_switch(broker, True)
    r = connector.register()
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri", r.text
    assert not broker.state.store.settings_with_prefix(connector_redirects.PREFIX)


def test_an_allowed_https_callback_signs_in_a_cloud_agent_end_to_end(
    rooms: InProcBroker, web: httpx.Client, connector: Agent
) -> None:
    """With cloud agents on and Claude's callback saved: the metadata still offers dynamic registration and no
    client ID metadata documents, Claude registers, the consent page names claude.ai, an error is sent back to
    the callback (a 303 whose Location is read, never followed), approving answers the callback with a code,
    and the code and its PKCE verifier make a cloud agent's token that Settings lists as signed in from
    claude.ai. On /mcp it joins a room that let cloud agents in, a room that didn't reads as no such room, and
    after Revoke the token is a 401. Fails if any step refuses the allowed callback, if the token is a coding
    agent's (it would reach every room), or if it outlives Revoke."""
    b = rooms
    as_meta = connector.c.get("/.well-known/oauth-authorization-server").json()
    assert as_meta["registration_endpoint"] == b.base + "/oauth/register"
    assert as_meta["code_challenge_methods_supported"] == ["S256"]
    assert as_meta["token_endpoint_auth_methods_supported"] == ["none"]
    assert "client_id_metadata_document_supported" not in as_meta  # so Claude uses DCR
    prm = connector.c.get("/.well-known/oauth-protected-resource").json()
    assert prm["resource"] == b.base + "/mcp" and prm["authorization_servers"] == [as_meta["issuer"]]

    admin_switch(b, True)
    saved = set_list(b, web, [CALLBACK])
    assert saved.status_code == 200 and saved.json() == {"redirects": [CALLBACK], "on": True}, saved.text
    reg = connector.register()
    assert reg.status_code == 201, reg.text
    assert reg.json()["redirect_uris"] == [CALLBACK]

    page = web.get("/oauth/authorize?" + connector.query())
    assert page.status_code == 200 and "location" not in page.headers
    view = web.get("/api/oauth/consent?" + connector.query()).json()
    assert view["kind"] == "https" and view["redirect_to"] == "claude.ai" and view["client_name"] == "Claude"

    told = web.get(
        "/oauth/authorize?" + connector.query(code_challenge_method="plain"), follow_redirects=False
    )
    assert told.status_code == 303
    where = urllib.parse.urlsplit(told.headers["location"])
    assert f"{where.scheme}://{where.netloc}{where.path}" == CALLBACK
    assert urllib.parse.parse_qs(where.query)["error"] == ["invalid_request"]

    r = approve(b, web, connector, DEVICE)
    assert r.status_code == 200, r.text
    code = code_of(r.json()["redirect"], CALLBACK, connector.state)
    t = connector.exchange(code)
    assert t.status_code == 200, t.text
    token = t.json()["access_token"]
    row = b.state.store.agent_token_by_hash(agent_tokens.token_hash(token))
    assert row is not None and row.is_cloud and row.via == "oauth" and row.signed_in_from == "claude.ai"
    listed = web.get("/api/agent-tokens").json()["tokens"]
    assert [(x["device"], x["cloud"], x["via"], x["signed_in_from"]) for x in listed] == [
        (DEVICE, True, "oauth", "claude.ai")
    ]

    assert room_switch(web, b, "#ops", False)["status"] == 200  # rooms are open by default (#1077)
    chat = Cloud(b, token).start()
    try:
        joined = chat.call("join", room="#build", screen_name="chat-1")
        assert joined["ok"] is True and joined["tier"] == "cloud", joined
        nope = chat.call("join", room="#ops", screen_name="chat-1")
        assert nope["ok"] is False and nope["code"] == "not_found", nope
        missing = chat.call("join", room="#nowhere", screen_name="chat-1")["error"]
        assert nope["error"] == missing.replace("#nowhere", "#ops")
        said = chat.call("say", room="#build", text="the plan, for claude-1")
        assert said["ok"] is True, said

        out = web.post(f"/api/agent-tokens/{listed[0]['id']}/revoke", json={}, headers=b.write_headers())
        assert out.status_code == 200 and out.json()["ended"] == 1, out.text
        after = chat.c.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 99, "method": "tools/list"}, headers=chat.headers()
        )
        assert after.status_code == 401 and "resource_metadata" in after.headers["www-authenticate"]
    finally:
        chat.close()
    assert not web.get("/api/agent-tokens").json()["tokens"]


def test_a_redirect_off_the_list_is_refused_at_registration_and_at_authorization(
    broker: InProcBroker, web: httpx.Client, connector: Agent
) -> None:
    """An https address that isn't on the list doesn't register, and one taken off the list after it
    registered is refused at the token exchange (for a code approved before) and at authorization: a 400 page
    with no Location, the consent API, Approve and Deny all refuse, and no code is made. Fails if
    registration, authorization or the exchange trusts what was stored at registration instead of the list as
    it is now."""
    admin_switch(broker, True)
    assert set_list(broker, web, [CALLBACK]).status_code == 200
    other = Agent(connector.c, broker.base, redirect="https://chat.example.com/oauth/callback")
    r = other.register()
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri", r.text
    assert "admin" in r.json()["error_description"]

    assert connector.register().status_code == 201
    early = approve(broker, web, connector, DEVICE)
    assert early.status_code == 200, early.text
    code = code_of(early.json()["redirect"], CALLBACK, connector.state)
    assert set_list(broker, web, ["https://claude.com/api/mcp/auth_callback"]).status_code == 200
    t = connector.exchange(code)  # approved while it was on the list, swapped after it was taken off
    assert t.status_code == 400 and t.json()["error"] == "invalid_grant", t.text
    assert not web.get("/api/agent-tokens").json()["tokens"]
    q = connector.query()
    page = web.get("/oauth/authorize?" + q, follow_redirects=False)
    assert page.status_code == 400 and "location" not in page.headers
    api = web.get("/api/oauth/consent?" + q)
    assert api.status_code == 400 and "allows now" in api.json()["message"], api.text
    assert approve(broker, web, connector, DEVICE).status_code == 400
    assert web.post("/api/oauth/deny", json={"query": q}, headers=broker.write_headers()).status_code == 400
    assert not broker.state.oauth._live


@pytest.mark.parametrize("uri", NEAR_MISSES)
def test_a_near_miss_of_an_allowed_address_is_refused(
    broker: InProcBroker, web: httpx.Client, connector: Agent, uri: str
) -> None:
    """Every address that is almost the allowed one is another address: another path or port, http, a
    trailing slash, user info, a query or fragment, a lookalike host, or the allowed one as a prefix. Fails if
    the comparison is by prefix, ignores a part of the address, or lets http in for a host that isn't
    loopback."""
    admin_switch(broker, True)
    assert set_list(broker, web, [CALLBACK]).status_code == 200
    r = Agent(connector.c, broker.base, redirect=uri).register()
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri", (uri, r.text)


def test_every_https_redirect_is_refused_while_cloud_agents_are_off(
    broker: InProcBroker, web: httpx.Client, connector: Agent
) -> None:
    """The list counts only while the admin's switch is on, and it is read again at each step: with the switch
    off a saved address doesn't register; a client registered while it was on is refused at authorization;
    a code approved while it was on is refused at the token exchange; and a switch row that says anything but
    exactly ``on`` is off. Loopback sign-in works all along and makes a coding agent's token. Fails if a
    registration, an authorization or a code made while the switch was on outlives an off."""
    assert set_list(broker, web, [CALLBACK]).status_code == 200  # saved while off: allowed nothing yet
    r = connector.register()
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri", r.text

    admin_switch(broker, True)
    assert connector.register().status_code == 201
    early = approve(broker, web, connector, DEVICE)
    assert early.status_code == 200, early.text
    code = code_of(early.json()["redirect"], CALLBACK, connector.state)

    admin_switch(broker, False)
    q = connector.query()
    page = web.get("/oauth/authorize?" + q, follow_redirects=False)
    assert page.status_code == 400 and "location" not in page.headers
    assert approve(broker, web, connector, "phone-two").status_code == 400
    t = connector.exchange(code)
    assert t.status_code == 400 and t.json()["error"] == "invalid_grant", t.text
    assert not web.get("/api/agent-tokens").json()["tokens"]

    broker.on_loop(broker.state.store.setting_set, cloud_agents.KEY, "yes")  # not exactly "on"
    assert web.get("/api/oauth/consent?" + q).status_code == 400
    assert Agent(connector.c, broker.base, redirect=CALLBACK).register().status_code == 400

    local = Agent(connector.c, broker.base)  # Claude Code's loopback redirect, as before #1055
    assert local.register().status_code == 201
    r = approve(broker, web, local, "work-laptop")
    t = local.exchange(code_of(r.json()["redirect"], local.redirect, local.state))
    assert t.status_code == 200, t.text
    row = broker.state.store.agent_token_by_hash(agent_tokens.token_hash(t.json()["access_token"]))
    assert row is not None and not row.is_cloud and row.signed_in_from is None


def test_only_an_admin_sets_the_list_and_only_plain_https_addresses(
    broker: InProcBroker, web: httpx.Client
) -> None:
    """The list is an admin's page's setting: a request without the page's headers is refused, a bad address
    or more than five is a 400 that saves nothing, and an agent token is no session. Fails if anything but an
    admin's signed-in page can put an address on the list."""
    assert web.put("/api/settings/connector-redirects", json={"redirects": [CALLBACK]}).status_code == 403
    for bad in (["http://claude.ai/cb"], [CALLBACK, CALLBACK], ["https://claude.ai/cb?x"], "x", [1]):
        r = set_list(broker, web, bad)  # type: ignore[arg-type]
        assert r.status_code == 400, (bad, r.text)
    six = [f"https://a{n}.example.com/cb" for n in range(6)]
    assert set_list(broker, web, six).status_code == 400
    assert web.get("/api/settings/connector-redirects").json()["redirects"] == []
    token = broker.on_loop(lambda: agent_tokens.make(broker.state, None, "work-laptop", "alice"))["token"]
    with httpx.Client(base_url=broker.base) as c:
        r = c.put(
            "/api/settings/connector-redirects",
            json={"redirects": [CALLBACK]},
            headers={**broker.write_headers(), "authorization": f"Bearer {token}"},
        )
    assert r.status_code == 401, r.text
    assert web.get("/api/settings/connector-redirects").json()["redirects"] == []
