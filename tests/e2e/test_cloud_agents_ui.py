"""Cloud agents in the page (#1054, DESIGN.md §49.16): the admin's switch in Settings → Agents, a cloud
agent's token made there with its own connect steps, and a room's "Cloud agents may join" in Wake settings,
which Save types as the person's own ``/room cloud on|off``. Each is offered only while the admin's switch is
on. A console error, a page error or a CSP violation fails the test, through the watcher in
``test_web_ui.UI``.
"""

from __future__ import annotations

from test_meetings_ui import PHONE, UI, InProcBroker, _open, _post, expect, pytest
from test_meetings_ui import calls as calls  # noqa: F401  (a fixture)
from test_meetings_ui import ui as ui  # noqa: F401  (a fixture)
from test_web_ui import open_settings, tap_more

from switchboard.broker import cloud_agents

pytestmark = pytest.mark.e2e


def _admin(broker: InProcBroker, on: bool) -> None:
    broker.on_loop(cloud_agents.set_enabled, broker.state, on, "alice")


def _revoke_all(broker: InProcBroker) -> None:
    st = broker.state
    for t in broker.on_loop(st.store.agent_tokens_of, None):
        broker.on_loop(st.store.agent_token_revoke, t.id, None)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_admin_turns_cloud_agents_on_and_makes_a_cloud_agents_token(
    ui: UI,
    calls: InProcBroker,  # noqa: F811
    scheme: str,
) -> None:
    """Settings → Agents has the admin's Cloud agents box, off; the token form offers no cloud token until
    Save turns it on. Then a token made with "For a cloud agent" ticked shows the MCP address and the bearer
    header to give the client, not the coding agents' steps, and its row says it is a cloud agent's. Fails if
    a cloud token can be asked for while cloud agents are off, or the new token's steps are a coding
    agent's."""
    _admin(calls, False)
    _revoke_all(calls)
    assert _post(calls, "/api/rooms", {"name": f"#cloud-{scheme}"}).status_code == 200
    page = _open(ui, calls, room=f"cloud-{scheme}", color_scheme=scheme)
    open_settings(page, "agents")
    box = page.locator("#settings-cloud-on")
    expect(box).not_to_be_checked()
    expect(page.locator("#agent-token-cloud")).to_have_count(0)

    box.check()
    page.click("#settings-cloud-save")
    saved = "Saved. Cloud agents may join rooms that allow them."
    expect(page.locator("#settings-cloud-status")).to_have_text(saved)
    cloud = page.get_by_label("For a cloud agent")
    expect(cloud).not_to_be_checked()
    page.fill("#agent-token-device", "phone-chat")
    cloud.check()
    page.click("#agent-token-make")
    expect(page.locator("#agent-connect")).to_contain_text("Connect the cloud agent phone-chat")
    expect(page.locator("#agent-connect-cloud-url")).to_have_text(calls.state.web_origin.origin + "/mcp")
    expect(page.locator("#agent-connect-cloud-header")).to_have_text(
        "Authorization: Bearer " + page.locator("#agent-token-value").inner_text()
    )
    expect(page.locator("#agent-connect-claude")).to_have_count(0)
    rows = page.locator("#agent-tokens .agent-token")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("cloud agent ·")
    row = calls.on_loop(calls.state.store.agent_token_for_device, "phone-chat")
    assert row is not None and row.is_cloud
    _revoke_all(calls)
    _admin(calls, False)


def test_a_rooms_wake_settings_close_it_to_cloud_agents_only_while_the_admin_has_them_on(
    ui: UI,
    calls: InProcBroker,  # noqa: F811
) -> None:
    """With the admin's switch off, Wake settings has no Cloud agents box. On, the box is there, ticked
    (a room is open by default, #1077), with its hint; unticking it and Save types the person's own command,
    the room's log names who did it, and a second page sees the box unticked. On a phone the dialog with the
    box stays inside the screen. Fails if the box is offered while they are off, a new room shows closed, or
    the box doesn't follow the room."""
    _admin(calls, False)
    assert _post(calls, "/api/rooms", {"name": "#handoff"}).status_code == 200
    page = _open(ui, calls, room="handoff")
    dialog = page.locator("#app-dialog")
    page.get_by_role("button", name="Wake settings").click()
    expect(dialog.get_by_label("Quiet room")).to_be_visible()
    expect(dialog.get_by_label("Cloud agents may join")).to_have_count(0)
    page.keyboard.press("Escape")

    _admin(calls, True)
    page = _open(ui, calls, room="handoff")
    dialog = page.locator("#app-dialog")
    page.get_by_role("button", name="Wake settings").click()
    box = dialog.get_by_label("Cloud agents may join")
    expect(box).to_be_checked()
    expect(box).to_have_attribute("aria-describedby", "app-dialog-cloud-hint")
    box.uncheck()
    dialog.get_by_role("button", name="Save").click()
    expect(page.locator("#log")).to_contain_text("alice turned off cloud agents")
    room = calls.on_loop(calls.state.store.get_room, "#handoff")
    assert room is not None and room.cloud_agents is False

    other = _open(ui, calls, room="handoff")
    other.get_by_role("button", name="Wake settings").click()
    expect(other.locator("#app-dialog").get_by_label("Cloud agents may join")).not_to_be_checked()
    other.keyboard.press("Escape")

    phone = _open(ui, calls, room="handoff", **PHONE)
    tap_more(phone, "Wake settings")
    expect(phone.locator("#app-dialog").get_by_label("Cloud agents may join")).to_be_visible()
    rect = phone.locator("#app-dialog").bounding_box()
    assert rect is not None and rect["x"] >= 0 and rect["x"] + rect["width"] <= PHONE["viewport"]["width"]
    assert phone.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
    _admin(calls, False)
