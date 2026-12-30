"""An agent's colour and letters in a real browser (#1281, DESIGN.md §29.12): an admin picks them by keyboard
from the agent's details, every tile of that agent wears them with its harness's icon in the corner, on that
page and on every other one without a reload, and clearing brings the icon back. A person who is not an admin
has no button, and the dialog fits a phone at the Larger text size.

Marker ``e2e``; the ``UI`` class of tests/e2e/test_web_ui.py fails a test on a console error, a page error
or a CSP violation. Each test makes rooms and agents of its own."""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterator
from typing import Any, NamedTuple

import httpx
import pytest
from conftest import InProcBroker, make_tmp_home, sanitize_env
from fakes import pictures
from playwright.sync_api import Browser, Page, expect
from test_private_rooms_ui import person_cookie
from test_web_ui import PHASE_REPORTS, PHONE, UI
from ui_world import UIWorld, wait_js

from switchboard.broker.auth import WebOrigin

pytestmark = pytest.mark.e2e

ADMIN_PW = "correct horse battery"


@pytest.fixture(scope="module")
def world(playwright: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[UIWorld]:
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
    assert world.web is not None
    world.web.delete("/api/agent-icons/codex", headers=world.broker.write_headers())
    world.put("/api/me/preferences", {"text_size": "default"})
    if u.problems:
        pytest.fail("the browser reported problems:\n  " + "\n  ".join(u.problems), pytrace=False)


def a_room(world: UIWorld, room: str, lines: int = 1, pinned: bool = False) -> None:
    """A room with a Codex agent ``dispatch-linux`` that has said something, and another agent. The stand-in
    says its lines first: once it is a Codex session it makes no more calls."""
    world.create_room(room)
    world.add_agents(f"#{room}", ("dispatch-linux", "plain-bot"))
    said = [f"Report {n}: the build is green." for n in range(lines)]
    ids = [world.agent_say(f"#{room}", "dispatch-linux", text) for text in said]
    if pinned:
        world.command(room, f"/pin {ids[-1]}")
    world.set_member_harness(f"#{room}", "dispatch-linux", "codex")


def open_details(page: Page, name: str, phone: bool = False) -> None:
    if phone:
        page.click("#buddy-toggle")
    # the name's button, not the row's middle, where an approval flag may sit
    page.click(f'#buddy-list .member[data-name="{name}"] .m-open')
    expect(page.locator("#insp-name")).to_contain_text(name)


def tiles(page: Page, name: str) -> tuple[Any, Any]:
    """The agent's tile in Members and on its last line of the log."""
    member = page.locator(f'#buddy-list .member[data-name="{name}"] > .avatar')
    line = page.locator(f'#log .line.k-chat[data-from^="{name}"] > .avatar').last
    return member, line


def test_an_admin_sets_it_by_keyboard_a_second_page_follows_and_clearing_brings_the_icon_back(
    ui: UI, world: UIWorld
) -> None:
    """#1281: Change look… opens with the letters from the name and a free colour; the arrows pick another,
    Enter saves and the focus is back on the button; a page already open shows the new tile on its lines,
    pins and Members without a reload and without moving; the harness's uploaded icon shows in the badge; a
    refusal stays in the dialog, Esc leaves it, and "Use the Codex icon" brings the built-in tile back."""
    room = "look-keys"
    a_room(world, room, lines=30, pinned=True)
    page = ui.open(room)
    other = ui.open(room)
    member, line = tiles(other, "dispatch-linux")
    expect(line).to_have_class("avatar h-codex")
    other.locator("#log").hover()
    other.evaluate("document.getElementById('log').scrollTop = 0")
    open_details(page, "dispatch-linux")
    button = page.locator("#insp-look")
    button.focus()
    page.keyboard.press("Enter")
    dialog = page.locator("#app-dialog")
    expect(dialog.locator("h2")).to_have_text("Look of dispatch-linux")
    letters = dialog.locator("#app-dialog-look-letters")
    expect(letters).to_have_value("DL")
    expect(dialog.get_by_role("radio", name="Blue")).to_be_focused()
    expect(dialog.locator("#app-dialog-look-clear")).to_have_count(0)
    page.keyboard.press("ArrowRight")
    expect(dialog.get_by_role("radio", name="Teal")).to_be_checked()
    page.keyboard.press("Tab")
    expect(letters).to_be_focused()
    page.keyboard.press("Control+a")
    page.keyboard.type("qz")
    expect(dialog.locator(".look-preview .avatar.look.c-teal .look-letters")).to_have_text("QZ")
    expect(dialog.locator(".look-preview .look-badge.h-codex")).to_have_count(1)
    page.keyboard.press("Enter")
    expect(dialog).to_be_hidden()
    expect(button).to_be_focused()

    for tile in (member, line, other.locator("#pins-toggle")):
        expect(tile).to_be_visible()
    for tile in (member, line):
        expect(tile).to_have_class("avatar look c-teal")
        expect(tile.locator(".look-letters")).to_have_text("QZ")
        expect(tile.locator(".look-badge.h-codex")).to_have_count(1)
    other.click("#pins-toggle")
    expect(other.locator("#pins-list .avatar.look.c-teal.mini")).to_have_count(1)
    expect(other.locator("#pins-list .look-badge")).to_have_count(0)
    other.click("#pins-toggle")
    wait_js(other, "() => document.getElementById('log').scrollTop === 0")

    assert world.web is not None
    headers = {**world.broker.write_headers(), "Content-Type": "image/png"}
    data = pictures.png(64, 64, (30, 160, 60, 255))
    assert world.web.put("/api/agent-icons/codex/light", content=data, headers=headers).status_code == 200
    badge = line.locator(".look-badge")
    expect(badge).to_have_css("background-image", re.compile(r"/api/agent-icons/codex/light\?v="))

    button.click()
    expect(letters).to_have_value("QZ")
    letters.fill("!!")
    letters.press("Enter")
    expect(dialog.get_by_role("alert")).to_contain_text("Letters: one or two of A to Z or 0 to 9.")
    expect(dialog).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(button).to_be_focused()
    expect(line).to_have_class("avatar look c-teal")

    button.click()
    dialog.get_by_role("button", name="Use the Codex icon").click()
    expect(dialog).to_be_hidden()
    for tile in (member, line):
        expect(tile).to_have_class("avatar h-codex")
        expect(tile.locator(".look-badge")).to_have_count(0)


def test_the_dialog_fits_a_phone_at_the_larger_text_size(ui: UI, world: UIWorld) -> None:
    """At 390 px and Larger the dialog is inside the window with Save and Cancel in view, nothing scrolls
    sideways, and each colour and button is at least 44 px. Fails if the eight swatches don't wrap, or a
    target shrinks on touch."""
    room = "look-phone"
    a_room(world, room)
    world.put("/api/me/preferences", {"text_size": "larger"})
    assert world.web is not None
    path = f"/api/rooms/{room}/members/dispatch-linux/look"
    world.put(path, {"color": "olive", "letters": "DL"})
    page = ui.open(room, **PHONE)
    open_details(page, "dispatch-linux", phone=True)
    page.click("#insp-look")
    expect(page.locator("#app-dialog-look-letters")).to_be_visible()
    wait_js(
        page,
        """() => {
          const d = document.getElementById('app-dialog');
          const inside = (e) => { const r = e.getBoundingClientRect();
            return r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight; };
          const big = (e) => { const r = e.getBoundingClientRect(); return r.width >= 44 && r.height >= 44; };
          const buttons = ['app-dialog-action', 'app-dialog-cancel', 'app-dialog-look-clear']
            .map((i) => document.getElementById(i));
          const swatches = [...d.querySelectorAll('.look-swatch')];
          const f = d.querySelector('form');
          return inside(d) && swatches.length === 8 && swatches.every(big) && buttons.every(big)
            && buttons.every(inside) && f.scrollWidth <= f.clientWidth;
        }""",
    )


# ------------------------------------------------------------------ a person who is not an admin
class Hosted(NamedTuple):
    broker: InProcBroker
    admin: str
    bob: str


@pytest.fixture(scope="module")
def hosted(playwright: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Hosted]:
    """A hosted broker: the admin with a password, bob who signs in, #build with one agent."""
    with pytest.MonkeyPatch.context() as mp:
        sanitize_env(mp, tmp_path_factory)
        home = make_tmp_home()
        b = InProcBroker(home, web_origin=lambda port: WebOrigin.parse(f"http://sb.localhost:{port}")).start()

        def seed() -> None:
            s = b.state.store
            room = b.state.service.create_room("#build")
            p = s.upsert_participant("codex", "codex@laptop:s1", host="laptop", status="idle")
            s.create_membership(room.id, p.id, "helper")

        b.on_loop(seed)
        origin = b.state.web_origin.origin
        one_time = b.paths.test_claim_link.read_text().strip().split("#t=", 1)[1]
        h = {"Origin": origin, "X-Switchboard": "1"}
        with httpx.Client(base_url=origin, headers=h) as c:
            signed = c.post("/api/signin/password", json={"name": "admin", "password": one_time})
            assert signed.status_code == 200, signed.text
            assert c.post("/api/setup/password", json={"password": ADMIN_PW}).status_code == 200
            admin = c.cookies.get("switchboard_session")
        assert admin
        try:
            yield Hosted(b, admin, person_cookie((b, admin), "bob"))
        finally:
            b.stop()
            shutil.rmtree(home, ignore_errors=True)


@pytest.fixture
def hosted_ui(browser: Browser, request: pytest.FixtureRequest) -> Iterator[UI]:
    u = UI(browser, None)  # type: ignore[arg-type]  # no seeded world: the pages are opened by hand
    shutil.rmtree(u.artifacts_dir(request.node.nodeid), ignore_errors=True)
    yield u
    reports = request.node.stash.get(PHASE_REPORTS, {})
    u.finish(any(r.failed for r in reports.values()) or bool(u.problems), request.node.nodeid)
    if u.problems:
        pytest.fail("the browser reported problems:\n  " + "\n  ".join(u.problems), pytrace=False)


def test_a_person_who_is_not_an_admin_has_no_button(hosted_ui: UI, hosted: Hosted) -> None:
    """The admin's details of an agent have Change look…; bob's, of the same agent, don't. Fails if the
    button is drawn for everyone."""
    origin = hosted.broker.state.web_origin.origin
    for cookie, count in ((hosted.admin, 1), (hosted.bob, 0)):
        ctx = hosted_ui.context()
        ctx.add_cookies([{"name": "switchboard_session", "value": cookie, "url": origin}])
        page = ctx.new_page()
        page.goto(origin + "/")
        expect(page.locator("#st-conn")).to_have_text("Connected")
        page.click('#tabs .room[data-room="#build"]')
        expect(page.locator("#room-title")).to_contain_text("build")
        open_details(page, "helper")
        expect(page.locator("#insp-catchup")).to_be_visible()
        expect(page.locator("#insp-look")).to_have_count(count)
