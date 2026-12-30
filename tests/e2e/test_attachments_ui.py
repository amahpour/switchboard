"""Attaching a file, and how long files are kept (issue #544, DESIGN.md §53).

A picked, dropped or pasted file waits in the message box until Send (#1266). A picture is drawn, there and
in the room; any other file is a card whose link downloads. An admin can shorten
retention and is warned first. Someone who is not an admin does not see that group.
Light, dark and a phone width. Marker ``e2e``.
"""

from __future__ import annotations

import base64
import re
import shutil
import struct
import zlib
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from conftest import InProcBroker, make_tmp_home, sanitize_env
from playwright.sync_api import Browser, Locator, Page, Request, expect
from test_web_ui import PHASE_REPORTS, PHONE, UI, no_horizontal_scroll, rgb
from ui_world import wait_js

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


def png(width: int, height: int, color: tuple[int, int, int] = (200, 30, 60)) -> bytes:
    """A real picture of one colour, so a test can ask the canvas what was drawn."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    head = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = (b"\x00" + bytes(color) * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", head)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def pixel(canvas: Any) -> list[int]:
    """The colour in the middle of a canvas."""
    got: list[int] = canvas.evaluate(
        "c => [...c.getContext('2d').getImageData(c.width >> 1, c.height >> 1, 1, 1).data].slice(0, 3)"
    )
    return got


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
    expect(page.locator("#held .held-name")).to_have_text("notes.txt")
    expect(page.locator("#held .held-size")).to_have_text("19 bytes")
    # by this message's own row: the module's tests share #files, so it holds their cards too
    row = _send(page)
    card = row.locator(".md-artifact")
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
    dropped = _send(page).locator(".md-artifact")
    expect(dropped.locator(".md-artifact-name")).to_have_text("dropped.txt")
    expect(row.locator(".md-artifact")).to_have_count(1)  # the drop made a message of its own

    page.emulate_media(color_scheme="dark")
    dark = card.evaluate("el => getComputedStyle(el).backgroundColor")
    dark_token = page.evaluate(
        "() => getComputedStyle(document.documentElement).getPropertyValue('--pre-bg').trim()"
    )
    assert dark == rgb(dark_token)
    assert dark != light

    phone = open_room(ui, hosted, **PHONE)
    expect(
        phone.locator(f'#log .line[data-id="{row.get_attribute("data-id")}"] .md-artifact')
    ).to_be_visible()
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
  for (const [name, type, b64] of parts) {
    dt.items.add(new File([Uint8Array.from(atob(b64), c => c.charCodeAt(0))], name, {type}));
  }
  if (text) dt.setData('text/plain', text);
  const ev = new ClipboardEvent('paste', {bubbles: true, cancelable: true, clipboardData: dt});
  document.querySelector('#input').dispatchEvent(ev);
  return ev.defaultPrevented;
}"""


def paste(page: Page, name: str, kind: str, body: bytes, text: str = "") -> bool:
    """Paste one file; whether the page took it."""
    got: bool = page.evaluate(PASTE, [[[name, kind, base64.b64encode(body).decode()]], text])
    return got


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


def _send(page: Page) -> Locator:
    """Press Send, and the row of the message it made. By its id: the room's history is still loading while
    the page is new, and a file only named .png turns into a card late, so a count or "the last" moves."""
    with page.expect_response(re.compile(r"/say$")) as said:
        page.click("#send")
    return page.locator(f'#log .line.k-chat[data-id="{said.value.json()["id"]}"]')


def _send_marker(page: Page, text: str) -> None:
    """Send a message and wait for it in the room (what `_uploads` needs after a paste)."""
    page.fill("#input", text)
    page.press("#input", "Enter")
    expect(page.locator("#log")).to_contain_text(text)


