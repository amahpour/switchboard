"""Private rooms in the page (#74, DESIGN.md §44), on a hosted broker: the New room dialog's
Private box, the lock in the sidebar, the room's people with Add and Leave, and the admin's
list of private rooms in People. A public room lists its members, with who is here now (#354,
§63)."""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from conftest import InProcBroker, make_tmp_home, sanitize_env
from playwright.sync_api import Browser, Page, expect
from test_web_ui import PHASE_REPORTS, PHONE, UI
from ui_world import wait_js

from switchboard.broker.auth import WebOrigin

pytestmark = pytest.mark.e2e

ADMIN_PW = "correct horse battery"


@pytest.fixture(scope="module")
def hosted(playwright: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[InProcBroker, str]]:
    """A hosted broker set up through its API: the admin (alice) with a password, bob added,
    and the admin's session cookie for the pages."""
    with pytest.MonkeyPatch.context() as mp:
        sanitize_env(mp, tmp_path_factory)
        home = make_tmp_home()
        b = InProcBroker(home, web_origin=lambda port: WebOrigin.parse(f"http://sb.localhost:{port}")).start()
        b.on_loop(lambda: b.state.service.create_room("#build"))
        origin = b.state.web_origin.origin
        one_time = b.paths.test_claim_link.read_text().strip().split("#t=", 1)[1]
        h = {"Origin": origin, "X-Switchboard": "1"}
        with httpx.Client(base_url=origin, headers=h) as c:
            assert (
                c.post("/api/signin/password", json={"name": "admin", "password": one_time}).status_code
                == 200
            )
            assert c.post("/api/setup/password", json={"password": ADMIN_PW}).status_code == 200
            assert c.post("/api/people", json={"name": "bob"}).status_code == 200
            cookie = c.cookies.get("switchboard_session")
        assert cookie
        try:
            yield b, cookie
        finally:
            b.stop()
            shutil.rmtree(home, ignore_errors=True)


@pytest.fixture
def ui(browser: Browser, request: pytest.FixtureRequest) -> Iterator[UI]:
    u = UI(browser, None)  # type: ignore[arg-type]  # no seeded world: the pages are opened by hand
    shutil.rmtree(u.artifacts_dir(request.node.nodeid), ignore_errors=True)
    yield u
    reports = request.node.stash.get(PHASE_REPORTS, {})
    failed = any(r.failed for r in reports.values()) or bool(u.problems)
    u.finish(failed, request.node.nodeid)
    if u.problems:
        pytest.fail("the browser reported problems:\n  " + "\n  ".join(u.problems), pytrace=False)


def admin_page(ui: UI, hosted: tuple[InProcBroker, str], init_script: str = "", **options: Any) -> Page:
    b, cookie = hosted
    origin = b.state.web_origin.origin
    ctx = ui.context(**options)
    ctx.add_cookies([{"name": "switchboard_session", "value": cookie, "url": origin}])
    page = ctx.new_page()
    if init_script:
        page.add_init_script(init_script)
    page.goto(origin + "/")
    expect(page.locator("#st-conn")).to_have_text("Connected")
    return page


