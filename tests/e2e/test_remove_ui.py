"""Remove for every agent, and no Kick (#1181, DESIGN.md §28, §49.14), on the real page.

A connected agent's Remove is ``/remove``: it leaves the room and may join again. A not-connected agent's is
the route it always had. Desktop and phone. Marker ``e2e``.
"""

from __future__ import annotations

import re
import secrets
import shutil
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import PHASE_REPORTS, sanitize_env
from playwright.sync_api import Browser, expect
from test_web_ui import PHONE, UI
from ui_world import UIWorld

pytestmark = pytest.mark.e2e

HOUR = 3600.0


@pytest.fixture(scope="module")
def world(playwright: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[UIWorld]:
    """One seeded broker for this module. ``playwright`` starts first, under the real home."""
    with pytest.MonkeyPatch.context() as mp:
        sanitize_env(mp, tmp_path_factory)
        w = UIWorld().start()
        try:
            yield w
        finally:
            w.stop()


@pytest.fixture
def ui(browser: Browser, world: UIWorld, request: pytest.FixtureRequest) -> Iterator[UI]:
    u = UI(browser, world)
    shutil.rmtree(u.artifacts_dir(request.node.nodeid), ignore_errors=True)
    yield u
    reports = request.node.stash.get(PHASE_REPORTS, {})
    failed = any(r.failed for r in reports.values()) or bool(u.problems)
    u.finish(failed, request.node.nodeid)
    if u.problems:
        pytest.fail("the browser reported problems:\n  " + "\n  ".join(u.problems), pytrace=False)


def room_with_a_live_and_a_gone_agent(ui: UI) -> str:
    """A room of its own with ``gone-1`` last heard of two days ago (not connected) and ``live-1``."""
    room = "rm-" + secrets.token_hex(3)
    ui.world.create_room(f"#{room}")
    ui.world.add_agents(f"#{room}", ("gone-1", "live-1"))
    ui.world.set_member_heard(f"#{room}", "gone-1", 48 * HOUR)
    return room


def open_member(page: Any, name: str, phone: bool) -> None:
    """Open an agent's Inspector from Members, which is a sheet on a phone."""
    if phone and not page.locator("#scrim").is_visible():  # the sheet is open when its scrim is up
        page.click("#buddy-toggle")
    row = page.locator(f'#buddy-list .member[data-name="{name}"]')
    if name.startswith("gone") and row.count() == 0:
        page.click("#nc-group")  # a not-connected agent is in the closed group
    row.click()
    expect(page.locator("#insp-name")).to_contain_text(name)


@pytest.mark.parametrize("phone", [False, True], ids=["desktop", "phone"])
def test_remove_shows_for_a_connected_and_a_not_connected_agent_and_kick_nowhere(ui: UI, phone: bool) -> None:
    """Both agents' Inspectors have a Remove button named for the agent and neither has Kick, and the
    command palette lists /remove and no /kick. Fails if a connected agent has no Remove (it only had Kick
    before #1181), or Kick is anywhere on the page."""
    room = room_with_a_live_and_a_gone_agent(ui)
    page = ui.open(room, **(PHONE if phone else {}))
    for name in ("live-1", "gone-1"):
        open_member(page, name, phone)
        expect(page.locator("#insp-remove")).to_have_text(f"Remove {name}")
        expect(page.locator("#insp-kick")).to_have_count(0)
        expect(page.get_by_text(re.compile(r"\bkick\b", re.I))).to_have_count(0)
        page.click("#insp-back")
    if phone:
        page.keyboard.press("Escape")  # the Members sheet closes
        expect(page.locator("#scrim")).to_be_hidden()
    page.click("#input")
    page.keyboard.type("/")
    palette = page.locator("#palette")
    expect(palette).to_be_visible()
    expect(palette).to_contain_text("/remove")
    expect(palette).not_to_contain_text("/kick")


@pytest.mark.parametrize("phone", [False, True], ids=["desktop", "phone"])
def test_removing_a_connected_agent_takes_it_out_of_members(ui: UI, phone: bool) -> None:
    """Remove on a live agent asks first, then the agent is out of Members and the other stays, and the
    log says who removed it. Fails if the button does nothing, removes the wrong agent, or skips the ask."""
    room = room_with_a_live_and_a_gone_agent(ui)
    page = ui.open(room, **(PHONE if phone else {}))
    open_member(page, "live-1", phone)
    page.click("#insp-remove")
    expect(page.locator("#app-dialog-title")).to_have_text(f"Remove live-1 from #{room}?")
    page.click("#app-dialog-action")
    expect(page.locator('#buddy-list .member[data-name="live-1"]')).to_have_count(0)
    expect(page.locator("#nc-group")).to_contain_text("Not connected (1)")
    expect(page.locator("#log")).to_contain_text("live-1 was removed by")
