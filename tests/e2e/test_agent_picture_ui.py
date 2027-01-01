"""An agent's own picture in a real browser (#1281, DESIGN.md §29.12): an admin uploads it by keyboard from
the agent's details, every tile of that agent shows it with its harness's icon in the corner, in light and
dark, on that page and on every other one without a reload, a replaced image too, and Remove gives the colour
and letters back. The dialog fits a phone at the Larger text size, says a refusal, and a late answer touches
nothing else. (That a person who is not an admin has no button is ``test_agent_look_ui``'s.)

Marker ``e2e``; the ``UI`` class of tests/e2e/test_web_ui.py fails a test on a console error, a page error
or a CSP violation. The pictures are generated (``tests/fakes/pictures.py``)."""

from __future__ import annotations

import hashlib
import re
from typing import Any

import httpx
import pytest
from fakes import pictures
from playwright.sync_api import Page, expect
from test_agent_look_ui import (  # noqa: F401  (the fixtures)
    Hosted,
    a_room,
    hosted,
    hosted_ui,
    open_details,
    tiles,
    ui,
    world,
)
from test_web_ui import PHONE, UI, open_room
from ui_world import UIWorld, wait_js

pytestmark = pytest.mark.e2e

LIGHT = pictures.png(64, 64, (200, 30, 30, 255))
DARK = pictures.png(64, 64, (30, 30, 200, 255))
NEW = pictures.png(64, 64, (30, 160, 60, 255))
PICTURED = re.compile(r"^avatar pic p-[0-9a-f]{32}(?: lg| mini)?$")


