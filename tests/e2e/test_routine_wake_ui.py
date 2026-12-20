"""A cloud agent's routine wake in a real browser (#1060, DESIGN.md §49.17): on a cloud token's row in
Settings → Agents, under each of the token's named agents (#1064), **Wake through a Claude routine** opens a
box for the fire URL and its token; a URL that is not exactly a fire URL is refused with the reason and
nothing is saved; Save keeps it, and the row then says only that it is set and the routine id, never the
token; Remove asks on the row and clears it. On the phone the box fits the width. A hosted broker of its own
with its admin signed in (``test_oauth_consent_ui.hosted``); nothing is fired. Marker ``e2e``; any console
error, page error or CSP violation fails."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import InProcBroker
from playwright.sync_api import Page, expect
from test_agent_tokens_ui import checked_now, revoke_all
from test_oauth_consent_ui import hosted as hosted  # noqa: F401  (a fixture)
from test_oauth_consent_ui import ui as ui  # noqa: F401  (a fixture)
from test_web_ui import PHONE, UI, open_settings

from switchboard.adapters import cloud
from switchboard.broker import agent_http, agent_tokens, cloud_agents

pytestmark = pytest.mark.e2e

URL = "https://api.anthropic.com/v1/claude_code/routines/trig_01ExampleRoutine/fire"
TOKEN = "sk-ant-oat01-example-" + "q" * 40


def join_cloud(b: InProcBroker, device: str, room: str, name: str) -> None:
    """The cloud token of ``device`` joins ``room`` as the agent ``name``: the broker's own join of a cloud
    agent (what its MCP join does), in a room that lets cloud agents in."""

    def go() -> None:
        r = b.state.store.get_room(room)
        if r is None:
            r = b.state.store.create_room(room, "admin", 0, 20)
        b.state.store.set_room_cloud_agents(r.id, True)
        t = b.state.store.agent_token_for_device(device)
        conn = agent_http.HttpTools(b.state).conn_for(t, cloud_agents.HARNESS)
        b.state.agents.join(conn, {"room": room, "screen_name": name, "thread_id": cloud.thread(t.id, name)})

    b.on_loop(go)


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
def test_a_cloud_tokens_row_saves_shows_and_removes_its_routine_wake(
    ui: UI,  # noqa: F811
    hosted: tuple[InProcBroker, str],  # noqa: F811
    look: str,
) -> None:
    """The cloud token's row lists its two agents, each with its rooms, and offers each its own wake (a coding
    agent's row lists none); a near-miss URL is refused with the reason and the broker has nothing; Save keeps
    it and the agent's row says it is set with the routine id, the other agent's is not, and the page holds
    the token nowhere; Remove asks, then clears it. Fails if the agents aren't listed, the box is offered on a
    coding agent's token, a bad URL saves, the token is shown back, or the phone scrolls sideways."""
    b, _ = hosted
    revoke_all(hosted)
    checked_now(hosted)
    b.on_loop(cloud_agents.set_enabled, b.state, True, "admin")
    made = b.on_loop(lambda: agent_tokens.make(b.state, None, "phone-chat", "admin", cloud=True))
    coding = b.on_loop(lambda: agent_tokens.make(b.state, None, "work-laptop", "admin"))
    room = f"#wake-{look}"  # a room of its own each time: a name a revoked token's agent held stays reserved
    join_cloud(b, "phone-chat", room, "builder")
    join_cloud(b, "phone-chat", room, "chat")
    tid = made["id"]
    k = f"{tid}-builder"
    options: dict[str, Any] = dict(PHONE) if look == "phone" else {"color_scheme": look}
    page = open_app(ui, hosted, **options)
    try:
        if not page.locator("#me-settings").is_visible():  # the phone: Settings is in the rooms drawer
            page.click("#rooms-toggle")
        open_settings(page, "agents")
        agents = page.locator(f"#agent-cloud-agents-{tid}")
        expect(agents).to_contain_text(f"2 agents of {cloud.MAX_AGENTS} on this token")
        expect(page.locator(f"#agent-cloud-{tid}-builder")).to_contain_text(f"in {room}")
        expect(page.locator(f"#agent-cloud-agents-{coding['id']}")).to_have_count(0)
        opener = page.locator(f"#agent-wake-open-{k}")
        expect(opener).to_have_text("Wake through a Claude routine")
        expect(page.locator(f"#agent-wake-open-{coding['id']}-builder")).to_have_count(0)
        opener.click()
        url, tok = page.locator(f"#agent-wake-url-{k}"), page.locator(f"#agent-wake-token-{k}")
        expect(url).to_be_focused()
        assert tok.get_attribute("type") == "password"
        url.fill(URL + "?x=1")
        tok.fill(TOKEN)
        page.click(f"#agent-wake-save-{k}")
        expect(page.locator(f"#agent-wake-status-{k}")).to_contain_text("Give the routine's fire URL")
        assert b.on_loop(b.state.store.routine_wake_get, tid, "builder") is None
        if look == "phone":
            assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")

        expect(page.locator(f"#agent-wake-token-{k}")).to_have_value(TOKEN)  # a refusal keeps what was typed
        expect(page.locator(f"#agent-wake-url-{k}")).to_be_focused()
        page.locator(f"#agent-wake-url-{k}").fill(URL)
        page.click(f"#agent-wake-save-{k}")
        expect(page.locator(f"#agent-wake-status-{k}")).to_have_text(
            "Saved. builder is woken through its routine when a message is addressed to it."
        )
        box = page.locator(f"#agent-wake-{k}")
        expect(box).to_contain_text("Wakes through a Claude routine · trig_01ExampleRoutine")
        expect(box).to_contain_text("Not fired yet")
        assert b.on_loop(b.state.store.routine_wake_get, tid, "builder")["secret"] == TOKEN
        assert TOKEN not in page.content()
        # the token's other agent has its own wake, still not set
        expect(page.locator(f"#agent-wake-open-{tid}-chat")).to_have_text("Wake through a Claude routine")
        if look == "phone":
            assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")

        page.click(f"#agent-wake-ask-{k}")
        expect(page.locator(f"#agent-wake-keep-{k}")).to_be_focused()
        page.click(f"#agent-wake-remove-{k}")
        expect(page.locator(f"#agent-wake-status-{k}")).to_have_text(
            "Removed. builder is not woken any more."
        )
        expect(page.locator(f"#agent-wake-open-{k}")).to_have_text("Wake through a Claude routine")
        assert b.on_loop(b.state.store.routine_wake_get, tid, "builder") is None
    finally:
        revoke_all(hosted)
        b.on_loop(cloud_agents.set_enabled, b.state, False, "admin")
