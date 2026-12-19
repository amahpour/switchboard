"""A sign-in from this computer can connect as a cloud agent (#1173, DESIGN.md §49.10, §49.16).

An app with no switchboard plugin and no hooks (Grok Bot) signs in at a loopback address, so it got a coding
agent's token, and its client name ("Cursor") sent every call down Cursor's hook route: "this call has no
matching session hook". The person now chooses on the consent page ("Connect as a cloud agent"), and the box
is the only thing that makes the token a cloud agent's: nothing reads what the app says about itself.

Most of what is checked is what must not work: the box with cloud agents off, on an https sign-in, with a
value that isn't a JSON boolean, and a code approved with the box that outlives the admin's switch.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from conftest import InProcBroker
from pg_suite import raw
from test_cloud_agents import Cloud, admin_switch
from test_connector_signin import CALLBACK, set_list
from test_oauth_signin import Agent, code_of

from switchboard.broker import agent_tokens

DEVICE = "grok-bot"


@pytest.fixture
def app(broker: InProcBroker) -> Iterator[Agent]:
    c = httpx.Client(base_url=broker.base, timeout=10.0)
    try:
        yield Agent(c, broker.base, name="Grok Bot")
    finally:
        c.close()


def approve_with(b: InProcBroker, web: httpx.Client, agent: Agent, **extra: Any) -> httpx.Response:
    return web.post(
        "/api/oauth/approve",
        json={"query": agent.query(), "device": DEVICE, **extra},
        headers=b.write_headers(),
    )


def token_of(b: InProcBroker, web: httpx.Client, agent: Agent, **extra: Any) -> str:
    assert agent.register().status_code == 201
    r = approve_with(b, web, agent, **extra)
    assert r.status_code == 200, r.text
    t = agent.exchange(code_of(r.json()["redirect"], agent.redirect, agent.state))
    assert t.status_code == 200, t.text
    return str(t.json()["access_token"])


def row_of(b: InProcBroker, token: str) -> Any:
    row = b.state.store.agent_token_by_hash(agent_tokens.token_hash(token))
    assert row is not None
    return row


def test_a_loopback_sign_in_with_the_box_makes_a_cloud_agents_token(
    broker: InProcBroker, web: httpx.Client, app: Agent
) -> None:
    """Loopback plus ``as_cloud: true`` while cloud agents are on makes a cloud token whose ``signed_in_from``
    is the redirect's loopback host, listed as such in Settings, and the approve event records the choice.
    Fails if the box is ignored (a coding agent's token: the bug)."""
    admin_switch(broker, True)
    token = token_of(broker, web, app, as_cloud=True)
    row = row_of(broker, token)
    assert row.is_cloud and row.via == "oauth" and row.signed_in_from == "localhost"
    listed = web.get("/api/agent-tokens").json()["tokens"]
    assert [(x["device"], x["cloud"], x["signed_in_from"]) for x in listed] == [(DEVICE, True, "localhost")]
    events = [
        json.loads(r[0])
        for r in raw(broker.state.store).execute("SELECT data FROM events WHERE kind='agent_tokens'")
    ]
    assert [(e["what"], e.get("as_cloud")) for e in events][:1] == [("approve", True)]


def test_a_loopback_sign_in_without_the_box_is_a_coding_agents_token_as_before(
    broker: InProcBroker, web: httpx.Client, app: Agent
) -> None:
    """With the box offered (cloud agents on), no ``as_cloud``, or ``false``, is today's token, and the
    approve event records the choice as ``false`` both times. Fails if cloud becomes the default for a
    loopback sign-in (it would end Codex's and Claude Code's plugin hooks), or if the choice the person left
    unticked isn't recorded."""
    admin_switch(broker, True)
    token = token_of(broker, web, app)
    row = row_of(broker, token)
    assert not row.is_cloud and row.signed_in_from is None
    other = Agent(app.c, broker.base, name="Codex")
    other.state = "s" * 16
    assert other.register().status_code == 201
    assert web.get("/api/oauth/consent?" + other.query()).json()["cloud_choice"] is True
    r = web.post(
        "/api/oauth/approve",
        json={"query": other.query(), "device": "second", "as_cloud": False},
        headers=broker.write_headers(),
    )
    assert r.status_code == 200, r.text
    t = other.exchange(code_of(r.json()["redirect"], other.redirect, other.state))
    assert not row_of(broker, t.json()["access_token"]).is_cloud
    events = [
        json.loads(r[0])
        for r in raw(broker.state.store).execute("SELECT data FROM events WHERE kind='agent_tokens'")
    ]
    assert [e.get("as_cloud") for e in events if e["what"] == "approve"] == [False, False]


def test_as_cloud_is_refused_while_cloud_agents_are_off(
    broker: InProcBroker, web: httpx.Client, app: Agent
) -> None:
    """The box asks for something the admin hasn't allowed: a refusal the page shows, and no code made."""
    assert app.register().status_code == 201
    r = approve_with(broker, web, app, as_cloud=True)
    assert r.status_code == 403, r.text
    assert "cloud agents" in r.json()["message"]
    assert not web.get("/api/agent-tokens").json()["tokens"]


def test_a_code_approved_as_cloud_is_refused_when_cloud_agents_go_off_before_the_exchange(
    broker: InProcBroker, web: httpx.Client, app: Agent
) -> None:
    """The switch is checked again at the exchange, as for an https sign-in: ``invalid_grant``, no token."""
    admin_switch(broker, True)
    assert app.register().status_code == 201
    r = approve_with(broker, web, app, as_cloud=True)
    assert r.status_code == 200, r.text
    admin_switch(broker, False)
    t = app.exchange(code_of(r.json()["redirect"], app.redirect, app.state))
    assert t.status_code == 400 and t.json()["error"] == "invalid_grant", t.text
    assert not web.get("/api/agent-tokens").json()["tokens"]


def test_as_cloud_is_refused_on_an_https_sign_in_and_on_nothing_but_a_boolean(
    broker: InProcBroker, web: httpx.Client, app: Agent
) -> None:
    """``as_cloud`` is strict: a JSON ``true`` or ``false``; ``"true"``, ``1``, ``null`` and ``[]`` are a 400.
    On a connector's https redirect (always a cloud token) the box isn't offered: ``true`` is refused too."""
    admin_switch(broker, True)
    assert app.register().status_code == 201
    for bad in ("true", "yes", 1, 0, None, [], {}):
        r = approve_with(broker, web, app, as_cloud=bad)
        assert r.status_code == 400, (bad, r.text)
    assert set_list(broker, web, [CALLBACK]).status_code == 200
    claude = Agent(app.c, broker.base, redirect=CALLBACK, name="Claude")
    assert claude.register().status_code == 201
    r = web.post(
        "/api/oauth/approve",
        json={"query": claude.query(), "device": "phone-chat", "as_cloud": True},
        headers=broker.write_headers(),
    )
    assert r.status_code == 403, r.text
    assert not web.get("/api/agent-tokens").json()["tokens"]


def test_the_consent_view_offers_the_choice_only_to_a_loopback_sign_in_with_cloud_agents_on(
    broker: InProcBroker, web: httpx.Client, app: Agent
) -> None:
    """``cloud_choice`` is true for loopback with cloud agents on; false with them off, and false for an https
    sign-in (always cloud already)."""
    assert app.register().status_code == 201
    assert web.get("/api/oauth/consent?" + app.query()).json()["cloud_choice"] is False
    admin_switch(broker, True)
    assert web.get("/api/oauth/consent?" + app.query()).json()["cloud_choice"] is True
    assert set_list(broker, web, [CALLBACK]).status_code == 200
    claude = Agent(app.c, broker.base, redirect=CALLBACK, name="Claude")
    assert claude.register().status_code == 201
    view = web.get("/api/oauth/consent?" + claude.query()).json()
    assert view["kind"] == "https" and view["cloud_choice"] is False


@pytest.fixture
def build(broker: InProcBroker) -> InProcBroker:
    broker.call("room.create", {"name": "#build"})
    return broker


def test_a_client_called_cursor_with_a_cloud_token_from_a_loopback_sign_in_can_join_and_say(
    build: InProcBroker, web: httpx.Client, app: Agent
) -> None:
    """The issue's bug: Grok Bot's clientInfo says "Cursor". With the token of a loopback sign-in that ticked
    the box it is a cloud agent and joins and says; with a regular token it gets today's refusal. Fails with
    "this call has no matching session hook" on the cloud token if the box doesn't make a cloud token."""
    admin_switch(build, True)
    token = token_of(build, web, app, as_cloud=True)
    chat = Cloud(build, token, client="Cursor").start()
    try:
        joined = chat.call("join", room="#build", screen_name="grok-1")
        assert joined["ok"] is True and joined["tier"] == "cloud", joined
        said = chat.call("say", room="#build", text="hello from an app with no hooks")
        assert said["ok"] is True, said
    finally:
        chat.close()

    plain = Agent(app.c, build.base, name="Grok Bot")
    plain.state = "p" * 16
    assert plain.register().status_code == 201
    r = web.post(
        "/api/oauth/approve",
        json={"query": plain.query(), "device": "plain"},
        headers=build.write_headers(),
    )
    t = plain.exchange(code_of(r.json()["redirect"], plain.redirect, plain.state))
    regular = Cloud(build, t.json()["access_token"], client="Cursor").start()
    try:
        refused = regular.call("join", room="#build", screen_name="grok-2")
        assert refused["ok"] is False and refused["code"] == "bad_request", refused  # today's refusal
    finally:
        regular.close()