def test_a_pasted_picture_is_seen_first_and_goes_with_the_words(
    ui: UI, hosted: tuple[InProcBroker, str]
) -> None:
    """Pasting a picture shows it in the message box and sends nothing. Enter sends the words and the picture
    as one message, and the room draws the picture, with no file name, size or checksum. The bytes are the
    ones pasted. Fails if the paste uploads at once, if the two go apart, or if the room shows the card."""
    b, _cookie = hosted
    page = open_room(ui, hosted)
    row = page.locator("#log .line.k-chat", has_text="what is wrong here?")
    uploads = _uploads(page)
    shot = png(300, 200)
    page.fill("#input", "what is wrong here?")
    assert paste(page, "image.png", "image/png", shot) is True
    waiting = page.locator("#held .picture-open canvas")
    expect(waiting).to_be_visible()
    assert pixel(waiting) == [200, 30, 60]
    expect(page.locator("#input")).to_have_value("what is wrong here?")
    expect(page.locator("#input")).to_be_focused()
    assert uploads == [] and row.count() == 0

    page.press("#input", "Enter")
    drawn = row.locator(".picture.drawn canvas")
    expect(drawn).to_be_visible()
    assert pixel(drawn) == [200, 30, 60]
    expect(row).not_to_contain_text("pasted-")
    expect(row).not_to_contain_text("sha256")
    expect(page.locator("#held")).to_be_hidden()
    expect(page.locator("#input")).to_have_value("")
    expect(page.locator("#send")).to_be_disabled()
    assert len(uploads) == 1

    row.locator(".picture-open").click()
    view = page.locator(".picture-view")
    name = view.locator(".picture-name")
    expect(name).to_have_text(re.compile(r"^pasted-\d{4}-\d\d-\d\d-\d{6}\.png$"))
    expect(view.locator("canvas")).to_be_visible()
    assert pixel(view.locator("canvas")) == [200, 30, 60]
    href = view.locator("a.md-file").get_attribute("href")
    assert href and page.request.get(b.state.web_origin.origin + href).body() == shot
    page.keyboard.press("Escape")
    expect(view).to_have_count(0)
    expect(row.locator(".picture-open")).to_be_focused()