def test_a_private_room_shows_its_lock_and_its_people(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    page = admin_page(ui, hosted)
    page.click("#new-room")
    page.fill("#app-dialog-name", "secret")
    page.check("#app-dialog-private")
    page.click("#app-dialog-action")
    tab = page.locator('#tabs .room[data-room="#secret"]')
    expect(tab.locator("svg.ic-lock")).to_have_count(1)
    # the header's glyph is the lock too, once the page has opened the room: a listing the room's frame asked
    # for can draw its row first
    expect(page.locator(".head-hash path")).to_have_attribute("d", re.compile(r"^M5"))
    people = page.locator("#room-people")
    expect(people.locator(".group-label")).to_have_text("People (1) · private")
    expect(people.locator('.person-row[data-name="alice"]')).to_contain_text("Leave")
    page.click("#room-people-add")
    pick = page.locator("#app-dialog-person")
    expect(pick).to_be_focused()
    expect(pick.locator("option")).to_have_text(["bob"])
    page.click("#app-dialog-action")
    expect(people.locator(".group-label")).to_have_text("People (2) · private")
    expect(people.locator('.person-row[data-name="bob"]')).to_contain_text("Remove")
    # a public room lists its members (#354, §63), without a private room's Remove
    page.locator('#tabs .room[data-room="#build"]').click()
    expect(people.locator(".group-label")).not_to_contain_text("private")
    expect(people.locator('.person-row[data-name="alice"]')).to_contain_text("Leave")
    expect(people.locator("button", has_text="Remove")).to_have_count(0)
    expect(page.locator('#tabs .room[data-room="#build"] svg.ic-hash')).to_have_count(1)
    # the admin's list: names and people
    page.click("#open-people")
    card = page.locator("#private-rooms")
    expect(card.locator('li[data-room="#secret"]')).to_have_text("#secret · alice, bob")


# The page's second GET /api/rooms, the one its socket asks for as it opens: answered by the broker at once,
# but handed to the page only when the test calls __releaseStale(). __staleApplied turns true once the page
# has handled that listing: a timeout set when its body is read runs after loadRooms has finished with it.
HOLD_SECOND_LISTING = """
(() => {
  const real = window.fetch;
  let n = 0;
  let release;
  const gate = new Promise(function (r) { release = r; });
  window.__staleHeld = false;
  window.__staleApplied = false;
  window.__releaseStale = function () { release(); };
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : input.url;
    const method = (init && init.method) || 'GET';
    if (method !== 'GET' || url !== '/api/rooms' || ++n !== 2) return real.call(window, input, init);
    window.__staleHeld = true;
    return real.call(window, input, init).then(function (res) {
      const json = res.json.bind(res);
      res.json = function () {
        return json().then(function (data) {
          setTimeout(function () { window.__staleApplied = true; }, 0);
          return data;
        });
      };
      return gate.then(function () { return res; });
    });
  };
})();
"""


def test_a_listing_asked_for_before_a_room_was_made_never_closes_it(
    ui: UI, hosted: tuple[InProcBroker, str]
) -> None:
    """The rooms listing the socket asks for as it opens lands after a room made since has been listed and
    opened: the page keeps the room open. Applied, that older listing dropped the room and sent the page Home,
    which a slow store showed in CI (the private room's header read Home's glyph). Fails if a listing older
    than one already applied is applied."""
    page = admin_page(ui, hosted, init_script=HOLD_SECOND_LISTING)
    wait_js(page, "() => window.__staleHeld")
    page.click("#new-room")
    page.fill("#app-dialog-name", "late")
    page.click("#app-dialog-action")
    expect(page.locator("#room-title")).to_have_text("late")
    page.evaluate("() => window.__releaseStale()")
    wait_js(page, "() => window.__staleApplied")
    expect(page.locator("#room-title")).to_have_text("late")
    expect(page.locator('#tabs .room[data-room="#late"]')).to_have_count(1)


def person_cookie(hosted: tuple[InProcBroker, str], name: str) -> str:
    """Add ``name`` as the admin, sign in as them with the one-time password, choose a password,
    and hand back their session cookie."""
    b, admin = hosted
    origin = b.state.web_origin.origin
    h = {"Origin": origin, "X-Switchboard": "1"}
    with httpx.Client(base_url=origin, headers=h, cookies={"switchboard_session": admin}) as c:
        added = c.post("/api/people", json={"name": name, "email": f"{name}@example.com"})
        assert added.status_code == 200, added.text
        one_time = added.json()["password"]
    with httpx.Client(base_url=origin, headers=h) as c:
        signed = c.post("/api/signin/password", json={"name": f"{name}@example.com", "password": one_time})
        assert signed.status_code == 200, signed.text
        chosen = c.post("/api/me/password", json={"password": "correct horse battery " + name})
        assert chosen.status_code == 200, chosen.text
        cookie = c.cookies.get("switchboard_session")
    assert cookie
    return cookie


@pytest.mark.parametrize("phone", [False, True])
def test_a_public_room_lists_people_and_who_is_here(
    ui: UI, hosted: tuple[InProcBroker, str], phone: bool
) -> None:
    """#354: a public room showed You and the agents, and nobody else: the other people on the
    broker were only names on messages. It lists its members (§63), each with a dot for a page open
    now, those people first, and no Remove: only your own row has Leave. The list follows people as
    they open and close the page. Fails if a public room shows no people, or if the dot doesn't
    follow a second person's page."""
    b, _admin = hosted
    name = "carol" + ("p" if phone else "")
    cookie = person_cookie(hosted, name)
    origin = b.state.web_origin.origin
    h = {"Origin": origin, "X-Switchboard": "1"}
    with httpx.Client(base_url=origin, headers=h, cookies={"switchboard_session": cookie}) as c:
        joined = c.post("/api/rooms/build/people", json={"action": "add", "name": name})  # a member (§63)
        assert joined.status_code == 200, joined.text
    page = admin_page(ui, hosted, **(PHONE if phone else {}))
    if phone:
        page.click("#rooms-toggle")
    page.locator('#tabs .room[data-room="#build"]').click()
    if phone:
        page.click("#buddy-toggle")
    people = page.locator("#room-people")
    expect(people).to_be_visible()
    expect(people.locator(".group-label")).to_contain_text("People (")
    expect(people.locator("button", has_text="Remove")).to_have_count(0)  # nobody takes anyone out
    me = people.locator('.person-row[data-name="alice"]')
    expect(me.locator(".p-dot.on")).to_have_count(1)
    expect(me).to_contain_text("you")
    other = people.locator(f'.person-row[data-name="{name}"]')
    expect(other.locator(".p-dot.off")).to_have_count(1)
    expect(other.locator(".p-dot")).to_have_attribute("aria-label", "offline")
    assert people.locator(".person-row").first.get_attribute("data-name") == "alice"  # here: first
    # the other person opens the page: their dot turns on here, and they move up with the present
    theirs = ui.context()
    theirs.add_cookies([{"name": "switchboard_session", "value": cookie, "url": b.state.web_origin.origin}])
    their_page = theirs.new_page()
    their_page.goto(b.state.web_origin.origin + "/")
    expect(their_page.locator("#st-conn")).to_have_text("Connected")
    expect(other.locator(".p-dot.on")).to_have_count(1)
    expect(other.locator(".p-dot")).to_have_attribute("aria-label", "online")
    present = people.locator(".person-row:has(.p-dot.on)")
    expect(present).to_have_count(2)
    # and their own page lists them as you, with alice here too
    their_page.locator('#tabs .room[data-room="#build"]').click()
    expect(their_page.locator(f'#room-people .person-row[data-name="{name}"]')).to_contain_text("you")
    expect(their_page.locator('#room-people .person-row[data-name="alice"] .p-dot.on')).to_have_count(1)
    # they close it: the dot goes off here
    their_page.close()
    expect(other.locator(".p-dot.off")).to_have_count(1)
    if phone:
        width = page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        assert width <= 0


def test_the_room_people_fit_a_phone(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    b, _cookie = hosted
    b.on_loop(lambda: b.state.service.create_room("#tiny", person_id=None, private=True))
    page = admin_page(ui, hosted, **PHONE)
    page.click("#rooms-toggle")
    page.locator('#tabs .room[data-room="#tiny"]').click()
    page.click("#buddy-toggle")
    expect(page.locator("#room-people .person-row")).to_have_count(1)
    width = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert width <= 0


def fresh_check(hosted: tuple[InProcBroker, str]) -> None:
    """The admin passes the password check again, so Make private… isn't asked for one (an admin's
    write wants a check in the last five minutes, and this module's sign-in may be older)."""
    b, admin = hosted
    origin = b.state.web_origin.origin
    h = {"Origin": origin, "X-Switchboard": "1"}
    with httpx.Client(base_url=origin, headers=h, cookies={"switchboard_session": admin}) as c:
        assert c.post("/api/signin/check", json={"password": ADMIN_PW}).status_code == 200


@pytest.mark.parametrize("phone", [False, True])
def test_an_admin_makes_a_public_room_private(ui: UI, hosted: tuple[InProcBroker, str], phone: bool) -> None:
    """#1185: Make private… is in the room's menu (the More sheet on a phone), behind a confirm that names
    who keeps the room and says the rest lose it and it can't be public again. After it the lock shows, the
    action is gone, and the keyboard is in the composer. Fails if the action is missing, the confirm names no
    one, the lock doesn't show without a reload, or focus is lost."""
    b, _admin = hosted
    name = "mine" + ("p" if phone else "")
    b.on_loop(lambda: b.state.service.create_room("#" + name))
    fresh_check(hosted)
    page = admin_page(ui, hosted, **(PHONE if phone else {}))
    if phone:
        page.click("#rooms-toggle")
    page.locator(f'#tabs .room[data-room="#{name}"]').click()
    expect(page.locator(f'#tabs .room[data-room="#{name}"] svg.ic-hash')).to_have_count(1)
    opener = "#room-more" if phone else "#room-menu-btn"

    def ask() -> None:
        page.click(opener)
        if phone:
            row = page.locator('#more-list [data-more="private"]')
            expect(row).to_have_text(re.compile("Make private"))
            row.click()
        else:
            expect(page.locator("#room-menu-private")).to_be_focused()
            page.click("#room-menu-private")

    ask()
    expect(page.locator("#app-dialog-title")).to_have_text(f"Make #{name} private?")
    page.click("#app-dialog-cancel")  # the row that opened it is gone: the keyboard goes back to the opener
    expect(page.locator(opener)).to_be_focused()
    ask()
    expect(page.locator("#app-dialog-title")).to_have_text(f"Make #{name} private?")
    body = page.locator("#app-dialog-body")
    expect(body).to_contain_text("1 person keeps it: alice")
    expect(body).to_contain_text("Everyone else loses #" + name + " and its history")
    expect(page.locator(".app-dialog-note")).to_contain_text("can’t be made public again")
    page.click("#app-dialog-action")
    expect(page.locator(f'#tabs .room[data-room="#{name}"] svg.ic-lock')).to_have_count(1)
    expect(page.locator(".head-hash path")).to_have_attribute("d", re.compile(r"^M5"))
    expect(page.locator("#room-people .group-label")).to_have_text("People (1) · private")
    expect(page.locator("#input")).to_be_focused()
    expect(page.locator("#room-menu-wrap")).to_be_hidden()  # nothing left in it: not public, nothing to leave
    if phone:
        page.click("#room-more")
        expect(page.locator('#more-list [data-more="private"]')).to_have_count(0)
        width = page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        assert width <= 0


def test_a_non_admin_never_sees_make_private(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """#1185: a member's room menu has Leave and no Make private…, so one member can't hide a shared room.
    Fails if the action shows for a person who isn't an admin."""
    b, _admin = hosted
    cookie = person_cookie(hosted, "dave")
    b.on_loop(lambda: b.state.service.create_room("#shared"))
    origin = b.state.web_origin.origin
    h = {"Origin": origin, "X-Switchboard": "1"}
    with httpx.Client(base_url=origin, headers=h, cookies={"switchboard_session": cookie}) as c:
        assert c.post("/api/rooms/shared/people", json={"action": "add", "name": "dave"}).status_code == 200
    ctx = ui.context()
    ctx.add_cookies([{"name": "switchboard_session", "value": cookie, "url": origin}])
    page = ctx.new_page()
    page.goto(origin + "/")
    expect(page.locator("#st-conn")).to_have_text("Connected")
    page.locator('#tabs .room[data-room="#shared"]').click()
    page.click("#room-menu-btn")
    expect(page.locator("#room-menu-leave")).to_be_visible()
    expect(page.locator("#room-menu-private")).to_have_count(0)
