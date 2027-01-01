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
from ui_world import UIWorld, next_frames, wait_js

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
    sideways, and each colour and button is at least 44 px. The line that says the look is for every room is
    whole, in the window, and in the dialog's accessible description. Fails if the eight swatches don't wrap,
    a target shrinks on touch, or the line is missing, cut or not read with the dialog."""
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
    note = page.locator("#app-dialog-note")
    expect(note).to_have_text("Shown in every room this agent is in.")
    expect(note).to_be_in_viewport(ratio=1)
    said = re.compile("Shown in every room this agent is in")
    expect(page.locator("#app-dialog")).to_have_accessible_description(said)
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


def test_a_look_set_in_one_room_changes_the_tiles_of_another_live(ui: UI, world: UIWorld) -> None:
    """#1281: a look is the agent's in every room. A page reading room A, scrolled to the top with the
    composer focused, gets a look an admin sets in room B's dialog: its lines, reply preview, Members,
    pins and Inspector change, nothing scrolls and the focus stays. A page on a room the agent has left, and
    Home, change too. Cleared in B, A loses it. Fails if only the room it was set in changes."""
    name, a, b, left = "wanderer", "look-two-a", "look-two-b", "look-two-left"
    for room in (a, b, left):
        world.create_room(room)
        world.add_agents(f"#{room}", (name,))
    first = world.agent_say(f"#{a}", name, "Report 0: the build is green.")
    for n in range(1, 30):
        world.agent_say(f"#{a}", name, f"Report {n}: the build is green.")
    world.agent_say(f"#{a}", name, "As I said at the start.", reply_to=first)
    world.agent_say(f"#{b}", name, "Report from the second room.")
    world.agent_say(f"#{left}", name, "Report before I left.")
    world.command(a, f"/pin {first}")
    for room in (a, b, left):
        world.set_member_harness(f"#{room}", name, "codex")
    world.command(left, f"/remove {name}")

    here = ui.open(a)
    gone = ui.open(left)
    home = ui.open(a)
    home.click("#home-nav")
    home_tile = home.locator("#home li", has_text=name).locator(".avatar:not(.look-badge)").first
    expect(home_tile).to_have_class(re.compile(r"\bh-codex\b"))
    open_details(here, name)
    member, _ = tiles(here, name)
    lines = here.locator(f'#log .line.k-chat[data-from^="{name}"] > .avatar')
    preview = here.locator("#log .reply-to .avatar")
    inspector = here.locator("#insp-body .avatar.lg").first
    left_line = gone.locator(f'#log .line.k-chat[data-from^="{name}"] > .avatar')
    expect(here.locator(f'#log .line.k-chat[data-from^="{name}"]')).to_have_count(31)
    expect(lines.first).to_have_class("avatar h-codex")
    expect(left_line).to_have_class("avatar h-codex")
    here.locator("#log").hover()
    here.evaluate("document.getElementById('log').scrollTop = 0")
    wait_js(here, "() => document.getElementById('log').scrollTop === 0")
    here.locator("#input").focus()

    there = ui.open(b)
    open_look(there, name)
    there.get_by_role("radio", name="Teal").check()
    there.locator("#app-dialog-look-letters").fill("WD")
    there.locator("#app-dialog-look-letters").press("Enter")
    expect(there.locator("#app-dialog")).to_be_hidden()

    for tile in (member, lines.first, lines.last, inspector, left_line):
        expect(tile).to_have_class(re.compile(r"\blook c-teal\b"))
    expect(preview).to_have_class("avatar look c-teal mini")
    expect(home_tile).to_have_class(re.compile(r"\blook c-teal\b"))
    here.click("#pins-toggle")
    expect(here.locator("#pins-list .avatar")).to_have_class("avatar look c-teal mini")
    here.click("#pins-toggle")
    here.locator("#input").focus()
    wait_js(here, "() => document.getElementById('log').scrollTop === 0")

    assert world.web is not None
    path = f"/api/rooms/{b}/members/{name}/look"
    assert world.web.delete(path, headers=world.broker.write_headers()).status_code == 200
    for tile in (member, lines.first, inspector, left_line):
        expect(tile).to_have_class(re.compile(r"\bh-codex\b"))
    expect(preview).to_have_class("avatar h-codex mini")
    expect(here.locator("#input")).to_be_focused()
    wait_js(here, "() => document.getElementById('log').scrollTop === 0")


# ------------------------------------------------------------------ the letters stay clear (F1)
# Every badge on the page against the ink of its tile's letters and against the status dot, and against the
# edges of whatever clips it. The ink is measured with the canvas at the element's own computed font: a line
# box is taller than the letters, so it would report a touch where there is none, or miss one.
BADGES = """(where) => {
  const out = { checked: 0, sizes: [], bad: [] };
  const hit = (a, b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
  const show = (r) => [r.left, r.top, r.right, r.bottom].map((n) => Math.round(n * 10) / 10).join(',');
  const canvas = document.createElement('canvas').getContext('2d');
  for (const tile of document.querySelectorAll(where + ' .avatar.look:not(.mini)')) {
    const badge = tile.querySelector('.look-badge');
    const span = tile.querySelector('.look-letters');
    if (!badge || !tile.getClientRects().length) continue;
    const text = span.firstChild;
    const cs = getComputedStyle(span);
    canvas.font = `${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
    const m = canvas.measureText(text.textContent);
    const mark = document.createElement('i');
    mark.style.cssText = 'display:inline-block;width:0;height:0';
    span.appendChild(mark);
    const base = mark.getBoundingClientRect().top;
    const range = document.createRange();
    range.selectNodeContents(text);
    const x = range.getBoundingClientRect().left;
    mark.remove();
    const ink = { left: x - m.actualBoundingBoxLeft, right: x + m.actualBoundingBoxRight,
                  top: base - m.actualBoundingBoxAscent, bottom: base + m.actualBoundingBoxDescent };
    const bs = getComputedStyle(badge);
    const grow = bs.outlineStyle === 'none' ? 0 : parseFloat(bs.outlineWidth) + parseFloat(bs.outlineOffset);
    const r = badge.getBoundingClientRect();
    const box = { left: r.left - grow, top: r.top - grow, right: r.right + grow, bottom: r.bottom + grow };
    const t = tile.getBoundingClientRect();
    const size = Math.round(t.width);
    out.checked += 1;
    if (!out.sizes.includes(size)) out.sizes.push(size);
    const say = (what) => out.bad.push(`${text.textContent} ${size}px: ${what}`);
    if (range.getClientRects().length !== 1) say('the letters wrap onto two lines');
    if (hit(box, ink)) say(`badge ${show(box)} over letters ${show(ink)}`);
    const dot = tile.querySelector('.dot');
    if (dot && hit(box, dot.getBoundingClientRect())) say('badge over the status dot');
    for (let up = tile.parentElement; up; up = up.parentElement) {
      const s = getComputedStyle(up);
      if (s.overflowX === 'visible' && s.overflowY === 'visible') continue;
      const c = up.getBoundingClientRect();
      const seen = t.top >= c.top && t.bottom <= c.bottom;  // a tile scrolled out is not "cut"
      if (box.left < c.left || box.right > c.right || (seen && (box.top < c.top || box.bottom > c.bottom))) {
        say(`badge ${show(box)} cut by ${up.id || up.className} ${show(c)}`);
      }
    }
  }
  return out;
}"""


# nothing that ends is still moving: the Inspector slides in from the window's edge, and a phone's sheets rise
STILL = """() => document.getAnimations().every((a) => a.playState !== 'running'
  || a.effect.getComputedTiming().iterations === Infinity)"""


def badges(page: Page, where: str) -> dict[str, Any]:
    """What ``BADGES`` finds under ``where``, once its first badge is on the page and in its place. (Measured
    while the Inspector was still sliding in, the badge was outside the window, and so "cut".)"""
    expect(page.locator(f"{where} .avatar.look:not(.mini) .look-badge").first).to_be_visible()
    wait_js(page, STILL)
    got: dict[str, Any] = page.evaluate(BADGES, where)
    assert got["checked"], (where, got)
    return got


@pytest.mark.parametrize("phone", [False, True], ids=["desktop-light", "phone-dark"])
def test_the_harness_badge_is_clear_of_the_letters(ui: UI, world: UIWorld, phone: bool) -> None:
    """The letters are the point of a look, so the badge in the corner must not cross their ink: on the log's
    tiles (32 px, 28 on a phone), Members' (with its status dot), the Inspector's 40 px one and the dialog's
    preview, at the Default and Larger text sizes, with the widest letters. Nor may the log, the pane or the
    dialog cut the badge off. Fails with a badge big or close enough to cover part of a letter."""
    room = "look-badge-" + ("phone" if phone else "desk")
    world.create_room(room)
    agents = (("wide-one", "WW", "codex"), ("wide-two", "DW", "claude"), ("narrow", "R1", "cursor"))
    world.add_agents(f"#{room}", tuple(a[0] for a in agents))
    for name, _, _ in agents:
        world.agent_say(f"#{room}", name, "Done: the build is green.")
    for name, letters, harness in agents:
        world.set_member_harness(f"#{room}", name, harness)
        world.put(f"/api/rooms/{room}/members/{name}/look", {"color": "teal", "letters": letters})
    found: dict[str, dict[str, Any]] = {}
    sizes: dict[str, set[int]] = {}
    for size in ("default", "larger"):
        world.put("/api/me/preferences", {"text_size": size})
        page = ui.open(room, **(PHONE if phone else {}), color_scheme="dark" if phone else "light")
        expect(page.locator("#log .avatar.look")).to_have_count(3)
        found[f"{size} #log"] = badges(page, "#log")
        page.locator("#input").fill("@")
        found[f"{size} #mentions"] = badges(page, "#mentions")
        page.locator("#input").fill("")
        if phone:
            page.click("#buddy-toggle")
        found[f"{size} #buddy-list"] = badges(page, "#buddy-list")
        page.click('#buddy-list .member[data-name="wide-one"] .m-open')
        expect(page.locator("#insp-name")).to_contain_text("wide-one")
        found[f"{size} #insp-body"] = badges(page, "#insp-body")
        page.click("#insp-look")
        found[f"{size} #app-dialog"] = badges(page, "#app-dialog")
        page.click("#app-dialog-cancel")
        for box in ("#home", "#usage"):  # the lists that fold rooms, and Home's cards
            page.goto(page.url.split("#")[0] + "#/" + box[1:])
            page.reload()
            found[f"{size} {box}"] = badges(page, box)
        assert [found[f"{size} {w}"]["checked"] for w in ("#log", "#mentions", "#buddy-list")] == [3, 3, 3]
        sizes[size] = {n for where, got in found.items() if where.startswith(size) for n in got["sizes"]}
    bad = [f"{where} {line}" for where, got in found.items() for line in got["bad"]]
    assert not bad, "\n".join(bad)
    for seen in sizes.values():
        assert seen >= ({28, 40} if phone else {32, 40}), sizes


def test_the_colour_heading_reads_as_the_letters_label_does(ui: UI, world: UIWorld) -> None:
    """ "Colour" and "Letters" each head a control, so they are written alike. Fails if the fieldset's legend
    keeps the browser's regular weight and size."""
    room = "look-legend"
    a_room(world, room)
    page = ui.open(room)
    open_details(page, "dispatch-linux")
    page.click("#insp-look")
    expect(page.locator("#app-dialog .look-colors legend")).to_be_visible()
    style = (
        "s => { const c = getComputedStyle(document.querySelector(s)); return [c.fontWeight, c.fontSize]; }"
    )
    label = page.evaluate(style, '#app-dialog label[for="app-dialog-look-letters"]')
    assert page.evaluate(style, "#app-dialog .look-colors legend") == label


# ------------------------------------------------------------------ one request, one dialog (F3, F4)
def hold_look(page: Page) -> list[Any]:
    """Keep every request to a look's route waiting; the test lets each one go."""
    held: list[Any] = []
    page.route(re.compile(r"/members/[^/]+/look$"), lambda route: held.append(route))
    return held


def refuse(route: Any) -> None:
    route.fulfill(status=400, json={"error": "bad_look", "message": "That look was refused."})


def expected_refusal(ui: UI) -> None:
    """The browser logs the refused request itself; drop that one line, and only that one."""
    ui.problems[:] = [p for p in ui.problems if not ("status of 400" in p and "/look" in p)]


def open_look(page: Page, name: str) -> Any:
    open_details(page, name)
    page.click("#insp-look")
    dialog = page.locator("#app-dialog")
    expect(dialog.locator("h2")).to_have_text(f"Look of {name}")
    return dialog


@pytest.mark.parametrize("refused", [False, True], ids=["saved", "refused"])
def test_a_late_answer_leaves_the_next_dialog_alone(ui: UI, world: UIWorld, refused: bool) -> None:
    """Save on a slow connection, Cancel, open another dialog and type: the first request's answer must not
    close it, saved or refused, and a refusal is still said, as a line in the log. Fails if the answer closes
    whatever ``#app-dialog`` shows, or a refusal is written into the dialog that is gone."""
    room = "look-late-" + ("no" if refused else "yes")
    a_room(world, room)
    page = ui.open(room)
    held = hold_look(page)
    dialog = open_look(page, "dispatch-linux")
    page.click("#app-dialog-action")
    wait_js(page, "() => document.getElementById('app-dialog-action').disabled")
    page.click("#app-dialog-cancel")
    expect(dialog).to_be_hidden()
    page.click("#room-title-button")
    name = page.locator("#app-dialog-name")
    name.fill("half-typed-name")
    assert len(held) == 1
    with page.expect_event("requestfinished", lambda r: r.url.endswith("/look")):
        refuse(held[0]) if refused else held[0].continue_()
    if refused:
        expect(page.locator("#log .line.local.error")).to_contain_text("That look was refused.")
        expect(page.locator("#log .line.local.error")).to_contain_text("dispatch-linux")
        expected_refusal(ui)
    else:
        expect(page.locator("#log .avatar.look").first).to_be_visible()  # its frame is in
        next_frames(page)  # and the page has run what the answer's arrival queued
    expect(dialog).to_be_visible()
    expect(name).to_have_value("half-typed-name")


@pytest.mark.parametrize("pressed", ["app-dialog-action", "app-dialog-look-clear"])
def test_one_request_at_a_time_and_the_focus_comes_back(ui: UI, world: UIWorld, pressed: str) -> None:
    """While Save or the clear button's request runs both are off, so neither a second click nor Enter in
    Letters sends another, and after a refusal the focus is back on the button that was pressed. Fails if only
    Save is turned off, or the focus is left on the page's body."""
    room = "look-once-" + pressed.rsplit("-", 1)[1]
    a_room(world, room)
    world.put(f"/api/rooms/{room}/members/dispatch-linux/look", {"color": "teal", "letters": "DL"})
    page = ui.open(room)
    held = hold_look(page)
    open_look(page, "dispatch-linux")
    page.locator(f"#{pressed}").focus()
    page.keyboard.press("Enter")
    expect(page.locator("#app-dialog-action")).to_be_disabled()
    expect(page.locator("#app-dialog-look-clear")).to_be_disabled()
    expect(page.locator("#app-dialog-cancel")).to_be_enabled()
    for other in ("#app-dialog-action", "#app-dialog-look-clear"):
        page.locator(other).dispatch_event("click")
    page.locator("#app-dialog-look-letters").press("Enter")
    page.evaluate("document.activeElement.blur()")  # the focus on no control, as a disabled button leaves it
    next_frames(page)
    assert len(held) == 1, [r.request.method for r in held]
    refuse(held[0])
    expect(page.locator("#app-dialog .app-dialog-error")).to_have_text("That look was refused.")
    expect(page.locator(f"#{pressed}")).to_be_focused()
    expect(page.locator("#app-dialog-action")).to_be_enabled()
    expect(page.locator("#app-dialog-look-clear")).to_be_enabled()
    page.keyboard.press("Escape")
    expect(page.locator("#app-dialog")).to_be_hidden()
    expected_refusal(ui)


# ------------------------------------------------------------------ Usage, and a search result (F5, F6, F9)
def test_usage_wears_the_agents_look_in_both_lists_and_follows_a_change(ui: UI, world: UIWorld) -> None:
    """Usage folds one agent's rooms into one row, in Agents and in Reviews. The row wears the agent's look,
    set through either room, and a change made while the page is open shows at once. Fails if the rows drop
    the look, keep one room's, or wait for the next visit."""
    name = "usage-twin"
    rooms = ("look-usage-a", "look-usage-b")
    for room in rooms:
        world.create_room(room)
        world.add_agents(f"#{room}", (name,))
        world.agent_say(f"#{room}", name, "Done: the build is green.")
        world.agent_call(f"#{room}", name, "review", action="open",
                         url="https://example.com/shop/pull/7", head="4f2c9e1a7b30")  # fmt: skip
        world.agent_call(f"#{room}", name, "review", action="raise", title="Discount after tax")
        world.set_member_harness(f"#{room}", name, "codex")
    a, b = (f"/api/rooms/{room}/members/{name}/look" for room in rooms)
    world.put(a, {"color": "teal", "letters": "UT"})
    page = ui.open(rooms[0])
    page.click("#usage-nav")
    tiles_on_usage = [
        page.locator(f"#{box} li", has_text=name).locator(".avatar:not(.look-badge)")
        for box in ("usage-agents", "usage-reviews")
    ]

    def wear(cls: str) -> None:
        for tile in tiles_on_usage:
            expect(tile).to_have_class(cls)

    wear("avatar look c-teal")
    world.put(b, {"color": "pink", "letters": "UT"})  # through the other room: the one look changes
    wear("avatar look c-pink")
    assert world.web is not None
    assert world.web.delete(a, headers=world.broker.write_headers()).status_code == 200
    wear("avatar h-codex")
    world.put(b, {"color": "teal", "letters": "UT"})
    wear("avatar look c-teal")
    page.reload()
    expect(page.locator("#st-conn")).to_have_text("Connected")
    wear("avatar look c-teal")  # as a fresh load draws it too


def test_usage_keeps_the_readers_place_when_a_look_changes(ui: UI, world: UIWorld) -> None:
    """A changed look draws Usage again. A reader who pressed Last 7 days and scrolled down with the wheel
    still has the focus on that button, out of sight: the page stays where they are, and the focus stays on
    the button. Fails if putting the focus back scrolls to it."""
    room, name = "look-usage-scroll", "usage-reader"
    world.create_room(room)
    world.add_agents(f"#{room}", (name,))
    world.agent_say(f"#{room}", name, "Done: the build is green.")
    world.set_member_harness(f"#{room}", name, "codex")
    page = ui.open(room)
    page.set_viewport_size({"width": 1280, "height": 420})
    page.click("#usage-nav")
    week = page.locator('#usage .usage-switch-btn[data-period="week"]')
    tile = page.locator("#usage-agents li", has_text=name).locator(".avatar:not(.look-badge)")
    expect(tile).to_have_class("avatar h-codex")
    week.click()
    expect(week).to_be_focused()
    page.mouse.move(700, 300)
    page.mouse.wheel(0, 260)
    wait_js(page, "() => document.getElementById('usage').scrollTop === 260")
    expect(week).not_to_be_in_viewport()
    world.put(f"/api/rooms/{room}/members/{name}/look", {"color": "teal", "letters": "UR"})
    expect(tile).to_have_class("avatar look c-teal")
    assert page.evaluate("() => document.getElementById('usage').scrollTop") == 260
    expect(week).to_be_focused()


def test_a_window_around_a_search_result_keeps_a_changed_look(ui: UI, world: UIWorld) -> None:
    """A search hit opens the room around it, from a copy of the messages of its own. A look changed or
    cleared then must hold when the page draws that window again (focus mode on and off redraws it). Fails if
    only the live log's copy is updated."""
    room = "look-around"
    world.create_room(room)
    world.add_agents(f"#{room}", ("dispatch-linux",))
    world.agent_say(f"#{room}", "dispatch-linux", "the quokka migration is finished")
    world.set_member_harness(f"#{room}", "dispatch-linux", "codex")
    path = f"/api/rooms/{room}/members/dispatch-linux/look"
    world.put(path, {"color": "teal", "letters": "DL"})
    page = ui.open(room)
    page.locator("#search-input").fill("quokka")
    page.locator("#search-results .search-hit").first.click()
    expect(page.locator("#banner-around")).to_be_visible()
    member, line = tiles(page, "dispatch-linux")
    expect(line).to_have_class("avatar look c-teal")
    for body, cls in (({"color": "pink", "letters": "DL"}, "avatar look c-pink"), (None, "avatar h-codex")):
        if body:
            world.put(path, body)
        else:
            assert world.web is not None
            assert world.web.delete(path, headers=world.broker.write_headers()).status_code == 200
        expect(member).to_have_class(cls)
        expect(line).to_have_class(cls)
        for _ in range(2):
            page.click("#focus-toggle")
        expect(page.locator("#focus-toggle")).to_have_attribute("aria-pressed", "false")
        expect(page.locator("#banner-around")).to_be_visible()
        expect(line).to_have_class(cls)


# ------------------------------------------------------------------ forced colours (F7)
def test_the_colours_and_the_choice_show_in_forced_colours(ui: UI, world: UIWorld) -> None:
    """With forced colours (Windows high contrast) the eight swatches keep their own colours, the chosen one
    has an outline the others don't, and the focused one has another, told apart from it. Fails if the browser
    paints every radio alike and drops the shadow that showed the choice."""
    room = "look-forced"
    a_room(world, room)
    page = ui.open(room)
    page.emulate_media(forced_colors="active")
    open_look(page, "dispatch-linux")
    swatches = """() => [...document.querySelectorAll('.look-swatch input')].map((e) => {
      const s = getComputedStyle(e), l = getComputedStyle(e.parentElement);
      const line = (c) => c.outlineStyle === 'none' ? 'none' : `${c.outlineStyle} ${c.outlineColor}`;
      return { fill: s.backgroundColor, ring: line(s), around: line(l), shadow: s.boxShadow,
               on: e.checked, focus: e === document.activeElement };
    })"""
    page.keyboard.press("ArrowRight")  # the keyboard's focus and the choice move together
    expect(page.get_by_role("radio", name="Teal")).to_be_focused()
    got = page.evaluate(swatches)
    assert len({s["fill"] for s in got}) == 8, got
    chosen = [s for s in got if s["on"]]
    others = [s for s in got if not s["on"]]
    assert len(chosen) == 1 and chosen[0]["ring"] != "none", got
    assert {s["ring"] for s in others} == {"none"}, got
    assert chosen[0]["around"] not in ("none", chosen[0]["ring"]), got  # the focus, in another colour
    assert {s["around"] for s in others} == {"none"}, got
    page.keyboard.press("Tab")  # the focus leaves the choice: its ring stays, the focus's goes
    got = page.evaluate(swatches)
    assert [s["ring"] != "none" for s in got] == [s["on"] for s in got], got
    assert {s["around"] for s in got} == {"none"}, got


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
    """The admin's details of an agent have Change look… and Change picture…; bob's, of the same agent, have
    neither. Fails if a button is drawn for everyone."""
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
        expect(page.locator("#insp-picture")).to_have_count(count)  # nor Change picture… (#1281)
