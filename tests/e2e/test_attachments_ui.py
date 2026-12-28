"""Attaching a file, and how long files are kept (issue #544, DESIGN.md §53).

The attach button and a drop post a card whose link downloads. An admin can shorten
retention and is warned first. Someone who is not an admin does not see that group.
Light, dark and a phone width. Marker ``e2e``.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from conftest import InProcBroker, make_tmp_home, sanitize_env
from playwright.sync_api import Browser, Page, Request, expect
from test_web_ui import PHASE_REPORTS, PHONE, UI, no_horizontal_scroll, rgb

from switchboard.broker.auth import WebOrigin

pytestmark = pytest.mark.e2e

ADMIN_PW = "correct horse battery"
BOB_PW = "bob has his own 1"


@pytest.fixture(scope="module")
def hosted(playwright: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[InProcBroker, str]]:
    """A hosted broker with its admin signed in. No agents: the file is posted from the page."""
    with pytest.MonkeyPatch.context() as mp:
        sanitize_env(mp, tmp_path_factory)
        home = make_tmp_home()
        b = InProcBroker(home, web_origin=lambda port: WebOrigin.parse(f"http://sb.localhost:{port}")).start()
        origin = b.state.web_origin.origin
        one_time = b.paths.test_claim_link.read_text().strip().split("#t=", 1)[1]
        headers = {"Origin": origin, "X-Switchboard": "1"}
        with httpx.Client(base_url=origin, headers=headers) as client:
            assert (
                client.post("/api/signin/password", json={"name": "admin", "password": one_time}).status_code
                == 200
            )
            assert client.post("/api/setup/password", json={"password": ADMIN_PW}).status_code == 200
            cookie = client.cookies.get("switchboard_session")
            assert cookie
            assert client.post("/api/rooms", json={"name": "#files"}).status_code == 200
        try:
            yield b, cookie
        finally:
            b.stop()
            shutil.rmtree(home, ignore_errors=True)


@pytest.fixture
def ui(browser: Browser, request: pytest.FixtureRequest) -> Iterator[UI]:
    u = UI(browser, None)  # type: ignore[arg-type]
    shutil.rmtree(u.artifacts_dir(request.node.nodeid), ignore_errors=True)
    yield u
    reports = request.node.stash.get(PHASE_REPORTS, {})
    failed = any(r.failed for r in reports.values()) or bool(u.problems)
    u.finish(failed, request.node.nodeid)
    if u.problems:
        pytest.fail("the browser reported problems:\n  " + "\n  ".join(u.problems), pytrace=False)


def open_room(ui: UI, hosted: tuple[InProcBroker, str], cookie: str | None = None, **options: Any) -> Page:
    b, admin_cookie = hosted
    origin = b.state.web_origin.origin
    ctx = ui.context(**options)
    ctx.add_cookies([{"name": "switchboard_session", "value": cookie or admin_cookie, "url": origin}])
    page = ctx.new_page()
    page.goto(origin + "/#files")
    expect(page.locator("#st-conn")).to_have_text("Connected")
    page.locator(
        '#tabs .room[data-room="#files"]:visible, #rooms-toggle:visible'
    ).first.wait_for()  # drawn late (#1042)
    if not page.locator('#tabs .room[data-room="#files"]').is_visible():
        page.click("#rooms-toggle")
    page.locator('#tabs .room[data-room="#files"]').click()
    expect(page.locator("#room-title")).to_have_text("files")
    return page


def open_files_settings(page: Page) -> None:
    page.click("#me-settings")
    tab = page.locator("#settings-tab-files")
    if tab.is_visible():
        tab.click()
    else:
        page.locator("#settings-row-files").click()
    expect(page.locator("#settings-files-days")).to_be_visible()


def test_attach_and_drop_post_a_card_that_downloads(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """The button and a drop each post a card. Its link downloads the bytes, as an attachment.
    The card uses the theme's pre-bg in light and in dark, and it fits a phone. Fails if the
    line stays plain text, if the href is not this origin's file route, or if the button is
    hidden on a phone."""
    b, _cookie = hosted
    origin = b.state.web_origin.origin
    page = open_room(ui, hosted, color_scheme="light")
    expect(page.locator("#attach-btn")).to_be_visible()
    page.locator("#attach-file").set_input_files(
        {"name": "notes.txt", "mimeType": "text/plain", "buffer": b"hello from the page"}
    )
    card = page.locator("#log .md-artifact").first
    expect(card).to_be_visible()
    expect(card.locator(".md-artifact-name")).to_have_text("notes.txt")
    link = card.locator("a.md-file")
    expect(link).to_have_attribute("href", re.compile(r"^/api/files/[0-9a-f]{32}$"))
    href = link.get_attribute("href")
    assert href
    got = page.request.get(origin + href)
    assert got.ok and got.body() == b"hello from the page"
    assert got.headers["content-disposition"].startswith("attachment;")
    assert got.headers["content-type"].split(";")[0] == "application/octet-stream"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in got.headers["cache-control"]
    light = card.evaluate("el => getComputedStyle(el).backgroundColor")
    token = page.evaluate(
        "() => getComputedStyle(document.documentElement).getPropertyValue('--pre-bg').trim()"
    )
    assert light == rgb(token)

    page.evaluate(
        """() => {
          const dt = new DataTransfer();
          dt.items.add(new File(['dropped'], 'dropped.txt', {type: 'text/plain'}));
          document.querySelector('#log').dispatchEvent(
            new DragEvent('drop', {bubbles: true, cancelable: true, dataTransfer: dt}));
        }"""
    )
    expect(page.locator("#log .md-artifact")).to_have_count(2)
    expect(page.locator("#log .md-artifact").nth(1).locator(".md-artifact-name")).to_have_text("dropped.txt")

    page.emulate_media(color_scheme="dark")
    dark = card.evaluate("el => getComputedStyle(el).backgroundColor")
    dark_token = page.evaluate(
        "() => getComputedStyle(document.documentElement).getPropertyValue('--pre-bg').trim()"
    )
    assert dark == rgb(dark_token)
    assert dark != light

    phone = open_room(ui, hosted, **PHONE)
    expect(phone.locator("#log .md-artifact").first).to_be_visible()
    expect(phone.locator("#attach-btn")).to_be_visible()
    expect(phone.locator("#mention-btn")).to_be_visible()  # the box is as wide as the phone (#1263)
    no_horizontal_scroll(phone)

    open_files_settings(page)
    expect(page.locator("#settings-files-days")).to_have_value("30")
    page.fill("#settings-files-days", "7")
    page.click("#settings-files-save")
    expect(page.locator("#app-dialog-body")).to_have_text(
        "Files older than 7 days will be deleted at the next cleanup."
    )
    page.click("#app-dialog-action")
    expect(page.locator("#settings-files-days")).to_have_value("7")


PASTE = """([parts, text]) => {
  const dt = new DataTransfer();
  for (const [name, type, body] of parts) dt.items.add(new File([body], name, {type}));
  if (text) dt.setData('text/plain', text);
  const ev = new ClipboardEvent('paste', {bubbles: true, cancelable: true, clipboardData: dt});
  document.querySelector('#input').dispatchEvent(ev);
  return ev.defaultPrevented;
}"""


def _uploads(page: Page) -> list[str]:
    """Every upload the page starts from now on. A card can come late; the request can't: the page
    starts it before anything the test does next, so a message sent and seen after a paste means
    the paste's upload, if there was one, is already in this list."""
    seen: list[str] = []

    def note(request: Request) -> None:
        if request.method == "POST" and request.url.endswith("/files"):
            seen.append(request.url)

    page.on("request", note)
    return seen