def v(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def drawn(data: bytes, scheme: str) -> re.Pattern[str]:
    """The background-image of a tile showing ``data`` as the ``scheme`` file."""
    return re.compile(rf"/api/agent-pictures/[0-9a-f]{{32}}/{scheme}\?v={v(data)}")


def choose(page: Page, scheme: str, data: bytes, mime: str = "image/png") -> None:
    page.locator(f"#agent-picture-file-{scheme}").set_input_files(
        files=[{"name": f"{scheme}.png", "mimeType": mime, "buffer": data}]
    )


def open_picture(page: Page, name: str, phone: bool = False) -> Any:
    open_details(page, name, phone)
    page.click("#insp-picture")
    dialog = page.locator("#app-dialog")
    expect(dialog.locator("h2")).to_have_text(f"A picture for {name}")
    return dialog


def upload_api(world: UIWorld, room: str, name: str, scheme: str, data: bytes) -> None:  # noqa: F811
    assert world.web is not None
    headers = {**world.broker.write_headers(), "Content-Type": "image/png"}
    url = f"/api/rooms/{room}/members/{name}/picture/{scheme}"
    r = world.web.put(url, content=data, headers=headers)
    assert r.status_code == 200, r.text


def test_an_admin_uploads_by_keyboard_every_tile_shows_it_and_remove_brings_the_letters_back(
    ui: UI,  # noqa: F811
    world: UIWorld,  # noqa: F811
) -> None:
    """Change picture… opens on Light's Upload; Enter opens the file chooser, the file is sent as chosen, the
    status line says so and the focus stays. Members, the log, a reply's preview, the @ list and the
    Inspector show it, with the harness's badge (none at 16 px) and no letters; a dark page already open
    follows live and shows the dark file; a replaced image shows with no reload; Change look says the picture
    is shown instead; Remove gives the colour and letters back and the keyboard reaches all of it. Fails if
    any tile keeps the letters, the second page waits for a reload, or a replaced image stays."""
    room, name = "pic-keys", "dispatch-linux"
    a_room(world, room)
    world.add_agents(f"#{room}", ("replier",))
    lines = world.web.get(f"/api/rooms/{room}/messages").json()["messages"]  # type: ignore[union-attr]
    said = next(m["id"] for m in lines if m["from"] == name and m["kind"] == "chat")
    world.agent_say(f"#{room}", "replier", "Agreed.", reply_to=said)
    world.put(f"/api/rooms/{room}/members/{name}/look", {"color": "teal", "letters": "DL"})

    page = ui.open(room, color_scheme="light")
    other = ui.open(room, color_scheme="dark")
    member, line = tiles(other, name)
    expect(line).to_have_class("avatar look c-teal")
    open_details(other, name)
    open_details(page, name)
    button = page.locator("#insp-picture")
    button.focus()
    page.keyboard.press("Enter")
    dialog = page.locator("#app-dialog")
    expect(dialog.locator("h2")).to_have_text(f"A picture for {name}")
    said_to = re.compile("Shown in every room this agent is in, instead of its colour and letters.")
    expect(dialog).to_have_accessible_description(said_to)
    light = dialog.locator("#agent-picture-upload-light")
    dark = dialog.locator("#agent-picture-upload-dark")
    remove = dialog.locator("#app-dialog-picture-remove")
    expect(light).to_be_focused()
    expect(light).to_have_text("Upload")
    expect(remove).to_be_disabled()
    with page.expect_file_chooser() as chooser:
        page.keyboard.press("Enter")
    chooser.value.set_files(files=[{"name": "light.png", "mimeType": "image/png", "buffer": LIGHT}])
    status = dialog.locator("#agent-picture-status")
    expect(status).to_have_text(f"Set the light image for {name}.")
    expect(light).to_have_text("Replace")
    expect(light).to_be_focused()
    expect(dialog.locator(".agent-icon-slot.light")).to_have_css("background-image", drawn(LIGHT, "light"))
    expect(dialog.locator(".agent-icon-slot-text .fine").first).to_have_text("64 × 64, 1 KB")

    # only the light file: it serves dark too, on the page that was already open
    badged = (member, line, other.locator("#insp-body .insp-id > .avatar"))
    for tile in badged:
        expect(tile).to_have_class(PICTURED)
        expect(tile).to_have_css("background-image", drawn(LIGHT, "light"))
        expect(tile.locator(".look-badge.h-codex")).to_have_count(1)
        expect(tile.locator(".look-letters")).to_have_count(0)

    page.keyboard.press("Tab")  # the file input is hidden: the next stop is Dark's Upload
    expect(dark).to_be_focused()
    with page.expect_file_chooser() as chooser:
        page.keyboard.press("Enter")
    chooser.value.set_files(files=[{"name": "dark.png", "mimeType": "image/png", "buffer": DARK}])
    expect(status).to_have_text(f"Set the dark image for {name}.")
    expect(dark).to_be_focused()
    for tile in badged:
        expect(tile).to_have_css("background-image", drawn(DARK, "dark"))
    mine_member, mine_line = tiles(page, name)
    for tile in (mine_member, mine_line):
        expect(tile).to_have_css("background-image", drawn(LIGHT, "light"))

    # a reply's preview and the @ list
    preview = other.locator("#log .reply-to .avatar")
    expect(preview).to_have_class(re.compile(r"^avatar pic p-[0-9a-f]{32} mini$"))
    expect(preview).to_have_css("background-image", drawn(DARK, "dark"))
    expect(preview.locator(".look-badge")).to_have_count(0)
    other.locator("#input").fill("@dispatch")
    option = other.locator("#mentions .avatar").first
    expect(option).to_have_class(PICTURED)
    expect(option).to_have_css("background-image", drawn(DARK, "dark"))
    other.locator("#input").fill("")

    # a replaced image, under the same id: no reload
    choose(page, "dark", NEW)
    expect(status).to_have_text(f"Set the dark image for {name}.")
    for tile in (*badged, preview):
        expect(tile).to_have_css("background-image", drawn(NEW, "dark"))

    # Tab to Remove picture and Close, and out of the dialog to where it was opened from
    remove.focus()
    page.keyboard.press("Tab")
    expect(dialog.locator("#app-dialog-action")).to_be_focused()
    page.keyboard.press("Enter")
    expect(dialog).to_be_hidden()
    expect(button).to_be_focused()

    page.click("#insp-look")
    expect(dialog.locator("#app-dialog-look-pictured")).to_have_text(
        "This agent has a picture, which is shown instead of these."
    )
    expect(dialog).to_have_accessible_description(re.compile("which is shown instead of these"))
    expect(dialog.locator("#app-dialog-look-letters")).to_have_value("DL")  # what is under the picture
    expect(dialog.get_by_role("radio", name="Teal")).to_be_checked()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()

    button.click()
    remove.focus()
    page.keyboard.press("Enter")
    expect(status).to_have_text(f"Removed the picture of {name}.")
    expect(remove).to_be_disabled()
    expect(light).to_be_focused()
    expect(light).to_have_text("Upload")
    for tile in badged:
        expect(tile).to_have_class(re.compile(r"\blook c-teal\b"))
        expect(tile).to_have_css("background-image", "none")
        expect(tile.locator(".look-letters")).to_have_text("DL")
    expect(preview).to_have_class("avatar look c-teal mini")


@pytest.mark.parametrize(
    ("harness", "more"), [("cloud", " A new agent on the same connection starts with it."), ("codex", "")]
)
def test_the_dialog_says_a_cloud_connections_new_agent_starts_with_it(
    ui: UI,  # noqa: F811
    world: UIWorld,  # noqa: F811
    harness: str,
    more: str,
) -> None:
    """#1296: a cloud agent's dialog says a new agent on its connection starts with the picture; any other
    agent's says what it said. Fails if a cloud agent's person isn't told, or a Codex agent's is told it."""
    room = f"pic-says-{harness}"
    a_room(world, room)
    world.set_member_harness(f"#{room}", "dispatch-linux", harness)
    page = ui.open(room)
    dialog = open_picture(page, "dispatch-linux")
    said = "Shown in every room this agent is in, instead of its colour and letters." + more
    expect(dialog.locator(".app-dialog-body")).to_have_text(said)


def test_the_dialog_fits_a_phone_at_the_larger_text_size(ui: UI, world: UIWorld) -> None:  # noqa: F811
    """At 390 px and Larger, with both files stored, the dialog is inside the window with Remove and Close in
    view, nothing scrolls sideways or is cut, and every button is at least 44 px. Fails if the slots or the
    footer don't fit."""
    room = "pic-phone"
    a_room(world, room)
    for scheme, data in (("light", LIGHT), ("dark", DARK)):
        upload_api(world, room, "dispatch-linux", scheme, data)
    world.put("/api/me/preferences", {"text_size": "larger"})
    page = ui.open(room, **PHONE)
    open_picture(page, "dispatch-linux", phone=True)
    expect(page.locator(".agent-icon-slot.dark")).to_have_css("background-image", drawn(DARK, "dark"))
    wait_js(
        page,
        """() => {
          const d = document.getElementById('app-dialog');
          const inside = (e) => { const r = e.getBoundingClientRect();
            return r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight; };
          const big = (e) => { const r = e.getBoundingClientRect(); return r.width >= 44 && r.height >= 44; };
          const buttons = [...d.querySelectorAll('button')].filter((b) => b.getClientRects().length);
          const f = d.querySelector('form');
          return inside(d) && buttons.length === 4 && buttons.every(big)
            && buttons.every((b) => b.scrollWidth <= b.clientWidth)
            && [...d.querySelectorAll('.app-dialog-buttons button')].every(inside)
            && f.scrollWidth <= f.clientWidth;
        }""",
    )


def test_a_refused_file_is_said_in_the_dialog_and_changes_nothing(
    ui: UI,  # noqa: F811
    world: UIWorld,  # noqa: F811
) -> None:
    """A file over the limit is refused before it is sent and an SVG by the broker, each in the dialog's alert
    line with the sentence an avatar upload gives; the tile stays, and the focus is usable. Fails if a
    refusal is silent or closes the dialog."""
    room = "pic-refused"
    a_room(world, room)
    page = ui.open(room)
    dialog = open_picture(page, "dispatch-linux")
    error = dialog.locator("#agent-picture-error")
    choose(page, "light", pictures.png(64, 64, pad=300_000))
    expect(error).to_contain_text("the most is 256 KB.")
    choose(page, "light", pictures.SVG, "image/png")
    expect(error).to_contain_text("SVG isn't accepted")
    expect(dialog.locator("#agent-picture-upload-light")).to_have_text("Upload")
    expect(dialog).to_be_visible()
    _, line = tiles(page, "dispatch-linux")
    expect(line).to_have_class("avatar h-codex")
    # the browser logs the refused request itself: drop that one line, and only that one
    ui.problems[:] = [p for p in ui.problems if not ("status of 415" in p and "/picture/" in p)]


def test_a_late_answer_leaves_the_next_dialog_alone(ui: UI, world: UIWorld) -> None:  # noqa: F811
    """An upload on a slow connection, Close, another dialog: the refusal that arrives then is said as a line
    in the log and touches no other dialog. Fails if it writes into or closes the dialog that is open."""
    room = "pic-late"
    a_room(world, room)
    page = ui.open(room)
    held: list[Any] = []
    page.route(re.compile(r"/picture/light$"), lambda route: held.append(route))
    dialog = open_picture(page, "dispatch-linux")
    choose(page, "light", LIGHT)
    expect(dialog.locator("#agent-picture-upload-light")).to_be_disabled()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    page.click("#insp-look")
    expect(dialog.locator("h2")).to_have_text("Look of dispatch-linux")
    assert len(held) == 1
    held[0].fulfill(status=400, json={"error": "bad", "message": "That picture was refused."})
    said = "Picture of dispatch-linux in #pic-late not changed: That picture was refused."
    expect(page.locator("#log")).to_contain_text(said)
    expect(dialog.locator("h2")).to_have_text("Look of dispatch-linux")
    expect(dialog).not_to_contain_text("refused")
    ui.problems[:] = [p for p in ui.problems if not ("status of 400" in p and "/picture/" in p)]


def test_a_pictured_tile_has_no_letters_while_the_sheet_is_not_there(
    ui: UI,  # noqa: F811
    world: UIWorld,  # noqa: F811
) -> None:
    """With the broker's stylesheet empty, as it is until it has loaded, a pictured agent's tile is empty but
    for the harness's badge, whatever colour and letters are under the picture. Fails if letters flash."""
    room = "pic-nosheet"
    a_room(world, room)
    world.put(f"/api/rooms/{room}/members/dispatch-linux/look", {"color": "teal", "letters": "DL"})
    upload_api(world, room, "dispatch-linux", "light", LIGHT)
    context = ui.context()
    context.route(
        re.compile(r"/api/agent-icons\.css"),
        lambda route: route.fulfill(status=200, content_type="text/css", body=""),
    )
    page = context.new_page()
    page.goto(world.broker.login_url())
    expect(page.locator("#st-conn")).to_have_text("Connected")
    open_room(page, room)
    for tile in tiles(page, "dispatch-linux"):
        expect(tile).to_have_class(PICTURED)
        expect(tile).to_have_css("background-image", "none")
        expect(tile.locator(".look-letters")).to_have_count(0)
        expect(tile.locator(".look-badge.h-codex")).to_have_count(1)


def test_a_page_that_sees_only_a_room_it_left_gets_the_letters_back(
    hosted_ui: UI,  # noqa: F811
    hosted: Hosted,  # noqa: F811
) -> None:
    """mover wrote in #past, left it, and is now only in a private room of the admin's. Bob has #past open.
    The admin gives mover a picture through the private room, then removes it: Bob's old line, and the preview
    in a reply to it, show the picture, then the colour and letters, with no reload. Fails if Bob's page is
    told nothing: the stylesheet loses the picture's rule and his tiles go empty."""
    b = hosted.broker

    def seed() -> None:
        s = b.state.store
        past = b.state.service.create_room("#past")
        p = s.upsert_participant("codex", "codex@laptop:mover", host="laptop", status="idle")
        was = s.create_membership(past.id, p.id, "mover")
        said: dict[str, Any] = {"sender_kind": "agent", "via": "mcp"}
        said |= {"sender_harness": "codex", "sender_host": "laptop"}
        line = s.insert_message(
            past.id, sender_name="mover", text="Moving on.", sender_membership_id=was.id, **said
        )
        other = s.upsert_participant("codex", "codex@laptop:stays", host="laptop", status="idle")
        stays = s.create_membership(past.id, other.id, "stays")
        s.insert_message(
            past.id,
            sender_name="stays",
            text="Good luck.",
            sender_membership_id=stays.id,
            reply_to=line.id,
            **said,
        )
        s.end_membership(was.id, "left")
        now = b.state.service.create_room("#inner", creator="admin", person_id=0, private=True)
        s.create_membership(now.id, p.id, "mover")
        s.set_look("mover", "codex", "laptop", "teal:MV")

    b.on_loop(seed)
    origin = b.state.web_origin.origin
    ctx = hosted_ui.context()
    ctx.add_cookies([{"name": "switchboard_session", "value": hosted.bob, "url": origin}])
    page = ctx.new_page()
    page.goto(origin + "/")
    expect(page.locator("#st-conn")).to_have_text("Connected")
    expect(page.locator('#tabs .room[data-room="#inner"]')).to_have_count(0)
    page.click('#tabs .room[data-room="#past"]')
    line = page.locator("#log .avatar.look:not(.mini)")
    preview = page.locator("#log .reply-to .avatar")
    expect(line).to_have_class("avatar look c-teal")
    expect(preview).to_have_class("avatar look c-teal mini")

    path = "/api/rooms/inner/members/mover/picture"
    headers = {"Origin": origin, "X-Switchboard": "1", "Content-Type": "image/png"}
    with httpx.Client(base_url=origin, headers=headers) as admin:
        admin.cookies.set("switchboard_session", hosted.admin)
        assert admin.put(f"{path}/light", content=LIGHT).status_code == 200
        pictured = page.locator("#log .avatar.pic")
        expect(pictured).to_have_count(2)
        for tile in pictured.all():
            expect(tile).to_have_css("background-image", drawn(LIGHT, "light"))
        assert admin.delete(path).status_code == 200
    expect(pictured).to_have_count(0)
    expect(line).to_have_class("avatar look c-teal")
    expect(line.locator(".look-letters")).to_have_text("MV")
    expect(preview).to_have_class("avatar look c-teal mini")
    expect(preview).to_have_text("MV")


def test_the_next_person_on_the_browser_is_not_shown_a_cached_picture(
    hosted_ui: UI,  # noqa: F811
    hosted: Hosted,  # noqa: F811
) -> None:
    """The admin sees the picture of an agent that is only in a private room, signs out, and bob signs in on
    the same browser: the same address, with the version the stylesheet gives him too, is a 404. Fails if the
    browser may keep the file: bob is served the cached copy and nobody checks his rooms."""
    b = hosted.broker

    def seed() -> None:
        s = b.state.store
        room = b.state.service.create_room("#vault", creator="admin", person_id=0, private=True)
        p = s.upsert_participant("codex", "codex@laptop:keeper", host="laptop", status="idle")
        s.create_membership(room.id, p.id, "keeper")

    b.on_loop(seed)
    origin = b.state.web_origin.origin
    headers = {"Origin": origin, "X-Switchboard": "1", "Content-Type": "image/png"}
    with httpx.Client(base_url=origin, headers=headers) as admin:
        admin.cookies.set("switchboard_session", hosted.admin)
        put = admin.put("/api/rooms/vault/members/keeper/picture/light", content=LIGHT)
        assert put.status_code == 200
        members = admin.get("/api/rooms/vault/members").json()["members"]
    picture = next(m for m in members if m["name"] == "keeper")["look"]["picture"]
    address = f"/api/agent-pictures/{picture}/light?v={put.json()['v']}"
    load = "(url) => fetch(url).then(async (r) => [r.status, (await r.arrayBuffer()).byteLength])"

    ctx = hosted_ui.context()
    for cookie, got in ((hosted.admin, [200, len(LIGHT)]), (hosted.bob, [404, None])):
        ctx.clear_cookies()
        ctx.add_cookies([{"name": "switchboard_session", "value": cookie, "url": origin}])
        page = ctx.new_page()
        page.goto(origin + "/")
        expect(page.locator("#st-conn")).to_have_text("Connected")
        status, size = page.evaluate(load, address)
        assert status == got[0] and got[1] in (None, size)
        page.close()
    # the browser logs the refused request itself: drop that one line, and only that one
    hosted_ui.problems[:] = [p for p in hosted_ui.problems if "status of 404" not in p]