def test_a_waiting_file_can_be_taken_out(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """Each waiting file has its own Remove, the last one turns Send off again, and a removed file never goes
    up. A file needs no words. Fails if Remove takes the wrong one, or Send stays dead with only a file."""
    page = open_room(ui, hosted)
    uploads = _uploads(page)
    expect(page.locator("#send")).to_be_disabled()
    assert paste(page, "red.png", "image/png", png(40, 40))
    assert paste(page, "blue.png", "image/png", png(40, 40, (10, 20, 220)))
    items = page.locator("#held .held-item")
    expect(items.locator("canvas")).to_have_count(2)
    page.get_by_role("button", name="Remove red.png").click()
    expect(items).to_have_count(1)
    assert pixel(items.locator("canvas")) == [10, 20, 220]
    expect(page.locator("#input")).to_be_focused()
    expect(page.locator("#send")).to_be_enabled()
    page.get_by_role("button", name="Remove blue.png").click()
    expect(page.locator("#held")).to_be_hidden()
    expect(page.locator("#send")).to_be_disabled()

    assert paste(page, "green.png", "image/png", png(40, 40, (20, 160, 40)))
    drawn = _send(page).locator(".picture.drawn canvas")
    expect(drawn).to_be_visible()
    assert pixel(drawn) == [20, 160, 40]
    assert len(uploads) == 1


def test_a_send_that_fails_gives_back_the_words_and_the_files(
    ui: UI, hosted: tuple[InProcBroker, str]
) -> None:
    """The broker refuses the message after the picture went up: both are back in the box, and Send again uses
    the same upload. Fails if the picture is lost, or is uploaded twice."""
    page = open_room(ui, hosted)
    uploads = _uploads(page)
    # in the page, not on the wire: the browser logs a failed request, and the page is watched for errors
    page.evaluate(
        """() => {
          const real = window.fetch;
          window.fetch = function (url, init) {
            if (!String(url).endsWith('/say')) return real.call(window, url, init);
            window.fetch = real;
            return Promise.reject(new TypeError('the network went away'));
          };
        }"""
    )
    page.fill("#input", "try this")
    assert paste(page, "shot.png", "image/png", png(40, 40))
    page.press("#input", "Enter")
    expect(page.locator("#input")).to_have_value("try this")
    expect(page.locator("#held .held-item:not(.sending)")).to_have_count(1)
    row = _send(page)
    expect(row).to_contain_text("try this")
    expect(row.locator(".picture.drawn")).to_be_visible()
    expect(page.locator("#held")).to_be_hidden()
    assert len(uploads) == 1


# The page's next answers to a message, in order: 'lost' sends it and loses the reply, 'gone' is the broker's
# refusal of an upload, 'held' fails once window.fail() is called. In the page, not on the wire: the browser
# logs a failed request, and the page is watched for errors.
ANSWERS = """answers => {
  const real = window.fetch;
  window.fetch = async function (url, init) {
    const how = String(url).endsWith('/say') && answers.shift();
    if (how === 'gone') return new Response(
      JSON.stringify({ error: 'conflict', message: 'already sent, as message #7' }), { status: 409 });
    if (how === 'held') await new Promise((_, fail) => {
      window.fail = () => fail(new TypeError('no network'));
    });
    const answer = await real.call(window, url, init);
    if (how === 'lost') throw new TypeError('the network went away');
    return answer;
  };
}"""


def test_a_file_that_was_sent_or_is_gone_can_be_sent_again(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """The message went out and its reply was lost, so the words and the picture are back. Send is refused:
    the upload is in a message. Nothing goes out twice by itself, and the person is told; the next Send
    uploads the picture anew. Fails if the page keeps offering the dead upload: every Send would be
    refused until the file is taken out and picked again."""
    page = open_room(ui, hosted)
    uploads = _uploads(page)
    page.evaluate(ANSWERS, ["lost", "gone"])
    page.fill("#input", "did this go")
    assert paste(page, "shot.png", "image/png", png(40, 40))
    sent = page.locator("#log .line.k-chat", has_text="did this go")
    page.press("#input", "Enter")
    expect(page.locator("#input")).to_have_value("did this go")
    expect(sent).to_have_count(1)
    page.press("#input", "Enter")
    expect(page.locator("#log")).to_contain_text("already sent, as message #7")
    expect(page.locator("#input")).to_have_value("did this go")
    expect(page.locator("#held .held-item:not(.sending)")).to_have_count(1)
    expect(sent).to_have_count(1)
    assert len(uploads) == 1
    page.press("#input", "Enter")
    expect(sent).to_have_count(2)
    expect(sent.last.locator(".picture.drawn")).to_be_visible()
    assert len(uploads) == 2


def test_a_failed_files_words_come_back_above_the_next_draft(
    ui: UI, hosted: tuple[InProcBroker, str]
) -> None:
    """The next message is half written when the picture's send fails. The picture's own words come back with
    it, above the draft, and typing goes on where it was. Fails if they are dropped: the picture would go
    out with the next message's words."""
    page = open_room(ui, hosted)
    page.evaluate(ANSWERS, ["held"])
    page.fill("#input", "the old one")
    assert paste(page, "shot.png", "image/png", png(40, 40))
    page.press("#input", "Enter")
    expect(page.locator("#input")).to_have_value("")
    page.locator("#input").press_sequentially("and now")
    for _ in "now":
        page.press("#input", "ArrowLeft")
    wait_js(page, "() => typeof window.fail === 'function'")
    page.evaluate("() => window.fail()")
    expect(page.locator("#input")).to_have_value("the old one\nand now")
    page.locator("#input").press_sequentially("then ")
    row = _send(page)
    expect(row).to_contain_text("and then now")
    expect(row).to_contain_text("the old one")
    expect(row.locator(".picture.drawn")).to_be_visible()


def _room(hosted: tuple[InProcBroker, str], name: str, *lines: str) -> None:
    """A room of its own, with these messages in it."""
    b, cookie = hosted
    origin = b.state.web_origin.origin
    headers = {"Origin": origin, "X-Switchboard": "1", "Cookie": f"switchboard_session={cookie}"}
    with httpx.Client(base_url=origin, headers=headers) as c:
        assert c.post("/api/rooms", json={"name": "#" + name}).status_code == 200
        for text in lines:
            assert c.post(f"/api/rooms/{name}/say", json={"text": text}).status_code == 200


def _go(page: Page, name: str) -> None:
    page.locator(f'#tabs .room[data-room="#{name}"]').click()
    expect(page.locator("#room-title")).to_have_text(name)


def test_a_slow_upload_goes_to_the_room_it_was_sent_in(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """While a picture goes up, the person sends words after it, opens another room and writes there. Each
    message lands where it was sent, in order. Fails if the room is read when a send's turn comes, which put
    the words that waited behind the picture in the room on screen."""
    _room(hosted, "side")
    page = open_room(ui, hosted)
    held: list[Any] = []
    page.route(re.compile(r"/files$"), lambda route: held.append(route))
    page.fill("#input", "slow one, with a picture")
    assert paste(page, "shot.png", "image/png", png(40, 40))
    with page.expect_request(re.compile(r"/files$")):
        page.press("#input", "Enter")
    expect(page.locator("#held .held-item.sending .held-drop")).to_be_disabled()
    page.fill("#input", "right behind it")
    page.press("#input", "Enter")
    _go(page, "side")
    page.fill("#input", "for side")
    page.press("#input", "Enter")
    held[0].continue_()
    expect(page.locator("#log")).to_contain_text("for side")
    expect(page.locator("#log")).not_to_contain_text("right behind it")
    expect(page.locator("#held")).to_be_hidden()
    _go(page, "files")
    slow = page.locator("#log .line.k-chat", has_text="slow one, with a picture")
    expect(slow.locator(".picture.drawn")).to_be_visible()
    expect(page.locator("#log .line.k-chat").last).to_contain_text("right behind it")
    expect(page.locator("#log")).not_to_contain_text("for side")


def test_a_command_leaves_the_waiting_file_for_the_next_message(
    ui: UI, hosted: tuple[InProcBroker, str]
) -> None:
    """A slash command takes no file, so the picture stays in the box. Fails if it is dropped or sent."""
    page = open_room(ui, hosted)
    uploads = _uploads(page)
    assert paste(page, "shot.png", "image/png", png(40, 40))
    page.fill("#input", "/status")
    page.press("#input", "Escape")
    page.press("#input", "Enter")
    # by its kind, not as the last line: the room's older messages can still arrive, and land below it
    expect(page.locator("#log .line.local")).to_contain_text("/status")
    expect(page.locator("#held .held-item")).to_have_count(1)
    assert uploads == []


def test_ten_files_go_with_one_message(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """Several files can be picked at once, up to the ten the broker takes; the eleventh is refused in words,
    before anything is sent. Fails if only the first is taken, or the limit is met only at Send."""
    page = open_room(ui, hosted)
    page.locator("#attach-file").set_input_files(
        [{"name": f"{n}.txt", "mimeType": "text/plain", "buffer": b"x"} for n in range(11)]
    )
    expect(page.locator("#held .held-item")).to_have_count(10)
    expect(page.locator("#log")).to_contain_text("A message takes at most 10 files.")
    expect(_send(page).locator(".md-artifact")).to_have_count(10)


def test_jpeg_webp_and_gif_are_drawn_too(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """Real files from the browser's own encoders (and the smallest GIF there is), sent and drawn. Fails if a
    header is read wrong: the picture would be the card."""
    page = open_room(ui, hosted)
    for kind in ("jpeg", "webp"):
        made = page.evaluate(
            """async kind => {
              const c = document.createElement('canvas');
              c.width = 320; c.height = 160;
              const ctx = c.getContext('2d');
              ctx.fillStyle = '#0a6'; ctx.fillRect(0, 0, 320, 160);
              const blob = await new Promise(done => c.toBlob(done, 'image/' + kind));
              return [...new Uint8Array(await blob.arrayBuffer())];
            }""",
            kind,
        )
        assert paste(page, f"shot.{kind}", f"image/{kind}", bytes(made))
    gif = base64.b64decode("R0lGODlhAQABAPAAAP8AAAAAACH5BAAAAAAALAAAAAABAAEAAAICRAEAOw==")
    assert paste(page, "dot.gif", "image/gif", gif)
    expect(page.locator("#held canvas")).to_have_count(3)
    drawn = _send(page).locator(".picture.drawn canvas")
    expect(drawn).to_have_count(3)
    for n in range(2):
        expect(drawn.nth(n)).to_have_js_property("width", 320)
        expect(drawn.nth(n)).to_have_js_property("height", 160)
    assert pixel(drawn.nth(2)) == [255, 0, 0]


def test_a_large_picture_is_shrunk_and_its_button_is_no_wider(
    ui: UI, hosted: tuple[InProcBroker, str]
) -> None:
    """A big landscape and a big portrait keep their shape inside 360 by 300 px, and the button that opens
    each is as wide as the picture. Fails if the button takes the canvas's own width: a grey strip. Two
    pictures, and a picture and a card, are apart."""
    page = open_room(ui, hosted)
    assert paste(page, "wide.png", "image/png", png(1600, 1000))
    assert paste(page, "tall.png", "image/png", png(500, 1500))
    page.locator("#attach-file").set_input_files(
        {"name": "notes.txt", "mimeType": "text/plain", "buffer": b"notes"}
    )
    expect(page.locator("#held canvas")).to_have_count(2)
    expect(page.locator("#held .held-item")).to_have_count(3)
    row = _send(page)
    expect(row.locator(".picture.drawn")).to_have_count(2)
    message_id = row.get_attribute("data-id")
    shown = wait_js(
        page,
        """id => {
          const all = [...document.querySelectorAll(`#log .line[data-id="${id}"] .picture-open`)];
          const boxes = all.map(b => [b, b.firstChild].map(e => e.getBoundingClientRect()));
          return boxes.length === 2 && boxes.map(([b, c]) => [
            Math.round(c.width), Math.round(c.height), Math.round(b.width - c.width)]);
        }""",
        message_id,
    )
    assert shown == [[360, 225, 2], [100, 300, 2]]  # 2: the button's own border
    gaps = wait_js(
        page,
        """id => {
          const parts = document.querySelectorAll(
            `#log .line[data-id="${id}"] :is(.picture, .md-artifact)`);
          const at = [...parts].map(e => e.getBoundingClientRect());
          return at.length === 3 && at.slice(1).map((r, n) => Math.round(r.top - at[n].bottom));
        }""",
        message_id,
    )
    assert gaps == [6, 6]


def test_what_only_claims_to_be_a_picture_is_a_card(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """A page, an SVG and a tiny file that says it is 60,000 pixels a side, each named .png: none is drawn,
    each is the card with its Download, and no script runs. The browser's decoder is given none of them.
    Fails if the name or the claimed type is believed, or if the size in the header is not looked at."""
    page = open_room(ui, hosted)
    page.evaluate(
        """() => {
          const real = window.createImageBitmap;
          window.decoded = [];
          window.createImageBitmap = blob => { window.decoded.push(blob.size); return real(blob); };
        }"""
    )
    huge = bytearray(png(1, 1))
    huge[16:24] = struct.pack(">II", 60000, 60000)
    markup = b"<script>window.pwned = 1</script>" + b" " * 40
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9">' + markup + b"</svg>"
    for name, body in (("page.png", markup), ("vector.png", svg), ("huge.png", bytes(huge))):
        assert paste(page, name, "image/png", body)
    expect(page.locator("#held .held-name")).to_have_text(["page.png", "vector.png", "huge.png"])
    row = _send(page)
    cards = row.locator(".md-artifact")
    expect(cards.locator(".md-artifact-name")).to_have_text(["page.png", "vector.png", "huge.png"])
    expect(cards.locator("a.md-file")).to_have_count(3)
    expect(row.locator(".picture")).to_have_count(0)
    # by size: the pictures other tests sent to this room are decoded in the same page
    assert not {len(markup), len(svg), len(huge)} & set(page.evaluate("window.decoded"))
    assert page.evaluate("window.pwned") is None


def test_a_decoded_picture_is_measured_and_let_go(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """The header is a claim. What the decoder made is measured again before it is drawn, and its memory is
    given back whether it was drawn, was too large or could not be drawn. Fails if a picture that decodes
    past the limit is drawn, or one that failed is left in memory."""
    page = open_room(ui, hosted)
    # by the picture's own width: the room behind may still be drawing others
    page.evaluate(
        """() => {
          window.freed = [];
          const real = window.createImageBitmap;
          window.createImageBitmap = async function (blob) {
            const pic = await real.call(window, blob);
            const width = pic.width;
            const close = pic.close.bind(pic);
            const made = width === 42 ? { width: 10, height: 10 } : pic;  // no bitmap: drawing it throws
            made.close = function () { window.freed.push(width); close(); };
            if (width === 41) {  // drawable, and larger than its header said
              Object.defineProperty(pic, 'width', { value: 10000 });
              Object.defineProperty(pic, 'height', { value: 5001 });
            }
            return made;
          };
        }"""
    )
    for width in (41, 42, 43):
        assert paste(page, f"{width}.png", "image/png", png(width, 40))
    wait_js(page, "() => window.freed.filter(n => n > 40 && n < 44).join() === '41,42,43'")
    expect(page.locator("#held .held-item")).to_have_count(3)
    expect(page.locator("#held canvas")).to_have_count(1)
    expect(page.locator("#held canvas")).to_have_js_property("width", 43)


class Later:
    """Holds the page's downloads until ``go``, so a test acts while a picture is still on its way."""

    def __init__(self, page: Page) -> None:
        self.held: list[Any] = []
        self.free = False
        page.route(re.compile(r"/api/files/"), self.take)

    def take(self, route: Any) -> None:
        if self.free:
            route.continue_()
        else:
            self.held.append(route)

    def go(self) -> None:
        self.free = True
        for route in self.held:
            route.continue_()


def test_the_room_stays_at_its_end_when_its_last_picture_is_drawn(
    ui: UI, hosted: tuple[InProcBroker, str]
) -> None:
    """A picture gets its height only once it is drawn. The newest message is one: opening the room, its foot
    is in view when it has. Fails if the log is left where it was before the picture grew."""
    _room(hosted, "tall", *(f"line {n}" for n in range(30)))
    page = open_room(ui, hosted)
    _go(page, "tall")
    assert paste(page, "tall.png", "image/png", png(300, 900))
    expect(_send(page).locator(".picture.drawn")).to_be_visible()

    later = Later(page)
    with page.expect_request(re.compile(r"/api/files/")):
        page.reload()
    later.go()
    expect(page.locator("#log .line.k-chat").last.locator(".picture.drawn")).to_be_visible()
    wait_js(
        page,
        """() => {
          const log = document.getElementById('log');
          const below = log.scrollHeight - log.scrollTop - log.clientHeight;
          return log.scrollHeight > log.clientHeight && below < 2;
        }""",
    )


def test_what_the_person_reads_does_not_move_in_safari_when_a_picture_above_is_drawn(
    ui: UI, hosted: tuple[InProcBroker, str]
) -> None:
    """Safari has no scroll anchoring, so Chromium's is turned off here and the page is told so. A picture
    just above the screen is drawn while the person reads under it: the line they read stays where it is.
    Fails if the log is not moved by what the picture added (an iPhone's room jumped by its height)."""
    _room(hosted, "safari", *(f"before {n}" for n in range(10)))
    page = open_room(ui, hosted)
    _go(page, "safari")
    assert paste(page, "above.png", "image/png", png(300, 900))
    expect(_send(page).locator(".picture.drawn")).to_be_visible()
    for n in range(40):
        _send_marker(page, f"after {n}.")

    later = Later(page)
    top = """id => {
      const log = document.getElementById('log');
      return document.querySelector(`#log .line[data-id="${id}"]`).getBoundingClientRect().top
        - log.getBoundingClientRect().top;
    }"""
    # from the reload on: the history comes in pieces, so the picture can be near the screen, and asked for,
    # before the lines under it are in
    with page.expect_request(re.compile(r"/api/files/")):
        page.reload()
        expect(page.locator("#log .line.k-chat", has_text="after 39.")).to_be_attached()
        message_id = page.locator("#log .line.k-chat", has_text="after 2.").get_attribute("data-id")
        page.evaluate(
            """id => {
              const real = CSS.supports.bind(CSS);
              CSS.supports = (...a) => a[0] !== 'overflow-anchor' && real(...a);
              const log = document.getElementById('log');
              log.style.overflowAnchor = 'none';
              document.querySelector(`#log .line[data-id="${id}"]`).scrollIntoView({block: 'start'});
            }""",
            message_id,
        )
    before = page.evaluate(top, message_id)
    later.go()
    expect(page.locator("#log .picture.drawn")).to_be_attached()
    assert abs(page.evaluate(top, message_id) - before) < 2


def test_waiting_pictures_and_sent_ones_fit_a_phone(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """On a phone, in the dark, at the Larger text size: a wide picture and a long file name fit the box and
    the room, and Remove is big enough for a finger. Fails if either pushes the page sideways."""
    page = open_room(ui, hosted, color_scheme="dark", **PHONE)
    page.evaluate("document.documentElement.dataset.textSize = 'larger'")
    assert paste(page, "wide.png", "image/png", png(1600, 300))
    page.locator("#attach-file").set_input_files(
        {"name": "a-very-long-report-name-" * 5 + ".txt", "mimeType": "text/plain", "buffer": b"x"}
    )
    expect(page.locator("#held canvas")).to_be_visible()
    expect(page.locator("#held .held-item")).to_have_count(2)
    no_horizontal_scroll(page)
    wait_js(
        page,
        """() => [...document.querySelectorAll('#held .held-drop')].every(b => {
          const r = b.getBoundingClientRect();
          return r.width >= 44 && r.height >= 44 && r.right <= document.documentElement.clientWidth;
        })""",
    )
    row = _send(page)
    expect(row.locator(".picture.drawn")).to_be_visible()
    no_horizontal_scroll(page)
    row.locator(".picture-open").click()
    expect(page.locator(".picture-view canvas")).to_be_visible()
    wait_js(
        page,
        """() => {
          const r = document.querySelector('.picture-view').getBoundingClientRect();
          return r.width > 0 && r.left >= 0 && r.right <= document.documentElement.clientWidth;
        }""",
    )
    page.locator(".picture-view").get_by_role("button", name="Close").click()
    expect(page.locator(".picture-view")).to_have_count(0)


def test_a_pasted_picture_file_keeps_its_own_name(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """A picture file copied from a folder keeps its own name, also when the clipboard
    holds that name as text, as a file manager may put it there. Fails if every pasted picture
    is renamed, or if the name alone counts as text and the picture is left out."""
    page = open_room(ui, hosted)
    assert paste(page, "diagram.png", "image/png", png(40, 40), "diagram.png") is True
    expect(page.locator("#held .picture-open")).to_have_attribute("aria-label", "Open picture: diagram.png")


def test_paste_with_text_leaves_the_event_to_the_browser(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """A clipboard with text and a picture (cells from a spreadsheet) uploads nothing and the page
    does not cancel the event, so the browser pastes the text. A synthetic paste never inserts
    text by itself, so this checks that the page left the event alone. Fails if the picture wins."""
    page = open_room(ui, hosted)
    uploads = _uploads(page)
    assert paste(page, "image.png", "image/png", png(40, 40), "a1\tb1") is False
    _send_marker(page, "after the text paste")
    assert uploads == []


def test_pasted_file_that_is_not_a_picture_is_left_alone(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """A pasted file that is not image/* is left to the browser: no upload, event not cancelled.
    Fails if every pasted file is uploaded."""
    page = open_room(ui, hosted)
    uploads = _uploads(page)
    assert paste(page, "notes.txt", "text/plain", b"hi") is False
    _send_marker(page, "after the file paste")
    assert uploads == []


def test_a_file_with_a_bar_in_its_name_shows_its_card(ui: UI, hosted: tuple[InProcBroker, str]) -> None:
    """The artifact line separates its fields with " | ". A name that holds one still gets a card
    whose link downloads the file (#1227). Fails if the name goes into the line as it is: the
    message is then plain text with no link."""
    b, _cookie = hosted
    page = open_room(ui, hosted)
    page.locator("#attach-file").set_input_files(
        {"name": "before | after.txt", "mimeType": "text/plain", "buffer": b"both"}
    )
    card = _send(page).locator(".md-artifact")
    expect(card.locator(".md-artifact-name")).to_have_text("before - after.txt")
    href = card.locator("a.md-file").get_attribute("href")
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