def _send_marker(page: Page, text: str) -> None:
    """Send a message and wait for it in the room (what `_uploads` needs after a paste)."""
    page.fill("#input", text)
    page.press("#input", "Enter")
    expect(page.locator("#log")).to_contain_text(text)


def test_pasted_picture_posts_a_card_and_keeps_the_draft(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """Pasting a PNG uploads it like the paperclip: one card named pasted-<date>-<time>.png whose
    link downloads the same bytes, and the draft in the box is neither changed nor sent. Fails
    if the page ignores the paste (no card), keeps the browser's image.png, or sends the draft."""
    b, _cookie = hosted
    page = open_room(ui, hosted)
    before = page.locator("#log .md-artifact").count()
    page.fill("#input", "my draft")
    png = "\u0089PNG pasted bytes"
    assert page.evaluate(PASTE, [[["image.png", "image/png", png]], ""]) is True
    cards = page.locator("#log .md-artifact")
    expect(cards).to_have_count(before + 1)
    card = cards.nth(before)
    expect(card.locator(".md-artifact-name")).to_have_text(re.compile(r"^pasted-\d{4}-\d\d-\d\d-\d{6}\.png$"))
    href = card.locator("a.md-file").get_attribute("href")
    assert href
    got = page.request.get(b.state.web_origin.origin + href)
    assert got.ok and got.body() == png.encode()
    expect(page.locator("#input")).to_have_value("my draft")
    expect(page.locator("#log")).not_to_contain_text("my draft")


def test_a_pasted_picture_file_keeps_its_own_name(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """A picture file copied from a folder uploads under its own name, also when the clipboard
    holds that name as text, as a file manager may put it there. Fails if every pasted picture
    is renamed, or if the name alone counts as text and the picture is left out."""
    page = open_room(ui, hosted)
    before = page.locator("#log .md-artifact").count()
    assert page.evaluate(PASTE, [[["diagram.png", "image/png", "pic"]], "diagram.png"]) is True
    cards = page.locator("#log .md-artifact")
    expect(cards).to_have_count(before + 1)
    expect(cards.nth(before).locator(".md-artifact-name")).to_have_text("diagram.png")


def test_paste_with_text_leaves_the_event_to_the_browser(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """A clipboard with text and a picture (cells from a spreadsheet) uploads nothing and the page
    does not cancel the event, so the browser pastes the text. A synthetic paste never inserts
    text by itself, so this checks that the page left the event alone. Fails if the picture wins."""
    page = open_room(ui, hosted)
    uploads = _uploads(page)
    assert page.evaluate(PASTE, [[["image.png", "image/png", "pic"]], "a1\tb1"]) is False
    _send_marker(page, "after the text paste")
    assert uploads == []


def test_pasted_file_that_is_not_a_picture_is_left_alone(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """A pasted file that is not image/* is left to the browser: no upload, event not cancelled.
    Fails if every pasted file is uploaded."""
    page = open_room(ui, hosted)
    uploads = _uploads(page)
    assert page.evaluate(PASTE, [[["notes.txt", "text/plain", "hi"]], ""]) is False
    _send_marker(page, "after the file paste")
    assert uploads == []


def test_a_file_with_a_bar_in_its_name_shows_its_card(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """The artifact line separates its fields with " | ". A name that holds one still gets a card
    whose link downloads the file (#1227). Fails if the name goes into the line as it is: the
    message is then plain text with no link."""
    b, _cookie = hosted
    page = open_room(ui, hosted)
    cards = page.locator("#log .md-artifact")
    before = cards.count()
    page.locator("#attach-file").set_input_files(
        {"name": "before | after.txt", "mimeType": "text/plain", "buffer": b"both"}
    )
    expect(cards).to_have_count(before + 1)
    expect(cards.nth(before).locator(".md-artifact-name")).to_have_text("before - after.txt")
    href = cards.nth(before).locator("a.md-file").get_attribute("href")
    assert href
    assert page.request.get(b.state.web_origin.origin + href).body() == b"both"


def test_files_settings_take_no_input_until_the_saved_value_arrives(
    ui: UI, hosted: tuple[InProcBroker, str]
) -> None:
    """Until the broker says how long files are kept, the Files fields are empty and disabled, then they take
    input. Before, the box showed 30 and took input at once: a Save in that moment skipped the question
    about fewer days, and the answer, landing later, overwrote what was typed. On Postgres it failed the
    test above, which saw no question. Fails if a field takes input while the answer is held."""
    page = open_room(ui, hosted)
    held: list[Any] = []

    def hold(route: Any) -> None:
        if route.request.method == "GET":
            held.append(route)
        else:
            route.continue_()

    files = re.compile(r"/api/settings/files$")
    page.route(files, hold)
    days = page.locator("#settings-files-days")
    never = page.locator("#settings-files-never")
    try:
        with page.expect_request(lambda r: r.method == "GET" and r.url.endswith("/api/settings/files")):
            open_files_settings(page)
        expect(days).to_be_disabled()
        expect(days).to_have_value("")
        expect(never).to_be_disabled()
        for route in held:
            route.continue_()  # the answer lands now
        held.clear()
    finally:
        # released on every path, so a failed check never leaves a request held or a handler on the page
        for route in held:
            route.continue_()
        page.unroute(files, hold)
    expect(never).to_be_enabled()
    expect(days).not_to_have_value("")


def test_someone_who_is_not_an_admin_does_not_see_files_settings(
    ui: UI, hosted: tuple[InProcBroker, str]
) -> None:
    """Retention is an admin's setting. A person who is not an admin gets no Files group.
    Fails if the group is in the sheet, or if the admin's own sheet lost it."""
    b, cookie = hosted
    origin = b.state.web_origin.origin
    admin = open_room(ui, hosted)
    open_files_settings(admin)
    headers = {"Origin": origin, "X-Switchboard": "1", "Cookie": f"switchboard_session={cookie}"}
    with httpx.Client(base_url=origin, headers=headers) as client:
        added = client.post("/api/people", json={"name": "bob", "email": "bob@example.com"})
        assert added.status_code == 200, added.text
        one_time = added.json()["password"]
    with httpx.Client(base_url=origin, headers={"Origin": origin, "X-Switchboard": "1"}) as bob:
        assert (
            bob.post(
                "/api/signin/password", json={"name": "bob@example.com", "password": one_time}
            ).status_code
            == 200
        )
        assert bob.post("/api/me/password", json={"password": BOB_PW}).status_code == 200
        bob_cookie = bob.cookies.get("switchboard_session")
        assert bob_cookie
    page = open_room(ui, hosted, cookie=bob_cookie)
    page.click("#me-settings")
    expect(page.locator("#settings-tab-profile")).to_be_visible()
    expect(page.locator("#settings-tab-files")).to_have_count(0)
    expect(page.locator("#settings-row-files")).to_have_count(0)
