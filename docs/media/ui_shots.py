"""Screenshots of the web UI (issue #19) for the README, docs/USAGE.md and the PR.

    uv run python docs/media/ui_shots.py              # writes docs/media/ui/*.png
    uv run python docs/media/ui_shots.py --out /tmp/shots
    uv run python docs/media/ui_shots.py --out /tmp/shots --only quiet   # one set of pictures
    uv run python docs/media/ui_shots.py --out /tmp/shots --only claim_board
    uv run python docs/media/ui_shots.py --out /tmp/shots --traces /tmp/traces  # a trace of a shot that fails
    uv run python docs/media/ui_shots.py --out /tmp/shots --part 1/2   # half of a full run, worlds of its own

Run by hand (and by CI's ``screenshots`` job, into a temp dir it uploads, with ``--traces`` beside it, #1001,
as two halves side by side, ``--part``), never by pytest: it is not under tests/, and a unit test loads it
only to check how a full run splits in half (``tests/unit/test_ui_shots_parts.py``). It needs Playwright's
Chromium, once per machine::

    uv run playwright install chromium          # add --with-deps on a bare Linux box

What it does:
- **A throwaway home.** HOME points at a temp dir, the agent-harness variables are dropped and
  the human's name is pinned (what ``tests/conftest.py``'s ``sanitize_env`` does), so
  ``~/.switchboard`` is never read or written.
- **Seeded state**, from ``tests/ui_world.py`` (shared with the Playwright tests in
  ``tests/e2e/``): three rooms (``#docs`` closed) and four agents in ``#build`` with a
  Markdown-rich conversation. See that module for how.
- **Headless Chromium through Playwright**, in UTC: sign in through a one-time link, wait for
  "Connected", and shoot at 1440x900 (DPR 2) and 390x844 (a phone, DPR 3), light and dark.
  The phone shots use a second browser context that carries the desktop's session cookie (a
  second sign-in would post a live "new web login" notice into the open page's log); the
  Welcome view and the sign-in page use contexts of their own.

The outputs: desktop-{light,dark}, markdown-{light,dark}, palette-light, mention-light,
mention-midname-{light,dark,phone-light} (a mid-name match, #112),
mention-highlight-{light,dark,phone-light} (a known @mention styled as you type it, #110),
broadcast-popover-{light,dark,phone-light} (@here/@everyone above the agents in the @ popover,
#111), broadcast-mention-{light,dark,phone-light} (a sent @everyone styled as a mention, #111),
humans-popover-{light,dark,phone-light} (@humans above @here/@everyone in the @ popover, #138),
humans-mention-{light,dark,phone-light} (an agent's own @humans styled as a mention, #138),
composer-multiline-{light,dark,phone-light} (the composer grown with wrapped text, #130),
room-badges-{light,dark,phone-light} (the red count beside the quiet dot, #109),
focus-mode-{light,dark,phone-light} (agent chat collapsed to one line, a reply to you left
expanded, #99), settings-rooms-{light,dark} and wake-settings-{light,dark,phone-light} (the
default wake budget and hop limit, and a room's own rate, #131), settings-appearance-{light,dark},
settings-phone-list-{light,dark} and settings-phone-rooms-light (Settings' tabbed layout and
phone list, #232),
agent-icons-{before,after}-{light,dark,phone-light} (Members and the log with the built-in avatars, then
with images an admin uploaded, #498), agent-icons-settings-{light,dark,phone-light} (Settings →
Appearance → Agent icons) and agent-icons-tip-light (its info tip, open by keyboard),
settings-agents-{empty,made,revoke}-{light,dark} and settings-agents-phone-light (Settings →
Agents: a device's agent token made, shown once and revoked, #382),
connect-opencode-{light,dark,phone-light} (OpenCode V2's plugin, mcp.servers config and environment, #513),
connect-codex-{light,dark,phone-light} (Connect an agent's Codex step: the plugin, config.toml, and the
environment lines, now with the server's address for the plugin's approval hook, #472),
voices-{default,pinned}-{light,dark,phone} (Members and the Inspector with each agent's voice on a call, #713),
speaking-now-{light,dark,phone} and speaking-now-done-{light,dark,phone} (the call bar names the agent whose
``@call`` line is being said, then not once it ends, #913; ``--only speaking_now``),
oauth-consent-{light,dark,phone-light} (the card an agent that signs in through the browser sends the
person to, #386), oauth-confirm-light (the same on a hosted broker whose last check ran out: Confirm
it's you comes first), oauth-signin-light (a browser that isn't signed in yet) and
settings-agents-signin-light (the sign-in listed beside a token, with Revoke),
connector-list-{empty,suggested}-{light,dark,phone-light}, connector-consent-{light,dark,phone-light} and
connector-token-row-light (Settings → Agents → Connector sign-in, a connector's consent card naming claude.ai,
and its sign-in listed as a cloud agent's, #1055; ``--only connector``),
routine-wake-{open,set}-{light,dark,phone-light} (a cloud agent token's row in Settings → Agents, listing its
named agents, #1064: Wake through a Claude routine on one of them with its two fields, then saved and fired once,
#1060; ``--only routine_wake``),
opencode-upload-after-{light,dark} and -{log,members}-phone-light (the same room with an admin's uploaded
OpenCode images, #518), opencode-upload-settings-{light,dark,phone-light} (OpenCode's card in Agent icons),
opencode-avatar-{light,dark} (an OpenCode session's own avatar in the log and the Inspector, #518),
grok-{members,inspector}-{light,dark} and grok-members-phone-light (a Grok Build session in Members and the
Inspector, #851; ``--only grok``),
wakechips-{before,after}-{fresh,capped}-{light,dark,phone-light} (the header with and without the two wake
limits, #965; ``--only wake_chips``, ``SB_WAKE_CHIPS=before`` on the commit before),
cloud-avatar-{built-in,upload}-{light,dark,phone-light} (a Claude and a ChatGPT cloud agent beside one made in Settings,
without and with an uploaded Claude icon, #1072, #1256; ``--only cloud_avatar``),
cloud-status-{members,inspector}-{light,dark,phone-light} (cloud agents with messages waiting, one of them a Claude
Code connection, #1083; ``--only cloud_status``),
approval-who-{wake,pull}-{members,inspector}-{light,dark,phone-light} (a cloud agent's "?" approval warning,
with its tip open and in the Inspector, #1086; ``--only approval_who``),
opencode-avatar-{log,members}-phone-light, closed-light, inspector-light, inspector-claude-{light,dark,phone-light} (Claude Code's
bubble with its name written under it, #62), inspector-device-light, inspector-dark-parked,
room-rename-before-{light,dark,phone-light}, room-rename-after-{light,dark,phone-light} (#316),
agents-{dark,phone-light,phone-dark}, guide-agents-light (Home's Agents section, #815; ``--only agents``),
webhook-{empty,set,failed}-{light,dark,phone-light} (Settings → Profile → Webhook, #723; ``--only webhook``),
webhook-alerts-{light,dark,phone-light} and webhook-quiet-{light,dark,phone-light} (its Second alert and
Quiet hours saved, #923; ``--only webhook``), webhook-tested-{light,dark,phone-light} (Send a test with the first
address failing and the second working, each said in its own section, #923),
webhook-unusable-{light,dark,phone-light} (a saved webhook whose quiet hours' zone this server no longer
knows: not used, and why, #923),
redact-{light,dark,phone-light} (a pasted token, with and without the redaction note, #819; ``--only redact``),
past-boards-{light,dark,phone-light} and past-board-closed-{light,dark} (the Past boards list with a
merged, a closed-without-merging and an unknown outcome chip, and the closed one opened read-only, #886;
``--only past_boards``),
board-header-commit-{light,dark,phone-light} (the header names the newest commit the board was told, #906;
``--only header_commit``),
room-filters-{all,mentions}-{light,dark,phone-light}, guide-room-filters-light (a room's All, Mentions and Files,
#914; ``--only room_filters``),
talk-{listening,words,reading,settings}-{light,dark,phone-light}, guide-talk-light (Talk: the microphone on, the
words waiting in the box, the reply read aloud, and its setting, #1259; ``--only talk``),
report-conflict-{before,after}-{light,dark,phone-light} (the board's header for a pull request that
conflicts with its base: only "CI none", then "conflicts with its base", #907; ``--only report_conflict``),
phone-light, phone-dark-sheet, offline-light, offline-dark, offline-phone-dark (#129),
welcome-light and login-light, plus, from a hosted broker
(``tests/ui_world.py``'s ``HostedWorld``, with Chromium's virtual authenticators as the
passkeys; issues #41 and #61): signin-setup-light, setup-light, people-light, people-dark,
passkeys-light, passkeys-dark, people-opening-{light,dark,phone-light} (initial People fetch held),
common-password-{light,dark,phone-light} (a common chosen password refused, #181),
mention-people-{popover,badge,line}-{light,dark,phone-light} (the @ popover listing people after
the agents, bob's @alice as a red count on a room's tab, and as a mention line, #418),
people-name-clash-{light,dark,phone-light} (an agent holds the requested person's name),
people-edit-{light,dark,phone-light} (Copy's fade timer while an email is selected),
proof-before-{light,dark,phone-light} and proof-after-{light,dark,phone-light} (a contested
review finding before its fix, then a fix's proof waiting for confirmation, #251),
handoff-blocked-, handoff-ready-, handoff-dialog- and handoff-after-{light,dark,phone-light}
(Hand off in the board's header locked with what is left, then ready, then the one review
summary and Posted by choice, then the selected agent's handoff, #252 and #425),
outdated-before-{light,dark,phone-light} and outdated-after-{light,dark,phone-light}
(a board's unresolved findings before and after an agent moves its head, #291),
board-tabs-{light,dark,phone-light} (a room with two open boards: tabs on the header's first row,
the second on show, #445),
gitlab-lines-{light,dark,phone-light} (a GitLab finding's Lines row: its lines at the head commit and
its file in the MR diff, #442),
icon-theme-dark-on-light, icon-theme-light-on-dark and icon-theme-dark-on-light-phone (Codex's and
Cursor's icons with the saved Theme against the system's scheme, #443),
check-waiting-{light,dark,phone-light} and check-confirmed-{light,dark,phone-light} (a fix awaiting
its raiser has no check; once confirmed, its card gets a green one in the corner, #427),
approval-board-{before,after}-{light,dark,phone-light},
approval-inspector-{before,after}-{light,dark,phone-light} and approval-members-{before,after}-phone-light
(an agent a review card waits on, busy as every agent at a prompt looked before, then waiting for approval
because its person has a permission prompt open: the card, the Inspector and Members, #472),
agent-owner-{members,inspector}-{light,dark,phone-light} (Members naming each agent's owner under its name,
once there are two people; the Inspector naming the owner and the device, #496),
quiet-inspector-{light,dark,phone-light} and quiet-members-{light,dark,phone-light} (an agent a person
quieted with the Inspector's Quiet button: the quiet chip and Unquiet, then the agent's line in Members,
#548),
not-connected-members-{light,dark,phone-light} and not-connected-inspector-{light,dark,phone-light} (the
"Not connected (n)" group open in Members, and the Inspector of an agent in it with Remove, #814),
notifications-{off,on}-{light,dark,phone-light} (Settings, Profile, Notifications, #723),
claim-board-{light,dark,phone-light} (the room's Board strip open under the Pins strip, listing every active
claim with its holder, note and expiry) and claim-board-members-{light,dark,phone-light} (the note on the
holder's claim line in Members, #545),
link-card-{light,dark,phone-light} (a message with three artifact lines shown as cards: an https link, a
path that says "on the sender's machine only", and a link back to the broker, blocked, #544),
confirm-light, signin-light, setup-person-light and
signin-phone-dark (all .png).

Every wait has a deadline (Playwright's auto-waiting ``expect``, ``ui_world.wait_js`` and, for a
frame, ``ui_world.next_frames``); a timeout exits non-zero. The agents, both brokers and the browser are stopped in ``finally``;
the temp homes are removed unless ``--keep``.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tempfile
import types
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "media" / "ui"

# (viewport, device pixel ratio, phone) for the two sizes the pictures come in
DESKTOP: dict[str, Any] = {"viewport": {"width": 1440, "height": 900}, "device_scale_factor": 2}
PHONE: dict[str, Any] = {
    "viewport": {"width": 390, "height": 844},
    "device_scale_factor": 3,
    "is_mobile": True,
    "has_touch": True,
}
TALL = 2400  # a desktop viewport tall enough for the whole #build conversation, cropped to it

# A message with no '\n' in it, long enough to wrap onto several lines (issue #130: the
# composer growing with wrapped text, not just explicit line breaks).
MULTILINE_MESSAGE = (
    "Pulled the composer bug today: autoGrow only counted explicit line breaks, so a long "
    "message that just wrapped never grew the box, and the first lines scrolled out of view "
    "above the caret."
)

# Chromium's own HOME: macOS Chrome's network stack can hang under a HOME with no keychain,
# so the browser alone keeps the real one (it still runs in a temporary profile).
REAL_HOME = os.environ.get("HOME", "")

WAIT_MS = 20_000  # the default deadline for every wait


# ------------------------------------------------------------------ isolation
def isolate() -> Path:
    """What tests/conftest.py's ``sanitize_env`` does, without pytest's fixtures: drop the
    agent-harness variables, point HOME at a temp dir and pin the human's name."""
    for k in list(os.environ):
        if k.startswith(("CLAUDE", "CODEX_", "CURSOR_", "DEVIN_", "CHISEL_", "AI_AGENT")):
            del os.environ[k]
    fake_home = Path(tempfile.mkdtemp(prefix="yk-home-", dir="/tmp"))
    os.environ["HOME"] = str(fake_home)
    os.environ.pop("SWITCHBOARD_HOME", None)
    os.environ["SWITCHBOARD_TEST"] = "1"
    os.environ["TZ"] = "UTC"
    sys.path.insert(0, str(ROOT / "tests"))  # conftest, fakes/ and ui_world
    from conftest import TEST_HUMAN

    import switchboard.config

    switchboard.config.getpass = types.SimpleNamespace(getuser=lambda: TEST_HUMAN)  # type: ignore[assignment]
    return fake_home


# ------------------------------------------------------------------ page helpers
def settle(page: Any) -> None:
    """Fonts loaded, two frames drawn, and no CSS transition or animation still running."""
    from ui_world import next_frames, wait_js  # not page.wait_for_function: the page's CSP refuses its eval

    page.evaluate("document.fonts ? document.fonts.ready.then(() => true) : true")
    next_frames(page)  # with a deadline: a bare evaluate of a frame's Promise could wait for ever
    wait_js(
        page,
        # an infinite one (a working agent's pulsing dot, #407) never ends: the shot disables it
        "() => document.getAnimations().every(a => a.playState !== 'running'"
        " || a.effect.getComputedTiming().iterations === Infinity)",
        timeout_ms=10_000,
    )


def shot(page: Any, out: Path, name: str, clip: dict[str, float] | None = None) -> None:
    settle(page)
    path = out / name
    page.screenshot(path=str(path), clip=clip, animations="disabled", caret="hide")
    print(path)


def connected(page: Any) -> None:
    from playwright.sync_api import expect

    expect(page.locator("#st-conn")).to_have_text("Connected", timeout=WAIT_MS)


def sign_in(page: Any, b: Any) -> None:
    page.goto(b.login_url())  # the one-time link answers 303 to "/", which sets the cookie
    connected(page)


def open_build(page: Any, n_chat: int) -> None:
    from playwright.sync_api import expect

    # a page opened on the bare address shows Home (#626): choose the room, as a person does (on a phone the
    # rooms are a drawer to open first)
    tab = page.locator('#tabs .room[data-room="#build"]')
    if not tab.is_visible():
        page.click("#rooms-toggle")
    tab.click()
    expect(page.locator("#room-title")).to_have_text("build", timeout=WAIT_MS)
    from ui_world import wait_js

    wait_js(
        page, f"() => document.querySelectorAll('#log .line.k-chat').length >= {n_chat}", timeout_ms=WAIT_MS
    )
    expect(page.locator("#buddy-list .member")).to_have_count(4, timeout=WAIT_MS)


def fresh(page: Any, n_chat: int) -> None:
    """Reload the page and reopen #build: every shot after a tall crop, a sheet or a scheme
    change starts from a clean page, with the log scrolled to its end."""
    page.reload()
    connected(page)
    open_build(page, n_chat)


def inspect(page: Any, name: str) -> None:
    """Open ``name`` in the Inspector and wait for its detail GET (which fills the session and
    the timeline)."""
    from playwright.sync_api import expect

    with page.expect_response(
        lambda r: f"/members/{name}" in r.url and r.request.method == "GET", timeout=WAIT_MS
    ):
        page.click(f'#buddy-list .member[data-name="{name}"]')
    expect(page.locator("#insp-name")).to_contain_text(name, timeout=WAIT_MS)


def back(page: Any) -> None:
    from playwright.sync_api import expect

    page.click("#insp-back")
    expect(page.locator("#pane")).not_to_have_class(re.compile(r"\binspecting\b"), timeout=WAIT_MS)


def type_in(page: Any, text: str) -> None:
    page.focus("#input")
    page.keyboard.insert_text(text)  # fires the input event the popovers listen to


def clear_input(page: Any) -> None:
    page.keyboard.press("Escape")
    page.fill("#input", "")
    page.evaluate("document.getElementById('input').blur()")


def head_click(page: Any, button: str) -> None:
    """Click one of a room's header buttons by its id. At 760 px and narrower they are rows of the More sheet
    (#995): open it and choose the row, which clicks the same button. Decided by the window's width, not by
    what is visible yet, so a header still drawing can't send a phone to the desktop's path."""
    size = page.viewport_size
    if size and size["width"] <= 760:
        page.click("#room-more")
        page.click(f'#more-list [data-more="{button}"]')
    else:
        page.click(f"#{button}")


def log_clip(page: Any) -> dict[str, float]:
    """The log's box, from its first row to its last (12 px margins)."""
    return page.evaluate(
        "(() => { const log = document.getElementById('log'), rows = [...log.children]"
        ".filter(e => e.classList.contains('line') || e.classList.contains('day'));"
        " const L = log.getBoundingClientRect(), a = rows[0].getBoundingClientRect(),"
        " z = rows[rows.length - 1].getBoundingClientRect();"
        " return {x: L.left, y: Math.max(0, a.top - 12), width: L.width,"
        " height: z.bottom + 12 - Math.max(0, a.top - 12)}; })()"
    )


# ------------------------------------------------------------------ the shots
def shoot(browser: Any, out: Path, world: Any) -> None:
    from playwright.sync_api import expect

    b, empty, n_chat = world.broker, world.empty, world.n_chat
    base = {"timezone_id": "UTC", "color_scheme": "light", "locale": "en-US"}
    desk = browser.new_context(**base, **DESKTOP)
    desk.set_default_timeout(WAIT_MS)
    page = desk.new_page()
    try:
        sign_in(page, b)
        open_build(page, n_chat)
        shot(page, out, "desktop-light.png")

        page.set_viewport_size({"width": 1440, "height": TALL})
        shot(page, out, "markdown-light.png", log_clip(page))
        page.set_viewport_size(DESKTOP["viewport"])

        type_in(page, "/")
        expect(page.locator("#palette")).to_be_visible()
        shot(page, out, "palette-light.png")
        clear_input(page)
        type_in(page, "@co")
        expect(page.locator("#mentions")).to_be_visible()
        shot(page, out, "mention-light.png")
        clear_input(page)

        # the composer growing with wrapped text (#130), not just explicit line breaks
        type_in(page, MULTILINE_MESSAGE)
        shot(page, out, "composer-multiline-light.png")
        clear_input(page)

        page.click("#closed-rooms")
        expect(page.locator("#closed-body .closed-card").first).to_be_visible()
        shot(page, out, "closed-light.png")
        page.click("#closed-close")

        fresh(page, n_chat)
        inspect(page, "bench")
        shot(page, out, "inspector-device-light.png")
        back(page)

        page.emulate_media(color_scheme="dark")
        fresh(page, n_chat)
        shot(page, out, "desktop-dark.png")
        page.set_viewport_size({"width": 1440, "height": TALL})
        shot(page, out, "markdown-dark.png", log_clip(page))
        page.set_viewport_size(DESKTOP["viewport"])
        fresh(page, n_chat)
        inspect(page, "devin-1")
        shot(page, out, "inspector-dark-parked.png")
        back(page)
        type_in(page, MULTILINE_MESSAGE)
        shot(page, out, "composer-multiline-dark.png")
        clear_input(page)
        page.emulate_media(color_scheme="light")

        # the phone: a context of its own (DPR 3, touch) with this one's session cookie
        phone_ctx = browser.new_context(**base, **PHONE, storage_state=desk.storage_state())
        phone_ctx.set_default_timeout(WAIT_MS)
        try:
            ph = phone_ctx.new_page()
            ph.goto(b.base + "/")
            connected(ph)
            open_build(ph, n_chat)
            shot(ph, out, "phone-light.png")
            type_in(ph, MULTILINE_MESSAGE)
            shot(ph, out, "composer-multiline-phone-light.png")
            clear_input(ph)
            ph.emulate_media(color_scheme="dark")
            ph.click("#buddy-toggle")
            expect(ph.locator("#app")).to_have_class(re.compile(r"\bsheet-open\b"))
            shot(ph, out, "phone-dark-sheet.png")
        finally:
            phone_ctx.close()

        fresh(page, n_chat)
        # /hold is shown in one shot (the Inspector's Held chip and Release button), then released
        world.command("build", "/hold codex-1")
        expect(page.locator('#buddy-list .member[data-name="codex-1"]')).to_contain_text("held")
        inspect(page, "codex-1")
        page.click("#insp-body .queue-toggle")
        expect(page.locator("#insp-queue")).to_be_visible()
        shot(page, out, "inspector-light.png")
        world.command("build", "/release codex-1")
    finally:
        desk.close()

    # first run: the broker with no rooms, in a context of its own
    first = browser.new_context(**base, **DESKTOP)
    first.set_default_timeout(WAIT_MS)
    try:
        p = first.new_page()
        sign_in(p, empty)
        expect(p.locator("#empty")).to_be_visible()
        shot(p, out, "welcome-light.png")
    finally:
        first.close()

    # the sign-in page: no cookie at all
    anon = browser.new_context(**base, **DESKTOP)
    anon.set_default_timeout(WAIT_MS)
    try:
        p = anon.new_page()
        p.goto(empty.base + "/")
        expect(p.locator("body")).to_contain_text("switchboard login")
        shot(p, out, "login-light.png")
    finally:
        anon.close()


def _offline_routes(down: dict[str, bool], live: list[Any], held: list[Any]) -> tuple[Any, Any]:
    """The WebSocket route (connects, and remembers the socket) and the ``/api/me`` route (held
    while ``down``) for one context: one-argument handlers, as Playwright calls them."""

    def socket(ws: Any) -> None:
        ws.connect_to_server()
        live.append(ws)

    def me(route: Any) -> None:
        if down["on"]:
            held.append(route)
        else:
            route.continue_()

    return socket, me


def shoot_claude_avatar(browser: Any, out: Path, world: Any) -> None:
    """Claude Code's avatar: switchboard's bubble everywhere, and on the Inspector's large one the
    name written under it, light, dark and the phone."""
    from playwright.sync_api import expect

    b, n_chat = world.broker, world.n_chat
    base = {"timezone_id": "UTC", "color_scheme": "light", "locale": "en-US"}
    desk = browser.new_context(**base, **DESKTOP)
    desk.set_default_timeout(WAIT_MS)
    page = desk.new_page()
    try:
        sign_in(page, b)
        open_build(page, n_chat)
        inspect(page, "claude-1")
        shot(page, out, "inspector-claude-light.png")
        page.emulate_media(color_scheme="dark")
        fresh(page, n_chat)
        inspect(page, "claude-1")
        shot(page, out, "inspector-claude-dark.png")
        phone_ctx = browser.new_context(**base, **PHONE, storage_state=desk.storage_state())
        phone_ctx.set_default_timeout(WAIT_MS)
        try:
            ph = phone_ctx.new_page()
            ph.goto(b.base + "/")
            connected(ph)
            open_build(ph, n_chat)
            ph.click("#buddy-toggle")
            expect(ph.locator("#app")).to_have_class(re.compile(r"\bsheet-open\b"))
            inspect(ph, "claude-1")
            shot(ph, out, "inspector-claude-phone-light.png")
        finally:
            phone_ctx.close()
    finally:
        desk.close()


def shoot_cloud_status(browser: Any, out: Path, world: Any) -> None:
    """#1083: Members with three cloud agents (``pull-chat``, a pull-only one; ``wake-bot``, one a routine wakes;
    ``code-chat``, a connection whose client says it is Claude Code), each with a message waiting, and the
    Inspector of ``code-chat``: ``cloud-status-members-{light,dark,phone-light}`` and
    ``cloud-status-inspector-{light,dark,phone-light}``. Runs on any commit: before the change the three read
    "Parked — needs a poke" and ``code-chat`` is a "Cloud agent"."""
    from pg_suite import raw
    from playwright.sync_api import expect

    from switchboard.broker import agent_tokens, cloud_agents
    from switchboard.models import session_key

    b = world.broker
    room = "#cloud-status"
    names = ("pull-chat", "wake-bot", "code-chat")
    world.create_room(room)
    world.add_agents(room, names)
    b.on_loop(cloud_agents.set_enabled, b.state, True, "alice")
    made = b.on_loop(lambda: agent_tokens.make(b.state, None, "chat-device", "alice", cloud=True))

    def rewrite() -> None:
        s = b.state.store
        for name in names:
            member = s.find_member(s.get_room(room).id, name)
            key = session_key("cloud", "", f"token-{made['id']}:{name}")
            with s.tx():
                raw(s).execute(
                    "UPDATE participants SET harness='cloud', session_key=?, tier='cloud', tier_note='pull only',"
                    " status='idle' WHERE id=?",
                    (key, member.participant_id),
                )
            pid = member.participant_id
            if name == "wake-bot":
                b.state.service.routine_status = lambda p, _w=pid: (
                    {"at": None, "ok": None, "result": None, "broken": None} if p == _w else None
                )
            if name == "code-chat" and hasattr(b.state.service, "client_seen"):
                b.state.service.client_seen[pid] = {"name": "claude-code", "version": "2.1.0"}
        b.state.hub.members_changed(room)

    b.on_loop(rewrite)
    for name in names:
        b.call("human.say", {"room": room, "text": f"@{name} can you take a look at the parser?"})
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for theme, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, b)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            if theme == "phone-light":
                page.click("#buddy-toggle")
            expect(page.locator("#buddy-list .member")).to_have_count(3, timeout=WAIT_MS)
            settle(page)
            shot(page, out, f"cloud-status-members-{theme}.png")
            page.click('#buddy-list .member[data-name="code-chat"] .m-open')
            expect(page.locator("#insp-body")).to_be_visible()
            settle(page)
            shot(page, out, f"cloud-status-inspector-{theme}.png")
        finally:
            ctx.close()


def shoot_approval_who(browser: Any, out: Path, world: Any) -> None:
    """#1086: a cloud agent's "?" approval warning. ``wake-bot`` (a routine wakes it) and ``pull-chat`` (pull
    only), each with its tip open in Members and its Inspector: ``approval-who-{wake,pull}-{members,inspector}-
    {light,dark,phone-light}``. Runs on any commit: before the change both read the generic "may run
    commands and edit files without asking"."""
    from pg_suite import raw
    from playwright.sync_api import expect

    from switchboard.broker import agent_tokens, cloud_agents
    from switchboard.models import session_key

    b = world.broker
    room = "#approval-who"
    names = ("pull-chat", "wake-bot")
    world.create_room(room)
    world.add_agents(room, names)
    b.on_loop(cloud_agents.set_enabled, b.state, True, "alice")
    made = b.on_loop(lambda: agent_tokens.make(b.state, None, "chat-device", "alice", cloud=True))

    def rewrite() -> None:
        s = b.state.store
        for name in names:
            member = s.find_member(s.get_room(room).id, name)
            key = session_key("cloud", "", f"token-{made['id']}:{name}")
            with s.tx():
                raw(s).execute(
                    "UPDATE participants SET harness='cloud', session_key=?, tier='cloud', tier_note='pull only',"
                    " status='idle', approval_mode='unknown' WHERE id=?",
                    (key, member.participant_id),
                )
            if name == "wake-bot":
                b.state.service.routine_status = lambda p, _w=member.participant_id: (
                    {"at": None, "ok": None, "result": None, "broken": None} if p == _w else None
                )
        b.state.hub.members_changed(room)

    b.on_loop(rewrite)
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for theme, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, b)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            if theme == "phone-light":
                page.click("#buddy-toggle")
            expect(page.locator("#buddy-list .member")).to_have_count(2, timeout=WAIT_MS)
            for kind, name in (("wake", "wake-bot"), ("pull", "pull-chat")):
                member = page.locator(f'#buddy-list .member[data-name="{name}"]')
                member.locator(".approval-flag").click()
                settle(page)
                shot(page, out, f"approval-who-{kind}-members-{theme}.png")
                member.locator(".approval-flag").click()
                inspect(page, name)
                settle(page)
                shot(page, out, f"approval-who-{kind}-inspector-{theme}.png")
                back(page)
        finally:
            ctx.close()


def shoot_opencode_avatar(browser: Any, out: Path, world: Any, stem: str = "opencode-avatar") -> None:
    """#518: an OpenCode session in a room of its own, with a reply, light and dark on a desktop (the log,
    Members and the Inspector's large avatar) and on a phone (the log, and the
    Members sheet). ``stem`` names the files, so the same picture can be made before the change."""
    world.create_room("#opencode")
    world.add_agents("#opencode", ("open-1",))
    first = world.agent_say("#opencode", "open-1", "Starting on the parser.")
    world.agent_say("#opencode", "open-1", "Parser done: tests pass.", reply_to=first)
    world.set_member_harness("#opencode", "open-1", "opencode")
    shoot_opencode_room(browser, out, world.broker, stem)


def shoot_cloud_avatar(browser: Any, out: Path, world: Any) -> None:
    """#1072, #1256: a room with three cloud agents, ``claude-chat`` on a token Claude's connector signed in to
    (``claude.ai``), ``chatgpt-chat`` on one ChatGPT's did and ``typed-chat`` on one made in Settings. Members and the log without and with an
    uploaded Claude icon (drawn in ``badge``, nobody's logo): ``cloud-avatar-{built-in,upload}-{light,dark}``
    on a desktop and ``-phone-light`` (the log), and Home's agent rows
    ``cloud-avatar-home-{light,dark,phone-light}``. The upload is reset after."""
    from pg_suite import raw
    from playwright.sync_api import expect
    from ui_world import wait_js

    from switchboard.broker import agent_tokens, cloud_agents
    from switchboard.models import session_key

    b, web = world.broker, world.web
    world.create_room("#cloud")
    names = ("claude-chat", "chatgpt-chat", "typed-chat")
    world.add_agents("#cloud", names)
    for name, text in (
        ("claude-chat", "I read the plan. Starting on the parser."),
        ("chatgpt-chat", "I'll take the tests."),
        ("typed-chat", "On it too."),
    ):
        world.agent_say("#cloud", name, text)
    b.on_loop(cloud_agents.set_enabled, b.state, True, "alice")
    signed = b.on_loop(
        lambda: agent_tokens.make_signin(
            b.state, None, "claude-chat", "alice", "Claude", signed_in_from="claude.ai"
        )
    )
    chatgpt = b.on_loop(
        lambda: agent_tokens.make_signin(
            b.state, None, "chatgpt-chat", "alice", "ChatGPT", signed_in_from="chatgpt.com"
        )
    )
    typed = b.on_loop(lambda: agent_tokens.make(b.state, None, "typed-chat", "alice", cloud=True))

    def rewrite() -> None:
        s = b.state.store
        for name, made in zip(names, (signed, chatgpt, typed), strict=True):
            member = s.find_member(s.get_room("#cloud").id, name)
            key = session_key("cloud", "", f"token-{made['id']}:{name}")
            with s.tx():
                raw(s).execute(
                    "UPDATE participants SET harness='cloud', session_key=?, tier='cloud', tier_note='pull only'"
                    " WHERE id=?",
                    (key, member.participant_id),
                )
                raw(s).execute(
                    "UPDATE messages SET sender_harness='cloud' WHERE sender_membership_id=?",
                    (member.membership_id,),
                )
        b.state.hub.members_changed("#cloud")

    b.on_loop(rewrite)
    base = {"timezone_id": "UTC", "locale": "en-US"}
    headers = {"Origin": b.origin, "X-Switchboard": "1", "Content-Type": "image/png"}

    def room_shots(stem: str) -> None:
        for size, scheme, tag in (
            (DESKTOP, "light", "light"),
            (DESKTOP, "dark", "dark"),
            (PHONE, "light", "phone-light"),
        ):
            ctx = browser.new_context(**base, **size, color_scheme=scheme)
            ctx.set_default_timeout(WAIT_MS)
            try:
                page = ctx.new_page()
                sign_in(page, b)
                tab = page.locator('#tabs .room[data-room="#cloud"]')
                if not tab.is_visible():
                    page.click("#rooms-toggle")
                tab.click()
                expect(page.locator("#room-title")).to_have_text("cloud", timeout=WAIT_MS)
                if page.locator("#app.nav-open").count():
                    page.keyboard.press("Escape")
                wait_js(
                    page,
                    "() => document.querySelectorAll('#log .line.k-chat').length >= 3",
                    timeout_ms=WAIT_MS,
                )
                expect(page.locator("#buddy-list .member")).to_have_count(3, timeout=WAIT_MS)
                shot(page, out, f"{stem}-{tag}.png")
            finally:
                ctx.close()

    def home_shots(stem: str) -> None:
        for size, scheme, tag in (
            (DESKTOP, "light", "light"),
            (DESKTOP, "dark", "dark"),
            (PHONE, "light", "phone-light"),
        ):
            ctx = browser.new_context(**base, **size, color_scheme=scheme)
            ctx.set_default_timeout(WAIT_MS)
            try:
                page = ctx.new_page()
                sign_in(page, b)
                if not page.locator("#home-nav").is_visible():
                    page.click("#rooms-toggle")
                page.click("#home-nav")
                if page.locator("#app.nav-open").count():
                    page.keyboard.press("Escape")
                typed_row = page.locator("#home .agent-row", has_text="typed-chat")
                expect(typed_row).to_have_count(1, timeout=WAIT_MS)
                page.locator("#home .agent-row", has_text="claude-chat").scroll_into_view_if_needed()
                shot(page, out, f"{stem}-{tag}.png")
            finally:
                ctx.close()

    room_shots("cloud-avatar-built-in")
    home_shots("cloud-avatar-home")
    for scheme, args in (
        ("light", ((250, 215, 190), (200, 95, 60), "bars")),
        ("dark", ((70, 40, 30), (30, 16, 12), "bars")),
    ):
        r = web.put(f"/api/agent-icons/claude/{scheme}", content=badge(*args), headers=headers)
        assert r.status_code == 200, r.text
    try:
        room_shots("cloud-avatar-upload")
    finally:
        web.delete("/api/agent-icons/claude", headers=b.write_headers())


def shoot_grok(browser: Any, out: Path, world: Any) -> None:
    """#851: a Grok Build session in a room beside a Claude Code one: Members (its GK monogram) and the
    Inspector (``Grok Build``, the ``grok:https`` tier and its note), in light, dark and on a phone (the
    Members sheet). ``grok-{members,inspector}-{light,dark}``, ``grok-members-phone-light``."""
    from playwright.sync_api import expect
    from ui_world import wait_js

    room = "#grok"
    world.create_room(room)
    world.add_agents(room, ("grok-1", "claude-1"))
    first = world.agent_say(room, "grok-1", "Joined from Grok Build. Looking at the failing test now.")
    world.agent_say(room, "claude-1", "Thanks: the fixture is in tests/unit.", reply_to=first)
    world.set_member_harness(room, "grok-1", "grok", tier=True)
    world.set_member_harness(room, "claude-1", "claude", tier=True)
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for size, scheme, tag in (
        (DESKTOP, "light", "light"),
        (DESKTOP, "dark", "dark"),
        (PHONE, "light", "phone-light"),
    ):
        ctx = browser.new_context(**base, **size, color_scheme=scheme)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")  # a phone keeps its rooms in a drawer
            tab.click()
            expect(page.locator("#room-title")).to_have_text("grok", timeout=WAIT_MS)
            if page.locator("#app.nav-open").count():
                page.keyboard.press("Escape")
            wait_js(
                page, "() => document.querySelectorAll('#log .line.k-chat').length >= 2", timeout_ms=WAIT_MS
            )
            expect(page.locator('#buddy-list .member[data-name="grok-1"]')).to_have_count(1, timeout=WAIT_MS)
            if size is PHONE:
                page.click("#buddy-toggle")
                expect(page.locator("#app")).to_have_class(re.compile(r"\bsheet-open\b"))
                settle(page)
                shot(page, out, f"grok-members-{tag}.png")
            else:
                settle(page)
                shot(page, out, f"grok-members-{tag}.png")
                inspect(page, "grok-1")
                settle(page)
                shot(page, out, f"grok-inspector-{tag}.png")
        finally:
            ctx.close()


def shoot_opencode_room(browser: Any, out: Path, b: Any, stem: str) -> None:
    """The #opencode room of ``shoot_opencode_avatar``, as its pictures: light and dark on a desktop (the log,
    Members and the Inspector's large avatar) and on a phone (the log, and the Members sheet)."""
    from playwright.sync_api import expect
    from ui_world import wait_js

    base = {"timezone_id": "UTC", "locale": "en-US"}

    def open_room(page: Any) -> None:
        tab = page.locator('#tabs .room[data-room="#opencode"]')
        if not tab.is_visible():
            page.click("#rooms-toggle")  # a phone keeps its rooms in a drawer
        tab.click()
        expect(page.locator("#room-title")).to_have_text("opencode", timeout=WAIT_MS)
        if page.locator("#app.nav-open").count():
            page.keyboard.press("Escape")
        wait_js(page, "() => document.querySelectorAll('#log .line.k-chat').length >= 2", timeout_ms=WAIT_MS)
        expect(page.locator('#buddy-list .member[data-name="open-1"]')).to_have_count(1, timeout=WAIT_MS)

    for size, scheme, tag in (
        (DESKTOP, "light", "light"),
        (DESKTOP, "dark", "dark"),
        (PHONE, "light", "phone-light"),
    ):
        ctx = browser.new_context(**base, **size, color_scheme=scheme)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, b)
            open_room(page)
            if size is PHONE:
                shot(page, out, f"{stem}-log-{tag}.png")
                page.click("#buddy-toggle")
                expect(page.locator("#app")).to_have_class(re.compile(r"\bsheet-open\b"))
                shot(page, out, f"{stem}-members-{tag}.png")
            else:
                inspect(page, "open-1")
                shot(page, out, f"{stem}-{tag}.png")
        finally:
            ctx.close()


def shoot_opencode_upload(browser: Any, out: Path, world: Any) -> None:
    """#518: an admin uploads OpenCode's light and dark images. The #opencode room (made by
    ``shoot_opencode_avatar``, which runs first) as it looks after: ``opencode-upload-after-*``, and
    Settings → Appearance → Agent icons on OpenCode's card, ``opencode-upload-settings-*``, in light, dark
    and on the phone. The pictures are drawn in ``badge``, nobody's logo, and the uploads are reset after."""
    from playwright.sync_api import expect

    b, web = world.broker, world.web
    base = {"timezone_id": "UTC", "locale": "en-US"}
    headers = {"Origin": b.origin, "X-Switchboard": "1", "Content-Type": "image/png"}
    for scheme, args in (
        ("light", ((120, 190, 205), (40, 120, 140), "bars")),
        ("dark", ((30, 60, 70), (14, 34, 40), "bars")),
    ):
        r = web.put(f"/api/agent-icons/opencode/{scheme}", content=badge(*args), headers=headers)
        assert r.status_code == 200, r.text
    try:
        shoot_opencode_room(browser, out, b, "opencode-upload-after")
        for size, scheme, tag in (
            (DESKTOP, "light", "light"),
            (DESKTOP, "dark", "dark"),
            (PHONE, "light", "phone-light"),
        ):
            ctx = browser.new_context(**base, **size, color_scheme=scheme)
            ctx.set_default_timeout(WAIT_MS)
            try:
                page = ctx.new_page()
                sign_in(page, b)
                if size is PHONE:
                    page.click("#rooms-toggle")
                page.click("#me-settings")
                expect(page.locator("#app-dialog")).to_be_visible()
                page.click("#settings-row-appearance" if size is PHONE else "#settings-tab-appearance")
                row = page.locator('.agent-icon-row[data-harness="opencode"]')
                expect(row).to_contain_text("Your light and dark images")
                row.scroll_into_view_if_needed()
                page.evaluate("document.activeElement && document.activeElement.blur()")
                shot(page, out, f"opencode-upload-settings-{tag}.png")
            finally:
                ctx.close()
    finally:
        web.delete("/api/agent-icons/opencode", headers=b.write_headers())


def shoot_offline(browser: Any, out: Path, world: Any, *, long_outage: bool = False) -> None:
    """The page after its connection dropped (#129), in #build: the band, the You row, the
    header chip and the dimmed members (light, dark), and the phone (dark). The socket is
    closed through Playwright's WebSocket routing, and the ``/api/me`` check the page makes
    before it reconnects is held until the shot is taken."""
    from playwright.sync_api import expect

    b, n_chat = world.broker, world.n_chat
    base = {"timezone_id": "UTC", "color_scheme": "light", "locale": "en-US"}
    for name, size, scheme in (
        ("offline-light.png", DESKTOP, "light"),
        ("offline-dark.png", DESKTOP, "dark"),
        ("offline-phone-dark.png", PHONE, "dark"),
    ):
        down = {"on": False}
        live: list[Any] = []
        held: list[Any] = []
        socket, me = _offline_routes(down, live, held)

        ctx = browser.new_context(**{**base, "color_scheme": scheme}, **size)
        ctx.set_default_timeout(WAIT_MS)
        ctx.route_web_socket("**/ws", socket)
        ctx.route("**/api/me", me)
        try:
            page = ctx.new_page()
            if long_outage:
                page.clock.install()
            sign_in(page, b)
            open_build(page, n_chat)
            down["on"] = True
            with page.expect_request("**/api/me"):
                live[-1].close()
            expect(page.locator("#st-conn")).to_have_text("Reconnecting…")
            if long_outage:
                page.clock.fast_forward(120_000)
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, name)
        finally:
            down["on"] = False
            while held:
                held.pop().continue_()
            ctx.close()


def shoot_claims(browser: Any, out: Path, world: Any) -> None:
    """Outside-work claims (#293): Members before and after one agent claims a build."""
    from playwright.sync_api import expect

    room = "#ops-claims"
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for stage in ("before", "after"):
        if stage == "after":
            result = world.agent_call(room, "claude-1", "claim", key="build", ttl=3600)
            assert result["ok"], result
        for theme, ctx_args in (
            ("light", {**DESKTOP, "color_scheme": "light"}),
            ("dark", {**DESKTOP, "color_scheme": "dark"}),
            ("phone-light", {**PHONE, "color_scheme": "light"}),
        ):
            ctx = browser.new_context(**base, **ctx_args)
            ctx.set_default_timeout(WAIT_MS)
            try:
                page = ctx.new_page()
                sign_in(page, world.broker)
                tab = page.locator(f'#tabs .room[data-room="{room}"]')
                if not tab.is_visible():
                    page.click("#rooms-toggle")
                tab.click()
                if theme == "phone-light":
                    page.click("#buddy-toggle")
                mark = page.locator('#buddy-list .member[data-name="claude-1"] .m-claim')
                if stage == "after":
                    expect(mark).to_contain_text("build")
                    expect(mark).to_have_attribute("title", re.compile(r"^Expires "))
                else:
                    expect(mark).to_have_count(0)
                settle(page)
                shot(page, out, f"claims-{stage}-{theme}.png")
            finally:
                ctx.close()


def shoot_not_connected(browser: Any, out: Path, world: Any) -> None:
    """Agents that are not connected (#814): Members with the group open, and the Inspector of one of them."""
    from playwright.sync_api import expect

    room = "#ops-gone"
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1", "cursor-1", "devin-1"))
    for name, harness in (
        ("claude-1", "claude"),
        ("codex-1", "codex"),
        ("cursor-1", "cursor"),
        ("devin-1", "devin"),
    ):
        world.set_member_harness(room, name, harness)
    # a joined scripted agent is busy until it waits, and a busy one gets 2 hours: three hours is gone
    world.set_member_heard(room, "codex-1", 3 * 3600)
    world.set_member_heard(room, "cursor-1", 50 * 3600)
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for theme, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            if theme == "phone-light":
                page.click("#buddy-toggle")
            expect(page.locator("#nc-group")).to_contain_text("Not connected (2)")
            page.click("#nc-group")
            expect(page.locator('#buddy-list .member[data-name="cursor-1"]')).to_be_visible()
            settle(page)
            shot(page, out, f"not-connected-members-{theme}.png")
            page.click('#buddy-list .member[data-name="cursor-1"] .m-open')
            expect(page.locator("#insp-remove")).to_be_visible()
            settle(page)
            shot(page, out, f"not-connected-inspector-{theme}.png")
        finally:
            ctx.close()


def shoot_notifications(browser: Any, out: Path, world: Any) -> None:
    """Browser notifications (#723): Settings, Profile, Notifications, off and on. The notification itself is
    drawn by the browser and is not in a page screenshot, so the fake Notification here only grants."""
    from playwright.sync_api import expect

    stub = (
        "class N { static requestPermission() { N.permission = 'granted'; return Promise.resolve('granted'); } }"
        " N.permission = 'default'; window.Notification = N;"
    )
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for theme, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        ctx.add_init_script(stub)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            if not page.locator("#me-settings").is_visible():
                page.click("#rooms-toggle")
            page.click("#me-settings")
            row = page.locator("#settings-row-profile")
            if row.is_visible():
                row.click()
            box = page.locator("#settings-notify")
            box.scroll_into_view_if_needed()
            expect(box).to_be_visible()
            settle(page)
            shot(page, out, f"notifications-off-{theme}.png")
            box.check()
            expect(box).to_be_checked()
            settle(page)
            shot(page, out, f"notifications-on-{theme}.png")
        finally:
            ctx.close()


def shoot_webhook(browser: Any, out: Path, world: Any) -> None:
    """#723: Settings, Profile, Webhook: empty, saved (only the host is shown back), its second alert and
    quiet hours saved (#923), a failed test, and a saved webhook that is not used (a zone the server lost).
    The receiver is a local HTTPS server (``tests/fakes/tls_hook.py``) the broker is told to trust; its address
    and secret path are made up."""
    from fakes.tls_hook import TlsHook
    from playwright.sync_api import expect

    from switchboard.config import NotifyCfg

    hook = TlsHook()
    st = world.broker.state

    def arm() -> None:
        st.cfg = st.cfg.replace(notify=NotifyCfg(allow_private_webhooks=True))
        st.notifier.resolve = hook.resolve
        st.notifier.context = hook.context

    world.broker.on_loop(arm)
    base = {"timezone_id": "UTC", "locale": "en-US"}
    try:
        for theme, ctx_args in (
            ("light", {**DESKTOP, "color_scheme": "light"}),
            ("dark", {**DESKTOP, "color_scheme": "dark"}),
            ("phone-light", {**PHONE, "color_scheme": "light"}),
        ):
            ctx = browser.new_context(**base, **ctx_args)
            ctx.set_default_timeout(WAIT_MS)
            try:
                page = ctx.new_page()
                sign_in(page, world.broker)
                if not page.locator("#me-settings").is_visible():
                    page.click("#rooms-toggle")
                page.click("#me-settings")
                row = page.locator("#settings-row-profile")
                if row.is_visible():
                    row.click()
                field = page.locator("#settings-webhook-url")
                field.scroll_into_view_if_needed()
                expect(field).to_be_visible()
                settle(page)
                shot(page, out, f"webhook-empty-{theme}.png")
                hook.status = 200
                field.fill(hook.url)
                page.fill("#settings-webhook-wait", "5")
                page.click("#settings-webhook-save")
                expect(page.locator("#settings-webhook-status")).to_have_text("Saved.")
                settle(page)
                shot(page, out, f"webhook-set-{theme}.png")
                page.fill("#settings-webhook-second-url", hook.url.replace("secretsecret", "loudloud"))
                page.fill("#settings-webhook-second-after", "20")
                page.click("#settings-webhook-second-save")
                expect(page.locator("#settings-webhook-second-status")).to_have_text("Second alert saved.")
                page.fill("#settings-webhook-quiet-from", "22:00")
                page.fill("#settings-webhook-quiet-to", "07:00")
                page.fill("#settings-webhook-quiet-tz", "America/New_York")
                page.click("#settings-webhook-quiet-save")
                expect(page.locator("#settings-webhook-quiet-status")).to_have_text("Quiet hours saved.")
                page.locator("#settings-webhook-second-url").scroll_into_view_if_needed()
                page.evaluate(
                    "document.querySelector('#settings-webhook-second-url')"
                    ".closest('.settings-panel-content').scrollBy(0, -80)"
                )
                settle(page)
                shot(page, out, f"webhook-alerts-{theme}.png")
                page.locator("#settings-webhook-quiet-remove").scroll_into_view_if_needed()
                settle(page)
                shot(page, out, f"webhook-quiet-{theme}.png")
                page.locator("#settings-webhook-test").scroll_into_view_if_needed()
                hook.status_of[hook.url.split(str(hook.port), 1)[1]] = 500  # the first fails, the second goes
                page.click("#settings-webhook-test")
                expect(page.locator("#settings-webhook-second-status")).to_have_text(
                    "The test went through to the second address."
                )
                page.evaluate(  # the first result at the top, the second's below it
                    "document.querySelector('#settings-webhook-status').scrollIntoView({block: 'start'})"
                )
                settle(page)
                shot(page, out, f"webhook-tested-{theme}.png")
                hook.status_of.clear()
                page.locator("#settings-webhook-test").scroll_into_view_if_needed()
                hook.status = 500
                page.click("#settings-webhook-test")
                expect(page.locator("#settings-webhook-status")).to_contain_text("The test failed")
                settle(page)
                shot(page, out, f"webhook-failed-{theme}.png")
                hook.status = 200

                def lose_zone() -> None:  # as after a tzdata update dropped the zone (#923, F12)
                    st.store.con.execute("UPDATE webhooks SET quiet_tz='Mars/Olympus_Mons' WHERE person=0")

                world.broker.on_loop(lose_zone)
                page.reload()
                if not page.locator("#me-settings").is_visible():
                    page.click("#rooms-toggle")
                page.click("#me-settings")
                row = page.locator("#settings-row-profile")
                if row.is_visible():
                    row.click()
                problem = page.locator("#settings-webhook-problem")
                expect(problem).to_be_visible()
                page.evaluate(
                    "document.querySelector('#settings-webhook-problem').scrollIntoView({block: 'start'})"
                )
                settle(page)
                shot(page, out, f"webhook-unusable-{theme}.png")
                page.click("#settings-webhook-remove")
                expect(page.locator("#settings-webhook-status")).to_have_text("Removed.")
            finally:
                ctx.close()
    finally:
        hook.stop()


def shoot_board(browser: Any, out: Path, world: Any) -> None:
    """The review board (#80): a room of its own, after every #build shot, so none of those
    shows its board button. Its question open on the right, in light, dark and on a phone."""
    from playwright.sync_api import expect

    world.create_room("#shop-review")
    world.add_agents("#shop-review", ("claude-1", "codex-1"))
    world.seed_review("#shop-review")
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args in (
        ("board-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("board-dark.png", {**DESKTOP, "color_scheme": "dark"}),
        ("board-phone-light.png", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="#shop-review"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            page.click('#board .board-card[data-item="Q1"]')
            expect(page.locator("#board .board-detail")).to_be_visible()
            settle(page)
            shot(page, out, name)
        finally:
            ctx.close()


REVIEW_CARD_DETAIL = (
    "## Why it matters\n\n"
    "- `total()` adds the tax **before** it takes the discount off\n"
    "- the receipt shows the other order, so the two disagree by $1.60\n\n"
    "```python\nreturn tax(price) - discount\n```\n\n"
    "```mermaid\nflowchart LR\n  A[cart] --> B[tax] --> C[discount] --> D[total]\n```"
)


def shoot_review_card(browser: Any, out: Path, world: Any) -> None:
    """#423: a card whose detail is Markdown with a drawn Mermaid diagram, and a question whose
    options say who recommends them: one agent's pick, then every agent's, then a split."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    views = (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    )
    for slug, ctx_args in views:
        room = "#card-md-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        call = world.agent_call
        call(
            room,
            "codex-1",
            "review",
            action="open",
            url="https://example.com/shop/pull/7",
            head="4f2c9e1a7b30",
        )
        call(room, "codex-1", "review", action="raise", title="Discount is taken after tax",
             where="shop/cart.py:40-58", detail=REVIEW_CARD_DETAIL)  # fmt: skip
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            page.click('#board .board-card[data-item="F1"]')
            box = page.locator("#board .board-detail .md-pre").nth(1)
            box.locator("button.md-show-diagram").click()
            expect(box).to_have_class(re.compile(r"\bmd-showing-diagram\b"))
            if slug == "phone-light":
                page.locator("#board .board-detail").scroll_into_view_if_needed()
            settle(page)
            shot(page, out, "review-card-markdown-" + slug + ".png")
        finally:
            ctx.close()

    for slug, ctx_args in views:
        room = "#options-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        world.seed_review(room)
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            page.click('#board .board-card[data-item="Q1"]')
            buttons = page.locator("#board .board-detail button[data-option]")
            expect(buttons.nth(0)).to_have_text("Before tax (claude-1 recommends this)")
            if slug == "light":
                shot(page, out, "review-options-one-pick-light.png")
            world.agent_call(room, "codex-1", "review", action="concur", item="Q1", recommend=1)
            expect(buttons.nth(0)).to_have_text("Before tax (recommended by claude-1 and codex-1)")
            if slug == "phone-light":
                page.locator("#board .board-detail").scroll_into_view_if_needed()
            shot(page, out, "review-options-agreed-" + slug + ".png")
            if slug == "light":
                world.agent_call(room, "codex-1", "review", action="concur", item="Q1", recommend=2)
                expect(buttons.nth(1)).to_have_text("After tax (picked by codex-1)")
                shot(page, out, "review-options-split-light.png")
        finally:
            ctx.close()


def shoot_past_boards(browser: Any, out: Path, world: Any) -> None:
    """#886: the outcome chip of a past board. Three closed boards in one room: a pull request merged, one
    closed without merging, and one with no recorded outcome. The outcome is set through the store (the
    review row's ``pr_state``), as a close with an outcome does, so the set also runs on a build without
    the new tool field. Shots: the Past boards list, and the closed one opened read-only."""
    from playwright.sync_api import expect

    room = "#past-boards"
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    call = world.agent_call
    boards = (
        ("https://github.com/example/shop/pull/21", "merged", "Discount is taken after tax"),
        ("https://github.com/example/shop/pull/22", "closed", "Expired codes still apply"),
        ("https://github.com/example/shop/pull/23", "", "Codes are case-sensitive"),
    )
    for url, _state, title in boards:
        call(room, "codex-1", "review", action="open", url=url, head="4f2c9e1a7b30")
        call(room, "codex-1", "review", action="raise", title=title, where="shop/cart.py:40",
             detail="Found while reading the diff.")  # fmt: skip
        call(room, "claude-1", "review", action="concede", item="F1")
        call(room, "codex-1", "review", action="close", url=url, reason="the pull request is done")

    def set_outcomes() -> None:
        store = world.broker.state.store
        row = store.get_room(room)
        for url, state, _title in boards:
            if state:
                store.set_review(store.review_for_url(row.id, url)["id"], pr_state=state)

    world.broker.on_loop(set_outcomes)

    def clip_of(page: Any, *selectors: str, pad: int = 8) -> dict[str, float]:
        """The box around every element ``selectors`` name, measured in one evaluate after the page settles."""
        settle(page)
        return page.evaluate(
            "([sels, pad]) => { const r = sels.map(s => document.querySelector(s).getBoundingClientRect());"
            " const x0 = Math.min(...r.map(b => b.left)) - pad, y0 = Math.min(...r.map(b => b.top)) - pad;"
            " return {x: x0, y: y0, width: Math.max(...r.map(b => b.right)) + pad - x0,"
            " height: Math.max(...r.map(b => b.bottom)) + pad - y0}; }",
            [list(selectors), pad],
        )

    base = {"timezone_id": "UTC", "locale": "en-US"}
    views = (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    )
    for slug, ctx_args in views:
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "past-boards-toggle")
            expect(page.locator("#board .past-board-row")).to_have_count(3)
            shot(
                page,
                out,
                "past-boards-" + slug + ".png",
                clip_of(page, ".past-boards-title", ".past-boards-list"),
            )
            if slug != "phone-light":
                page.locator("#board [data-past-board]").nth(1).click()
                expect(page.locator("#board .board-head")).to_contain_text("Read-only")
                shot(page, out, "past-board-closed-" + slug + ".png", clip_of(page, "#board .board-head"))
        finally:
            ctx.close()


def shoot_review_abstain(browser: Any, out: Path, world: Any) -> None:
    """#785: a question whose other agent abstained. The card names them and treats the remaining
    pick as the recommendation. Light, once, also shows the card still waiting, before anyone
    abstains."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    room = "#abstain-before"
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    world.seed_review(room)
    ctx = browser.new_context(**base, **DESKTOP, color_scheme="light")
    ctx.set_default_timeout(WAIT_MS)
    try:
        page = ctx.new_page()
        sign_in(page, world.broker)
        tab = page.locator('#tabs .room[data-room="' + room + '"]')
        if not tab.is_visible():
            page.click("#rooms-toggle")
        tab.click()
        head_click(page, "board-toggle")
        page.click('#board .board-card[data-item="Q1"]')
        expect(page.locator("#board .board-detail .board-consensus")).to_have_text(
            "Waiting for codex-1 to agree or pick another."
        )
        settle(page)
        shot(page, out, "review-abstained-before-light.png")
    finally:
        ctx.close()
    for slug, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        room = "#abstain-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        world.seed_review(room)
        world.agent_call(room, "codex-1", "review", action="abstain", item="Q1")
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            page.click('#board .board-card[data-item="Q1"]')
            expect(page.locator("#board .board-detail .board-consensus")).to_have_text("abstained: codex-1.")
            if slug == "phone-light":
                page.locator("#board .board-detail").scroll_into_view_if_needed()
            settle(page)
            shot(page, out, "review-abstained-" + slug + ".png")
        finally:
            ctx.close()


def shoot_contest_flow(browser: Any, out: Path, world: Any) -> None:
    """#424: a contested finding waits in Agents working on its raiser, then, once the raiser insists,
    comes to Needs you with both reasons beside each other."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for slug, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        room = "#contest-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        call = world.agent_call
        call(
            room,
            "codex-1",
            "review",
            action="open",
            url="https://example.com/shop/pull/7",
            head="4f2c9e1a7b30",
        )
        call(room, "codex-1", "review", action="raise", title="Rounding drops a cent on $19.99",
             where="shop/money.py:8", detail="Half-up rounding, but the ledger rounds half-even.")  # fmt: skip
        call(room, "claude-1", "review", action="contest", item="F1",
             reason="the ledger is the one to change: half-up is what the receipt shows")  # fmt: skip
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            page.click('#board .board-card[data-item="F1"]')
            expect(page.locator('#board .lane-working .board-card[data-item="F1"]')).to_be_visible()
            if slug == "phone-light":
                page.locator("#board .board-detail").scroll_into_view_if_needed()
            shot(page, out, "contest-waiting-" + slug + ".png")
            call(room, "codex-1", "review", action="insist", item="F1",
                 reason="the ledger is the books: the receipt has to match it")  # fmt: skip
            expect(page.locator('#board .lane-you .board-card[data-item="F1"]')).to_be_visible()
            expect(page.locator("#board .board-insist")).to_have_count(1)
            if slug == "phone-light":
                page.locator("#board .board-detail").scroll_into_view_if_needed()
            shot(page, out, "contest-insisted-" + slug + ".png")
        finally:
            ctx.close()


def shoot_board_tabs(browser: Any, out: Path, world: Any) -> None:
    """#445: a room with two open boards. Tabs on the header's first row name each pull request and
    count what needs a person on it; the second board is on show, with its own lanes."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for slug, size, scheme in (
        ("light", DESKTOP, "light"),
        ("dark", DESKTOP, "dark"),
        ("phone-light", PHONE, "light"),
    ):
        room = "#tabs-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        world.seed_review(room, "https://github.com/example/shop/pull/7")
        world.seed_second_review(room)
        ctx = browser.new_context(**base, **size, color_scheme=scheme)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            expect(page.locator("#board .board-tab")).to_have_count(2)
            page.locator("#board .board-tab").nth(1).click()
            page.click('#board .board-card[data-item="Q1"]')
            expect(page.locator("#board .board-detail")).to_be_visible()
            settle(page)
            shot(page, out, "board-tabs-" + slug + ".png")
        finally:
            ctx.close()


def shoot_gitlab_lines(browser: Any, out: Path, world: Any) -> None:
    """#442: a GitLab finding's Lines row, on a merge request: the lines at the board's head commit and
    the file in the MR diff, each labelled for what it opens. The fixed finding's card, in light, dark
    and on a phone."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for slug, size, scheme in (
        ("light", DESKTOP, "light"),
        ("dark", DESKTOP, "dark"),
        ("phone-light", PHONE, "light"),
    ):
        room = "#gitlab-lines-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        world.seed_review(room, "https://gitlab.com/example-group/shop/-/merge_requests/12")
        ctx = browser.new_context(**base, **size, color_scheme=scheme)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            page.click('#board .board-card[data-item="F2"]')
            detail = page.locator("#board .board-detail")
            expect(detail.locator("dd a.board-link").first).to_be_visible()
            if size is PHONE:
                detail.scroll_into_view_if_needed()
            settle(page)
            shot(page, out, "gitlab-lines-" + slug + ".png")
        finally:
            ctx.close()


def shoot_icon_theme(browser: Any, out: Path, world: Any) -> None:
    """#443: Codex's and Cursor's icons follow the saved Theme, not only the system's scheme. The
    welcome page's harness cards, with Theme set to Dark on a light system, Light on a dark one, and
    Dark on a light phone. (The page's data-theme is what Settings saves.)"""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, size, scheme, theme in (
        ("icon-theme-dark-on-light.png", DESKTOP, "light", "dark"),
        ("icon-theme-light-on-dark.png", DESKTOP, "dark", "light"),
        ("icon-theme-dark-on-light-phone.png", PHONE, "light", "dark"),
    ):
        ctx = browser.new_context(**base, **size, color_scheme=scheme)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.empty)
            expect(page.locator("#empty")).to_be_visible()
            page.evaluate("t => { document.documentElement.dataset.theme = t; }", theme)
            cursor = page.locator(".harness-head .avatar.h-cursor")
            cursor.scroll_into_view_if_needed()
            expect(cursor).to_be_visible()
            settle(page)
            shot(page, out, name)
        finally:
            ctx.close()


def shoot_outdated_board(browser: Any, out: Path, world: Any) -> None:
    """#291: the same open finding before and after an agent moves the board's head."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for slug, size, scheme in (
        ("light", DESKTOP, "light"),
        ("dark", DESKTOP, "dark"),
        ("phone-light", PHONE, "light"),
    ):
        room = "#outdated-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        world.seed_review(room)
        ctx = browser.new_context(**base, **size, color_scheme=scheme)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            page.click('#board .board-card[data-item="F3"]')
            detail = page.locator("#board .board-detail")
            expect(detail).to_be_visible()
            if size is PHONE:
                detail.scroll_into_view_if_needed()
            settle(page)
            shot(page, out, "outdated-before-" + slug + ".png")
            moved = world.agent_call(
                room,
                "codex-1",
                "review",
                action="open",
                url="https://example.com/shop/pull/7",
                head="7b9c2a4d6e8f",
            )
            assert moved["ok"], moved
            expect(detail.locator(".board-outdated")).to_have_text("Outdated at 7b9c2a4")
            if size is PHONE:
                detail.scroll_into_view_if_needed()
            settle(page)
            shot(page, out, "outdated-after-" + slug + ".png")
        finally:
            ctx.close()


def shoot_proof_board(browser: Any, out: Path, world: Any) -> None:
    """#251: a contested card before the fix, then the proof awaiting the raiser's check."""
    from playwright.sync_api import expect

    for slug, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        room = "#proof-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        world.seed_review(room)
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            page.click('#board .board-card[data-item="F3"]')
            expect(page.locator("#board .board-side")).to_have_count(2)
            if slug == "phone-light":
                page.locator("#board .board-detail").scroll_into_view_if_needed()
            settle(page)
            shot(page, out, "proof-before-" + slug + ".png")
            world.agent_call(room, "claude-1", "review", action="concede", item="F3")
            world.agent_call(
                room,
                "claude-1",
                "review",
                action="fix",
                item="F3",
                commit="abc1234",
                proof="tests/test_money.py::test_rounding",
            )
            expect(page.locator('#board .lane-working .board-card[data-item="F3"]')).to_be_visible()
            expect(page.locator("#board .board-detail .board-rows")).to_contain_text("Proof")
            if slug == "phone-light":
                page.locator("#board .board-detail").scroll_into_view_if_needed()
            settle(page)
            shot(page, out, "proof-after-" + slug + ".png")
        finally:
            ctx.close()


def center(page: Any, selector: str) -> None:
    """Scroll ``selector`` to the middle of the page, as ``reveal`` does for the nearest edge: one
    evaluate, so a redraw of the board between finding the card and scrolling can't fail it."""
    page.evaluate(
        "s => { const e = document.querySelector(s); if (e) e.scrollIntoView({ block: 'center' }); }",
        selector,
    )


def shoot_confirmed_check(browser: Any, out: Path, world: Any) -> None:
    """#427: a fix still waiting for its raiser has no check; once the raiser confirms it, its
    card gets a green one in the corner. On a phone the lanes stack, so the shot scrolls the card
    into view. It waits for the card to move, never for the check: the same script shoots the
    board before the change."""
    from playwright.sync_api import expect

    for slug, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        room = "#check-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        world.seed_review(room)
        call = world.agent_call
        call(room, "claude-1", "review", action="concede", item="F3")
        call(room, "claude-1", "review", action="fix", item="F3", commit="abc1234",
             proof="tests/test_money.py::test_rounding")  # fmt: skip
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            waiting = page.locator('#board .lane-working .board-card[data-item="F3"]')
            expect(waiting).to_contain_text("Fixed")
            if slug == "phone-light":
                center(page, '#board .lane-working .board-card[data-item="F3"]')
            shot(page, out, "check-waiting-" + slug + ".png")
            call(room, "codex-1", "review", action="confirm", item="F3")
            confirmed = page.locator('#board .lane-settled .board-card[data-item="F3"]')
            expect(confirmed).to_contain_text("confirmed by codex-1")
            if slug == "phone-light":
                center(page, '#board .lane-settled .board-card[data-item="F3"]')
            shot(page, out, "check-confirmed-" + slug + ".png")
        finally:
            ctx.close()


def reveal(page: Any, selector: str) -> None:
    """Scroll ``selector`` into view if it isn't. Not Locator.scroll_into_view_if_needed: the
    board is redrawn by every live frame, and that call fails if the element is replaced while
    it waits for it to be stable."""
    page.evaluate(
        "s => { const e = document.querySelector(s); if (e) e.scrollIntoView({ block: 'nearest' }); }",
        selector,
    )


def shoot_handoff_board(browser: Any, out: Path, world: Any) -> None:
    """#252, #425: Hand off in the board's header, in its states: locked with what is left,
    ready, the exact one-review plan in the dialog, then the chosen agent's handoff. Each shot
    scrolls Hand off into view first, which costs nothing where it is already on screen (the
    header, with the phone's sticky one) and shows where a person had to go before #425, when
    it was a card in the Settled lane."""
    from playwright.sync_api import expect

    for slug, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        room = "#handoff-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        call = world.agent_call
        call(room, "codex-1", "review", action="open", url="https://example.com/shop/pull/7")
        call(room, "codex-1", "review", action="raise", title="Tax is applied before discount",
             where="shop/cart.py:40-58", detail="The receipt uses the discounted total.")  # fmt: skip
        call(
            room, "claude-1", "review", action="contest", item="F1", reason="The old order matched the ledger"
        )
        call(room, "claude-1", "review", action="ask", title="Discount before or after tax?",
             options=["Before tax", "After tax"], recommend=1)  # fmt: skip
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            handoff = page.locator("#board-handoff")
            expect(handoff).to_be_disabled()
            reveal(page, "#board-handoff")
            shot(page, out, "handoff-blocked-" + slug + ".png")
            page.click('#board .board-card[data-item="F1"]')
            page.select_option("#board-owner", "claude-1")
            page.click("#board-concede")
            expect(page.locator('#board .board-card[data-item="F1"]')).to_contain_text("Being fixed")
            call(room, "claude-1", "review", action="fix", item="F1", commit="abc1234",
                 proof="tests/test_cart.py::test_tax_order")  # fmt: skip
            call(room, "codex-1", "review", action="confirm", item="F1")
            expect(page.locator('#board .lane-settled .board-card[data-item="F1"]')).to_contain_text(
                "confirmed by codex-1"
            )
            page.click('#board .board-card[data-item="Q1"]')
            page.locator('#board .board-detail button[data-option="0"]').click()
            expect(handoff).to_be_enabled()
            reveal(page, "#board-handoff")
            shot(page, out, "handoff-ready-" + slug + ".png")
            handoff.click()
            expect(page.locator("#app-dialog .handoff-comment")).to_contain_text("shop/cart.py:58")
            if slug == "phone-light":
                page.locator("#app-dialog-agent").scroll_into_view_if_needed()
            shot(page, out, "handoff-dialog-" + slug + ".png")
            page.click("#app-dialog-action")
            expect(page.locator("#board-status")).to_have_text("Handed off to codex-1")
            reveal(page, "#board-handoff-status")
            shot(page, out, "handoff-after-" + slug + ".png")
        finally:
            ctx.close()


def shoot_review_guide(browser: Any, out: Path, world: Any) -> None:
    """The pictures of docs/guide/review-board.md (#586), light only, each clipped to what it shows: a
    fixed finding's card, a contested one with both sides and your choices, a room with two open boards
    as tabs, Hand off unlocked, and its dialog. The pull requests are the made-up shop ones."""
    from playwright.sync_api import expect

    pr = "https://github.com/example/shop/pull/7"
    base = {"timezone_id": "UTC", "locale": "en-US", "color_scheme": "light", **DESKTOP}

    def clip_of(page: Any, *selectors: str, pad: int = 8) -> dict[str, float]:
        """The box around every element ``selectors`` name, with ``pad`` px around it. It waits for the
        page to settle first and measures in one evaluate: every live frame redraws the board, and a
        box taken element by element can land between two redraws."""
        for sel in selectors:
            expect(page.locator(sel).first).to_be_visible()
        settle(page)
        return page.evaluate(
            "([sels, pad]) => { const r = sels.map(s => document.querySelector(s).getBoundingClientRect());"
            " const x0 = Math.min(...r.map(b => b.left)) - pad, y0 = Math.min(...r.map(b => b.top)) - pad;"
            " return {x: x0, y: y0, width: Math.max(...r.map(b => b.right)) + pad - x0,"
            " height: Math.max(...r.map(b => b.bottom)) + pad - y0}; }",
            [list(selectors), pad],
        )

    def open_board(page: Any, room: str) -> None:
        sign_in(page, world.broker)
        tab = page.locator('#tabs .room[data-room="' + room + '"]')
        if not tab.is_visible():
            page.click("#rooms-toggle")
        tab.click()
        head_click(page, "board-toggle")

    # a fixed finding's card, and a contested one's, from the board with an item in every lane
    room = "#guide-cards"
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    world.seed_review(room, pr)
    ctx = browser.new_context(**base)
    ctx.set_default_timeout(WAIT_MS)
    try:
        page = ctx.new_page()
        open_board(page, room)
        page.click('#board .board-card[data-item="F2"]')
        expect(page.locator("#board .board-detail .board-rows")).to_contain_text("Proof")
        shot(page, out, "guide-review-card.png", clip_of(page, "#board .board-detail"))
        page.click('#board .board-card[data-item="F3"]')
        expect(page.locator("#board .board-side")).to_have_count(2)
        shot(page, out, "guide-review-contested.png", clip_of(page, "#board .board-detail"))
    finally:
        ctx.close()

    # two open boards: tabs on the header's first row, the first on show
    room = "#guide-tabs"
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    world.seed_review(room, pr)
    world.seed_second_review(room)
    ctx = browser.new_context(**base)
    ctx.set_default_timeout(WAIT_MS)
    try:
        page = ctx.new_page()
        open_board(page, room)
        expect(page.locator("#board .board-tab")).to_have_count(2)
        shot(page, out, "guide-review-tabs.png", clip_of(page, "#board .board-head", "#board .board-lanes"))
    finally:
        ctx.close()

    # Hand off unlocked, and the dialog that previews the one review: you rule on a contested finding and
    # answer the question, and the agents fix and confirm, as in shoot_handoff_board
    room = "#guide-handoff"
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    call = world.agent_call
    call(room, "codex-1", "review", action="open", url=pr, head="4f2c9e1a7b30")
    call(room, "codex-1", "review", action="raise", title="Discount is taken after tax",
         where="shop/cart.py:40-58", detail="The receipt uses the discounted total.")  # fmt: skip
    call(room, "claude-1", "review", action="contest", item="F1", reason="The old order matched the ledger")
    call(room, "claude-1", "review", action="ask", title="Discount before or after tax?",
         options=["Before tax", "After tax"], recommend=1)  # fmt: skip
    ctx = browser.new_context(**base)
    ctx.set_default_timeout(WAIT_MS)
    try:
        page = ctx.new_page()
        open_board(page, room)
        page.click('#board .board-card[data-item="F1"]')
        page.select_option("#board-owner", "claude-1")
        page.click("#board-concede")
        expect(page.locator('#board .board-card[data-item="F1"]')).to_contain_text("Being fixed")
        call(room, "claude-1", "review", action="fix", item="F1", commit="abc1234",
             proof="tests/test_cart.py::test_tax_order")  # fmt: skip
        call(room, "codex-1", "review", action="confirm", item="F1")
        expect(page.locator('#board .lane-settled .board-card[data-item="F1"]')).to_contain_text(
            "confirmed by codex-1"
        )
        page.click('#board .board-card[data-item="Q1"]')
        page.locator('#board .board-detail button[data-option="0"]').click()
        expect(page.locator("#board-handoff")).to_be_enabled()
        page.click('#board .board-card[data-item="Q1"]')  # close the card: the lanes get the width back
        expect(page.locator("#board .board-detail")).to_have_count(0)
        shot(
            page, out, "guide-review-handoff.png", clip_of(page, "#board .board-head", "#board .board-lanes")
        )
        page.click("#board-handoff")
        expect(page.locator("#app-dialog .handoff-comment")).to_contain_text("shop/cart.py:58")
        shot(page, out, "guide-review-dialog.png", clip_of(page, "#app-dialog", pad=0))
    finally:
        ctx.close()


def shoot_mentions(browser: Any, out: Path, world: Any) -> None:
    """The @ popover on a mid-name match (issue #112): a room of its own, with agent names long
    enough that "@skill" matches inside one, not at its start. Light, dark and a phone."""
    from playwright.sync_api import expect

    world.create_room("#ops-room")
    world.add_agents("#ops-room", ("darius-skills-agent", "mr-owner-2"))
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args in (
        ("mention-midname-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("mention-midname-dark.png", {**DESKTOP, "color_scheme": "dark"}),
        ("mention-midname-phone-light.png", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="#ops-room"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            # The popover lists the room's members that match, and the page doesn't redo it when they
            # arrive: typed before their frame, "@skill" shows nothing for good. Wait for them, as
            # open_build does for #build (the dark shot of CI's run 39835655650 lost this race)
            expect(page.locator("#buddy-list .member")).to_have_count(2)
            type_in(page, "@skill")
            expect(page.locator("#mentions")).to_be_visible()
            expect(page.locator("#men-darius-skills-agent")).to_be_visible()
            shot(page, out, name)
        finally:
            ctx.close()


def shoot_mention_highlight(browser: Any, out: Path, world: Any) -> None:
    """The composer's mirror layer behind #input (issue #110), in #build: @claude-1 (an active
    member) gets the same highlighted look a sent message's mention gets, the moment it's typed;
    @nobody (no such member or person) stays plain text. Light, dark and a phone."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args in (
        ("mention-highlight-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("mention-highlight-dark.png", {**DESKTOP, "color_scheme": "dark"}),
        ("mention-highlight-phone-light.png", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            open_build(page, world.n_chat)
            type_in(page, "ask @claude-1 to take a look, cc @nobody")
            expect(page.locator("#input-mirror .mention-hl")).to_have_text("@claude-1")
            shot(page, out, name)
            clear_input(page)
        finally:
            ctx.close()


def shoot_broadcast_popover(browser: Any, out: Path, world: Any) -> None:
    """@here/@everyone (issue #111): the @ popover, above the agent list, each with its own
    one-line description. A room of its own; light, dark and the phone."""
    from playwright.sync_api import expect

    world.create_room("#ops-broadcast")
    world.add_agents("#ops-broadcast", ("claude-1", "codex-1"))
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args in (
        ("broadcast-popover-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("broadcast-popover-dark.png", {**DESKTOP, "color_scheme": "dark"}),
        ("broadcast-popover-phone-light.png", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="#ops-broadcast"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            type_in(page, "@")
            expect(page.locator("#men-here")).to_be_visible()
            expect(page.locator("#men-everyone")).to_be_visible()
            shot(page, out, name)
        finally:
            ctx.close()


def shoot_broadcast_mention(browser: Any, out: Path, world: Any) -> None:
    """A sent @everyone message (issue #111), styled as a mention in the log (#110) the same
    way a real @name is. The same room as shoot_broadcast_popover, one message posted once;
    light, dark and the phone."""
    from playwright.sync_api import expect

    world.say("ops-broadcast", "@everyone the deploy's done, status check when you can")
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args in (
        ("broadcast-mention-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("broadcast-mention-dark.png", {**DESKTOP, "color_scheme": "dark"}),
        ("broadcast-mention-phone-light.png", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="#ops-broadcast"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#log .md-mention").last).to_have_text("@everyone")
            shot(page, out, name)
        finally:
            ctx.close()


def shoot_humans_popover(browser: Any, out: Path, world: Any) -> None:
    """@humans (issue #138): the @ popover, leading @here/@everyone, with its own one-line
    description. A room of its own; light, dark and the phone."""
    from playwright.sync_api import expect

    world.create_room("#ops-humans")
    world.add_agents("#ops-humans", ("claude-1", "codex-1"))
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args in (
        ("humans-popover-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("humans-popover-dark.png", {**DESKTOP, "color_scheme": "dark"}),
        ("humans-popover-phone-light.png", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="#ops-humans"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            type_in(page, "@")
            expect(page.locator("#men-humans")).to_be_visible()
            expect(page.locator("#men-here")).to_be_visible()
            expect(page.locator("#men-everyone")).to_be_visible()
            shot(page, out, name)
        finally:
            ctx.close()


def shoot_humans_mention(browser: Any, out: Path, world: Any) -> None:
    """An agent's own @humans message (issue #138), styled as a mention in the log (#110) the
    same way a real @name is -- from the agent's say(), not a person's broadcast. The same room
    as shoot_humans_popover, one message posted once; light, dark and the phone."""
    from playwright.sync_api import expect

    world.agent_say(
        "#ops-humans", "codex-1", "@humans need a call: ship the migration now or wait for the freeze?"
    )
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args in (
        ("humans-mention-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("humans-mention-dark.png", {**DESKTOP, "color_scheme": "dark"}),
        ("humans-mention-phone-light.png", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="#ops-humans"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#log .md-mention").last).to_have_text("@humans")
            shot(page, out, name)
        finally:
            ctx.close()


def shoot_room_badges(browser: Any, out: Path, world: Any) -> None:
    """Room badges (#109): the sidebar's red count for a message addressed to the person (an
    @mention here) beside the quiet dot for other agent chatter, in the same room list, so the
    two never look alike. Two rooms of their own, left as they are while #build stays open;
    light, dark and the phone's rooms drawer."""
    from conftest import TEST_HUMAN
    from playwright.sync_api import expect

    world.create_room("#ops-watch")
    world.create_room("#ops-mentioned")
    world.add_agents("#ops-watch", ("scout",))
    world.add_agents("#ops-mentioned", ("scout",))
    world.agent_say("#ops-watch", "scout", "running the nightly sweep now, nothing urgent")
    world.agent_say("#ops-mentioned", "scout", f"@{TEST_HUMAN} the sweep found something, can you look?")

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args in (
        ("room-badges-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("room-badges-dark.png", {**DESKTOP, "color_scheme": "dark"}),
        ("room-badges-phone-light.png", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            watch_tab = page.locator('#tabs .room[data-room="#ops-watch"]')
            mentioned_tab = page.locator('#tabs .room[data-room="#ops-mentioned"]')
            if not watch_tab.is_visible():
                page.click("#rooms-toggle")
            # wait for each room's marker (its badge or its dot) to land before shooting
            expect(watch_tab.locator(".badge, .dot")).to_be_visible()
            expect(mentioned_tab.locator(".badge, .dot")).to_be_visible()
            shot(page, out, name)
        finally:
            ctx.close()


def shoot_focus_mode(browser: Any, out: Path, world: Any) -> None:
    """Focus mode (#99): the header toggle collapses agent chat not addressed to the person to
    one line - the same addressedToMe check as the room badges (#109) - while a reply to their
    own message stays expanded. A room of its own, left with Focus on; light, dark and the
    phone."""
    from playwright.sync_api import expect
    from ui_world import wait_js

    world.create_room("#focus-demo")
    world.add_agents("#focus-demo", ("scout",))
    asked = world.say("focus-demo", "any update on the sweep?")
    world.agent_say("#focus-demo", "scout", "on it, checking now", reply_to=asked)
    world.agent_say("#focus-demo", "scout", "ran the full sweep: nothing out of range, logs attached")
    world.agent_say("#focus-demo", "scout", "closing this out unless you want a second pass")

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args in (
        ("focus-mode-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("focus-mode-dark.png", {**DESKTOP, "color_scheme": "dark"}),
        ("focus-mode-phone-light.png", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="#focus-demo"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text("focus-demo", timeout=WAIT_MS)
            wait_js(
                page, "() => document.querySelectorAll('#log .line.k-chat').length >= 4", timeout_ms=WAIT_MS
            )
            head_click(page, "focus-toggle")
            expect(page.locator("#focus-toggle")).to_have_attribute("aria-pressed", "true")
            expect(page.locator(".collapsed-line").first).to_be_visible()
            shot(page, out, name)
        finally:
            ctx.close()


def shoot_wake_settings(browser: Any, out: Path, world: Any) -> None:
    """Default wake budget and hop limit, and a room's own rate (#131): Settings' New rooms
    group (budget and hop limit beside the existing room rules default; light, dark), and a
    room's own Wake settings dialog with its one line under each limit (light, dark, phone).
    Neither Save is clicked, so nothing here changes the seeded world for a shot after it."""
    from playwright.sync_api import expect

    world.create_room("#wake-demo")

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args in (
        ("settings-rooms-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("settings-rooms-dark.png", {**DESKTOP, "color_scheme": "dark"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            page.click("#me-settings")
            expect(page.locator("#app-dialog")).to_be_visible()
            page.click("#settings-tab-rooms")  # Settings is tabbed (#232); New rooms isn't the default
            page.fill("#settings-budget", "120")
            page.fill("#settings-hops", "0")
            page.locator("#settings-hops-hint").scroll_into_view_if_needed()
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, name)
        finally:
            ctx.close()

    for name, ctx_args in (
        ("wake-settings-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("wake-settings-dark.png", {**DESKTOP, "color_scheme": "dark"}),
        ("wake-settings-phone-light.png", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="#wake-demo"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text("wake-demo", timeout=WAIT_MS)
            head_click(page, "room-wake")
            expect(page.locator("#app-dialog")).to_be_visible()
            page.fill("#app-dialog-budget", "300")
            page.fill("#app-dialog-hops", "0")
            expect(page.locator("#app-dialog-hops-hint")).to_contain_text("0 means no limit")
            quiet = page.locator("#app-dialog-quiet")  # a quiet room (#975); absent before it
            if quiet.count():
                quiet.check()
                page.locator("#app-dialog-quiet-hint").scroll_into_view_if_needed()
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, name)
        finally:
            ctx.close()


def shoot_coordinator(browser: Any, out: Path, world: Any) -> None:
    """A room's coordinator (#976): the member panel's Coordinator… dialog with Quiet and Boards
    ticked (light, dark, phone), and the room after Save, its member row marked and the notice naming
    the agent (light). Only the last context saves, so the dialog shots show a first naming."""
    from playwright.sync_api import expect

    world.create_room("#coord-demo")
    world.add_agents("#coord-demo", ("claude-1", "codex-1"))

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args, save in (
        ("coordinator-dialog-light.png", {**DESKTOP, "color_scheme": "light"}, False),
        ("coordinator-dialog-dark.png", {**DESKTOP, "color_scheme": "dark"}, False),
        ("coordinator-dialog-phone-light.png", {**PHONE, "color_scheme": "light"}, False),
        ("coordinator-named-light.png", {**DESKTOP, "color_scheme": "light"}, True),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="#coord-demo"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text("coord-demo", timeout=WAIT_MS)
            member = page.locator('#buddy-list .member[data-name="claude-1"]')
            if ctx_args["viewport"] == PHONE["viewport"]:  # the phone keeps Members in a sheet
                page.click("#buddy-toggle")
            member.click()
            page.click("#insp-coordinator")
            dialog = page.locator("#app-dialog")
            expect(dialog).to_be_visible()
            dialog.get_by_label("Quiet", exact=True).check()
            dialog.get_by_label("Boards", exact=True).check()
            page.evaluate("document.activeElement && document.activeElement.blur()")
            if save:
                dialog.get_by_role("button", name="Save").click()
                expect(page.locator("#log")).to_contain_text("named claude-1 the room's coordinator")
                expect(member).to_contain_text("coordinator")
            shot(page, out, name)
        finally:
            ctx.close()


def shoot_ready_line(browser: Any, out: Path, world: Any) -> None:
    """A review board's ready line (#985). The same review in three rooms: codex-1 raised a finding and
    claude-1 fixed it. #ready-none has no coordinator, so there is no line (the before, light). In #ready-not
    a person names claude-2 the coordinator, and the line names what is missing (light, dark). In #ready-yes
    the fix is confirmed, codex-1 gives its verdict and the coordinator reports CI passing at the fix's
    commit: "Ready at <sha>" (light, dark, phone)."""
    from playwright.sync_api import expect

    fix = "9a1b2c3d4e5f"
    call = world.agent_call
    for room in ("#ready-none", "#ready-not", "#ready-yes"):
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1", "claude-2"))
        call(room, "codex-1", "review", action="open", url="https://github.com/example/shop/pull/7",
             head="4f2c9e1a7b30")  # fmt: skip
        call(room, "codex-1", "review", action="raise", title="Discount is taken after tax",
             where="shop/cart.py:40", detail="Found while reading the diff.")  # fmt: skip
        call(room, "claude-1", "review", action="concede", item="F1")
        call(room, "claude-1", "review", action="fix", item="F1", commit=fix, proof="test_cart")
    call("#ready-yes", "codex-1", "review", action="confirm", item="F1")
    call("#ready-yes", "codex-1", "review", action="verdict", head=fix)
    call("#ready-yes", "claude-2", "review", action="report", ci="passing", head=fix)

    base = {"timezone_id": "UTC", "locale": "en-US"}
    named: set[str] = set()
    for name, room, ctx_args in (
        ("ready-none-light.png", "#ready-none", {**DESKTOP, "color_scheme": "light"}),
        ("ready-not-light.png", "#ready-not", {**DESKTOP, "color_scheme": "light"}),
        ("ready-not-dark.png", "#ready-not", {**DESKTOP, "color_scheme": "dark"}),
        ("ready-yes-light.png", "#ready-yes", {**DESKTOP, "color_scheme": "light"}),
        ("ready-yes-dark.png", "#ready-yes", {**DESKTOP, "color_scheme": "dark"}),
        ("ready-yes-phone-light.png", "#ready-yes", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text(room[1:], timeout=WAIT_MS)
            if room != "#ready-none" and room not in named:  # a person names it, in the composer
                page.fill("#input", "/coordinator claude-2 none")
                page.press("#input", "Enter")
                expect(page.locator("#log")).to_contain_text("named claude-2 the room's coordinator")
                named.add(room)
            if room != "#ready-none":  # the member list marks it before the picture is taken
                lead = page.locator('#buddy-list .member[data-name="claude-2"]')
                expect(lead).to_contain_text("coordinator")
            head_click(page, "board-toggle")
            expect(page.locator("#board .board-card")).not_to_have_count(0)
            if room == "#ready-none":
                expect(page.locator("#board-ready")).to_have_count(0)
            elif room == "#ready-not":
                expect(page.locator("#board-ready")).to_contain_text("Not ready")
            else:
                expect(page.locator("#board-ready")).to_have_text(f"Ready at {fix}")
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, name)
        finally:
            ctx.close()


def shoot_room_rename(browser: Any, out: Path, world: Any) -> None:
    """The small title dialog and its result (#316), before and after in light, dark and phone."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for suffix, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        old, new = "#sprint-" + suffix + "-typo", "#sprint-" + suffix
        world.create_room(old)
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + old + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            page.click("#room-title-button")
            expect(page.locator("#app-dialog-name")).to_be_focused()
            page.fill("#app-dialog-name", new)
            shot(page, out, "room-rename-before-" + suffix + ".png")
            page.click("#app-dialog-action")
            expect(page.locator("#room-title")).to_have_text(new[1:])
            expect(page.locator("#log")).to_contain_text("renamed " + old + " to " + new)
            shot(page, out, "room-rename-after-" + suffix + ".png")
        finally:
            ctx.close()


def shoot_settings_tabs(browser: Any, out: Path, world: Any) -> None:
    """Settings' tabbed layout (#232, closes #212): the Appearance group on a desktop (light,
    dark), and on a phone the group list and one group's own page (light)."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for name, ctx_args in (
        ("settings-appearance-light.png", {**DESKTOP, "color_scheme": "light"}),
        ("settings-appearance-dark.png", {**DESKTOP, "color_scheme": "dark"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            page.click("#me-settings")
            expect(page.locator("#app-dialog")).to_be_visible()
            page.click("#settings-tab-appearance")
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, name)
        finally:
            ctx.close()

    for name, ctx_args in (
        ("settings-phone-list-light.png", {**PHONE, "color_scheme": "light"}),
        ("settings-phone-list-dark.png", {**PHONE, "color_scheme": "dark"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            page.click("#rooms-toggle")
            page.click("#me-settings")
            expect(page.locator("#settings-list")).to_be_visible()
            shot(page, out, name)
        finally:
            ctx.close()

    ctx = browser.new_context(**base, **PHONE, color_scheme="light")
    ctx.set_default_timeout(WAIT_MS)
    try:
        page = ctx.new_page()
        sign_in(page, world.broker)
        page.click("#rooms-toggle")
        page.click("#me-settings")
        page.click("#settings-row-rooms")
        expect(page.locator("#app-dialog-title")).to_have_text("New rooms")
        page.fill("#settings-room-rules", "A draft for the next room.")
        shot(page, out, "settings-phone-rooms-light.png")
    finally:
        ctx.close()


# ----------------------------------------------------- customizing the agents' avatars (#498)
def badge(top: tuple[int, int, int], bottom: tuple[int, int, int], shape: str) -> bytes:
    """A 128 px PNG drawn here for the pictures: a vertical gradient with a white ring, dot or bars on
    it. Not a logo of anyone's: it is what an admin might upload."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    size, rows = 128, []
    for y in range(size):
        base = tuple(round(top[i] + (bottom[i] - top[i]) * y / (size - 1)) for i in range(3))
        row = bytearray([0])
        for x in range(size):
            dx, dy = x - 63.5, y - 63.5
            d = (dx * dx + dy * dy) ** 0.5
            inked = (
                (shape == "ring" and 26 <= d <= 38)
                or (shape == "dot" and d <= 24)
                or (shape == "bars" and abs(dx) <= 32 and 24 <= y <= 104 and (y // 16) % 2 == 0)
            )
            row += bytes((255, 255, 255) if inked else base) + b"\xff"
        rows.append(bytes(row))
    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"".join(rows)))
    return png + chunk(b"IEND", b"")


# what the admin uploads in the pictures: a light and a dark image for Claude Code and Codex, and
# one image for Devin (used for both schemes); Cursor keeps its built-in avatar
UPLOADS = {
    ("claude", "light"): ((233, 150, 110), (198, 90, 60), "ring"),
    ("claude", "dark"): ((120, 60, 44), (70, 34, 26), "ring"),
    ("codex", "light"): ((120, 200, 190), (40, 140, 130), "dot"),
    ("codex", "dark"): ((26, 70, 74), (14, 38, 42), "dot"),
    ("devin", "light"): ((130, 130, 230), (70, 70, 180), "bars"),
}


def shoot_agent_icons(browser: Any, out: Path, world: Any) -> None:
    """#498: the same Members list and log with the built-in avatars and with uploaded ones (light,
    dark, the phone's Members sheet), and Settings → Appearance → Agent icons (light, dark, the phone's
    page), with its info tip open by keyboard. The uploads go in through the API, as the page's file
    chooser would send them, and are reset after, so the world's other shots are untouched."""
    from playwright.sync_api import expect

    b, n_chat, web = world.broker, world.n_chat, world.web
    base = {"timezone_id": "UTC", "locale": "en-US"}

    def put(harness: str, scheme: str, args: tuple[Any, Any, str]) -> None:
        headers = {"Origin": b.origin, "X-Switchboard": "1", "Content-Type": "image/png"}
        r = web.put(f"/api/agent-icons/{harness}/{scheme}", content=badge(*args), headers=headers)
        assert r.status_code == 200, r.text

    def members(page: Any, name: str, phone: bool) -> None:
        open_build(page, n_chat)
        if phone:
            page.click("#buddy-toggle")
            expect(page.locator("#app")).to_have_class(re.compile(r"\bsheet-open\b"))
        page.locator('#log .line[data-from="codex-1"]').first.scroll_into_view_if_needed()
        shot(page, out, name)

    def pass_over(kind: str) -> None:
        for size, scheme, tag in (
            (DESKTOP, "light", "light"),
            (DESKTOP, "dark", "dark"),
            (PHONE, "light", "phone-light"),
        ):
            ctx = browser.new_context(**base, **size, color_scheme=scheme)
            ctx.set_default_timeout(WAIT_MS)
            try:
                page = ctx.new_page()
                sign_in(page, b)
                members(page, f"agent-icons-{kind}-{tag}.png", size is PHONE)
            finally:
                ctx.close()

    def settings_page(name: str, size: dict[str, Any], scheme: str, tip: bool = False) -> None:
        ctx = browser.new_context(**base, **size, color_scheme=scheme)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, b)
            if size is PHONE:
                page.click("#rooms-toggle")
            page.click("#me-settings")
            expect(page.locator("#app-dialog")).to_be_visible()
            page.click("#settings-row-appearance" if size is PHONE else "#settings-tab-appearance")
            expect(page.locator(".agent-icon-row")).to_have_count(8)
            expect(page.locator('.agent-icon-row[data-harness="codex"]')).to_contain_text(
                "Your light and dark images"
            )
            title = page.locator("#agent-icons-title")
            title.scroll_into_view_if_needed()
            if tip:
                page.focus("#settings-aloud-off")
                page.keyboard.press("Tab")
                expect(page.locator("#agent-icons-tip")).to_be_visible()
            else:
                page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, name)
        finally:
            ctx.close()

    try:
        pass_over("before")
        for slot, args in UPLOADS.items():
            put(*slot, args)
        pass_over("after")
        settings_page("agent-icons-settings-light.png", DESKTOP, "light")
        settings_page("agent-icons-settings-dark.png", DESKTOP, "dark")
        settings_page("agent-icons-settings-phone-light.png", PHONE, "light")
        settings_page("agent-icons-tip-light.png", DESKTOP, "light", tip=True)
    finally:
        for harness in ("claude", "codex", "devin"):
            web.delete(f"/api/agent-icons/{harness}", headers=b.write_headers())


# ---------------------------------------------------------- the hosted shots
AUTHENTICATOR = {
    "protocol": "ctap2",
    "transport": "internal",
    "hasResidentKey": True,
    "hasUserVerification": True,
    "isUserVerified": True,
    "automaticPresenceSimulation": True,
}


def virtual_authenticator(ctx: Any, page: Any) -> Any:
    """A passkey device for ``page``: Chromium's virtual authenticator, through CDP."""
    return device(ctx, page)[0]


def device(ctx: Any, page: Any) -> tuple[Any, str]:
    """``virtual_authenticator``, with the authenticator's id (to copy its passkeys)."""
    cdp = ctx.new_cdp_session(page)
    cdp.send("WebAuthn.enable", {"enableUI": False})
    return cdp, cdp.send("WebAuthn.addVirtualAuthenticator", {"options": AUTHENTICATOR})["authenticatorId"]


def shoot_settings_agents(browser: Any, out: Path, world: Any) -> None:
    """Settings → Agents (#382): the empty group, a token just made (shown once, beside the device
    it's for), and Revoke asking on its row, on a desktop (light, dark) and a phone (light). The
    tokens are the throwaway broker's own, dead with its temp home."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}

    def made(page: Any, device: str) -> None:
        page.fill("#agent-token-device", device)
        page.click("#agent-token-make")
        expect(page.locator("#agent-token-value")).to_be_visible()

    def revoke_all() -> None:
        st = world.broker.state
        for t in world.broker.on_loop(lambda: st.store.agent_tokens_of(None)):
            world.broker.on_loop(lambda t=t: st.store.agent_token_revoke(t.id, None))

    for suffix, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
    ):
        revoke_all()
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            page.click("#me-settings")
            page.click("#settings-tab-agents")
            expect(page.locator("#settings-panel-agents .passkey-count")).to_have_text("none yet")
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, "settings-agents-empty-" + suffix + ".png")
            made(page, "build-box")
            made(page, "work-laptop")
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, "settings-agents-made-" + suffix + ".png")
            page.locator("#agent-tokens .agent-token", has_text="build-box").locator("button").click()
            shot(page, out, "settings-agents-revoke-" + suffix + ".png")
        finally:
            ctx.close()

    revoke_all()
    ctx = browser.new_context(**base, **PHONE, color_scheme="light")
    ctx.set_default_timeout(WAIT_MS)
    try:
        page = ctx.new_page()
        sign_in(page, world.broker)
        page.click("#rooms-toggle")
        page.click("#me-settings")
        page.click("#settings-row-agents")
        made(page, "work-laptop")
        page.evaluate("document.activeElement && document.activeElement.blur()")
        shot(page, out, "settings-agents-phone-light.png")
    finally:
        ctx.close()
    revoke_all()


def shoot_connect_codex(browser: Any, out: Path, world: Any) -> None:
    """#472: Settings → Agents, the Codex step of Connect an agent, in light, dark and on a phone: the
    plugin, the ``config.toml`` entry, and the environment lines. The plugin's approval hook is a command, so
    the step also gives it the server's address (``SWITCHBOARD_URL``) beside the token. It waits for the
    step's last line, never for its words, so the same script shoots the page before the change."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}

    def revoke_all() -> None:
        st = world.broker.state
        for t in world.broker.on_loop(lambda: st.store.agent_tokens_of(None)):
            world.broker.on_loop(lambda t=t: st.store.agent_token_revoke(t.id, None))

    for suffix, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        revoke_all()
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            if suffix.startswith("phone"):
                page.click("#rooms-toggle")
                page.click("#me-settings")
                page.click("#settings-row-agents")
            else:
                page.click("#me-settings")
                page.click("#settings-tab-agents")
            page.fill("#agent-token-device", "work-laptop")
            page.click("#agent-token-make")
            expect(page.locator("#agent-token-value")).to_be_visible()
            expect(page.locator("#agent-connect-codex-env")).to_be_visible()
            step = page.locator("#agent-connect .agent-connect-step").nth(1)
            step.scroll_into_view_if_needed()
            page.evaluate("document.activeElement && document.activeElement.blur()")
            settle(page)
            path = out / f"connect-codex-{suffix}.png"
            step.screenshot(path=str(path), animations="disabled", caret="hide")
            print(path)
        finally:
            ctx.close()
    revoke_all()


def shoot_connect_opencode(browser: Any, out: Path, world: Any) -> None:
    """#513: the OpenCode V2 config and environment lines, in light, dark and on a phone."""
    from playwright.sync_api import expect

    st = world.broker.state

    def revoke_all() -> None:
        for t in world.broker.on_loop(lambda: st.store.agent_tokens_of(None)):
            world.broker.on_loop(lambda t=t: st.store.agent_token_revoke(t.id, None))

    for suffix, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        revoke_all()
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            if suffix.startswith("phone"):
                page.click("#rooms-toggle")
                page.click("#me-settings")
                page.click("#settings-row-agents")
            else:
                page.click("#me-settings")
                page.click("#settings-tab-agents")
            page.fill("#agent-token-device", "work-laptop")
            page.click("#agent-token-make")
            expect(page.locator("#agent-connect-opencode-env")).to_be_visible()
            step = page.locator("#agent-connect-opencode")
            step.scroll_into_view_if_needed()
            page.evaluate("document.activeElement && document.activeElement.blur()")
            settle(page)
            path = out / f"connect-opencode-{suffix}.png"
            step.screenshot(path=str(path), animations="disabled", caret="hide")
            print(path)
        finally:
            ctx.close()
    revoke_all()


# ---------------------------------------------------------- the consent page (#386)
CONSENT_REDIRECT = "http://localhost:41234/callback"


class SignInAgent:
    """An agent that signs in through the browser (#386, DESIGN.md §49.9): it registers the way Claude
    Code does and builds the address it sends its person's browser to. Its loopback address is a route
    the page's navigation is answered by (``answer_loopback``), so nothing listens on a port."""

    def __init__(self, origin: str, name: str = "Claude Code (switchboard)") -> None:
        import secrets

        import httpx

        from switchboard.broker import oauth

        self.origin, self.s256 = origin, oauth.s256
        self.verifier = secrets.token_urlsafe(32)
        self.state = secrets.token_urlsafe(12)
        r = httpx.post(
            origin + "/oauth/register",
            json={
                "client_name": name,
                "redirect_uris": [CONSENT_REDIRECT],
                "token_endpoint_auth_method": "none",
            },
            timeout=10.0,
        )
        r.raise_for_status()
        self.client_id = r.json()["client_id"]

    def url(self) -> str:
        import urllib.parse

        q = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "code_challenge": self.s256(self.verifier),
                "code_challenge_method": "S256",
                "redirect_uri": CONSENT_REDIRECT,
                "state": self.state,
                "resource": self.origin + "/mcp",
            }
        )
        return f"{self.origin}/oauth/authorize?{q}"

    def exchange(self, answered: str) -> None:
        import urllib.parse

        import httpx

        code = urllib.parse.parse_qs(urllib.parse.urlsplit(answered).query)["code"][0]
        r = httpx.post(
            self.origin + "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": self.verifier,
                "redirect_uri": CONSENT_REDIRECT,
                "client_id": self.client_id,
            },
            timeout=10.0,
        )
        r.raise_for_status()


def answer_loopback(ctx: Any, got: list[str]) -> None:
    """The agent's own address, answered by the context: the page's navigation lands here, and the address
    (with the code) is kept for the agent to swap."""

    def handle(route: Any) -> None:
        got.append(route.request.url)
        route.fulfill(status=200, content_type="text/html", body="<p>The agent has its answer.</p>")

    ctx.route("http://localhost:41234/**", handle)


def shoot_oauth_consent(browser: Any, out: Path, world: Any, hosted: Any) -> None:
    """The consent page of an agent that signs in through the browser (#386): the card on a desktop
    broker (light, dark) and a phone, the sign-in step of a browser with no session, the same card on a
    hosted broker whose person must confirm it's them first, and the sign-in listed in Settings →
    Agents beside a token. The agent and its address are made up for the pictures."""
    import httpx
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US", "reduced_motion": "reduce"}
    b = world.broker

    def revoke_all(broker: Any) -> None:
        for t in broker.on_loop(lambda: broker.state.store.agent_tokens_of(None)):
            broker.on_loop(lambda t=t: broker.state.store.agent_token_revoke(t.id, None))

    revoke_all(b)
    agent = SignInAgent(b.origin)
    # signed out first: the page asks the browser to sign in
    ctx = browser.new_context(**base, **DESKTOP, color_scheme="light")
    ctx.set_default_timeout(WAIT_MS)
    try:
        page = ctx.new_page()
        page.goto(agent.url())
        expect(page.locator("#step-signin")).to_be_visible()
        expect(page.locator("#signin-desktop")).to_be_visible()
        shot(page, out, "oauth-signin-light.png")
    finally:
        ctx.close()

    for suffix, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, b)
            page.goto(agent.url())
            expect(page.locator("#step-consent")).to_be_visible()
            page.fill("#consent-device", "work-laptop")
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, f"oauth-consent-{suffix}.png")
            if suffix != "light":
                continue
            # approve it, so Settings → Agents has the sign-in to list
            got: list[str] = []
            answer_loopback(ctx, got)
            page.click("#consent-approve")
            expect(page).to_have_url(re.compile(re.escape(CONSENT_REDIRECT) + r"\?"))
            agent.exchange(got[0])
            app = ctx.new_page()
            app.goto(b.origin + "/")
            connected(app)
            app.click("#me-settings")
            app.click("#settings-tab-agents")
            expect(app.locator("#agent-tokens .agent-token")).to_have_count(1)
            app.evaluate("document.activeElement && document.activeElement.blur()")
            shot(app, out, "settings-agents-signin-light.png")
        finally:
            ctx.close()
    revoke_all(b)

    # a hosted broker, whose person's last check ran out: Confirm it's you comes first
    origin = hosted.origin
    one_time = hosted.claim_link().split("#t=", 1)[1]
    hdr = {"Origin": origin, "X-Switchboard": "1"}
    with httpx.Client(base_url=origin, headers=hdr, timeout=10.0) as c:
        c.post("/api/signin/password", json={"name": "admin", "password": one_time}).raise_for_status()
        c.post("/api/setup/password", json={"password": "correct horse battery"}).raise_for_status()
        cookie = c.cookies.get("switchboard_session")
    hosted.broker.on_loop(lambda: hosted.broker.state.passkey_checks.clear())
    agent = SignInAgent(origin)
    ctx = browser.new_context(**base, **DESKTOP, color_scheme="light")
    ctx.set_default_timeout(WAIT_MS)
    try:
        ctx.add_cookies([{"name": "switchboard_session", "value": cookie, "url": origin}])
        page = ctx.new_page()
        page.goto(agent.url())
        expect(page.locator("#consent-confirm")).to_be_visible()
        page.fill("#consent-device", "work-laptop")
        page.evaluate("document.activeElement && document.activeElement.blur()")
        shot(page, out, "oauth-confirm-light.png")
    finally:
        ctx.close()


def shoot_connector(browser: Any, out: Path, world: Any) -> None:
    """Connector sign-in (#1055): Settings → Agents → Connector sign-in, empty and then with Claude's
    callbacks suggested (not saved), on a desktop (light, dark) and a phone (light); the consent card a
    connector at claude.ai sends its person to (light, dark, phone); and the sign-in listed as a cloud agent's,
    signed in from claude.ai. Claude's callback is a route the page's navigation is answered by, so nothing
    reaches the internet."""
    import secrets
    import urllib.parse

    import httpx
    from playwright.sync_api import expect

    from switchboard.broker import cloud_agents, connector_redirects, oauth

    callback = connector_redirects.SUGGESTED[0]
    base = {"timezone_id": "UTC", "locale": "en-US", "reduced_motion": "reduce"}
    b = world.broker
    for t in b.on_loop(lambda: b.state.store.agent_tokens_of(None)):
        b.on_loop(lambda t=t: b.state.store.agent_token_revoke(t.id, None))
    b.on_loop(cloud_agents.set_enabled, b.state, True, "alice")
    b.on_loop(connector_redirects.save, b.state.store, [])
    looks = (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    )
    for suffix, ctx_args in looks:
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, b)
            if not page.locator("#me-settings").is_visible():
                page.click("#rooms-toggle")  # a phone keeps Settings in the rooms drawer
            page.click("#me-settings")
            page.click("#settings-tab-agents" if suffix != "phone-light" else "#settings-row-agents")
            field = page.locator("#settings-connector-redirects")
            expect(page.locator("#settings-connector-suggest")).to_be_enabled()
            field.scroll_into_view_if_needed()
            shot(page, out, f"connector-list-empty-{suffix}.png")
            page.click("#settings-connector-suggest")
            expect(field).to_have_value("\n".join(connector_redirects.SUGGESTED))
            page.evaluate("document.activeElement && document.activeElement.blur()")
            page.locator("#settings-connector-save").scroll_into_view_if_needed()
            shot(page, out, f"connector-list-suggested-{suffix}.png")
        finally:
            ctx.close()

    b.on_loop(connector_redirects.save, b.state.store, [callback])
    origin = b.origin
    verifier, state = secrets.token_urlsafe(32), secrets.token_urlsafe(12)
    reg = httpx.post(
        origin + "/oauth/register",
        json={"client_name": "Claude", "redirect_uris": [callback], "token_endpoint_auth_method": "none"},
        timeout=10.0,
    )
    reg.raise_for_status()
    client_id = reg.json()["client_id"]
    url = f"{origin}/oauth/authorize?" + urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "code_challenge": oauth.s256(verifier),
            "code_challenge_method": "S256",
            "redirect_uri": callback,
            "state": state,
            "resource": origin + "/mcp",
        }
    )
    for suffix, ctx_args in looks:
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, b)
            page.goto(url)
            expect(page.locator("#consent-grant-cloud")).to_be_visible()
            page.fill("#consent-device", "phone-chat")
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, f"connector-consent-{suffix}.png")
            if suffix != "light":
                continue
            got: list[str] = []

            def handle(route: Any) -> None:
                got.append(route.request.url)
                route.fulfill(status=200, content_type="text/html", body="<p>Back in Claude.</p>")

            ctx.route("https://claude.ai/**", handle)
            page.click("#consent-approve")
            expect(page).to_have_url(re.compile(re.escape(callback) + r"\?"))
            code = urllib.parse.parse_qs(urllib.parse.urlsplit(got[0]).query)["code"][0]
            httpx.post(
                origin + "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": verifier,
                    "redirect_uri": callback,
                    "client_id": client_id,
                },
                timeout=10.0,
            ).raise_for_status()
            app = ctx.new_page()
            app.goto(origin + "/")
            connected(app)
            app.click("#me-settings")
            app.click("#settings-tab-agents")
            expect(app.locator("#agent-tokens .agent-token")).to_have_count(1)
            app.evaluate("document.activeElement && document.activeElement.blur()")
            shot(app, out, "connector-token-row-light.png")
        finally:
            ctx.close()
    for t in b.on_loop(lambda: b.state.store.agent_tokens_of(None)):
        b.on_loop(lambda t=t: b.state.store.agent_token_revoke(t.id, None))
    b.on_loop(connector_redirects.save, b.state.store, [])
    b.on_loop(cloud_agents.set_enabled, b.state, False, "alice")


def shoot_routine_wake(browser: Any, out: Path, world: Any) -> None:
    """A cloud agent's routine wake (#1060) on a cloud token's named agents (#1064): a cloud token's row in
    Settings → Agents listing its two agents, builder and chat, with builder's box open and a made-up fire URL
    and token typed in, then builder's wake saved and its one fire recorded as started (chat's still unset), on
    a desktop (light, dark) and a phone (light). Nothing is fired: the fire is written to the row as the waker
    would. The agents join through the broker's own join of a cloud agent, as their MCP join would."""
    from playwright.sync_api import expect

    from switchboard.adapters import cloud
    from switchboard.broker import agent_http, agent_tokens, cloud_agents

    url = "https://api.anthropic.com/v1/claude_code/routines/trig_01ExampleRoutine/fire"
    token = "sk-ant-oat01-example-" + "q" * 40
    base = {"timezone_id": "UTC", "locale": "en-US", "reduced_motion": "reduce"}
    b = world.broker
    for t in b.on_loop(lambda: b.state.store.agent_tokens_of(None)):
        b.on_loop(lambda t=t: b.state.store.agent_token_revoke(t.id, None))
    b.on_loop(cloud_agents.set_enabled, b.state, True, "alice")
    tid = b.on_loop(lambda: agent_tokens.make(b.state, None, "phone-chat", "alice", cloud=True))["id"]

    def join(room: str, name: str) -> None:
        r = b.state.store.get_room(room) or b.state.store.create_room(room, "alice", 0, 20)
        b.state.store.set_room_cloud_agents(r.id, True)
        t = b.state.store.agent_token_for_device("phone-chat")
        conn = agent_http.HttpTools(b.state).conn_for(t, cloud_agents.HARNESS)
        b.state.agents.join(conn, {"room": room, "screen_name": name, "thread_id": cloud.thread(t.id, name)})

    b.on_loop(join, "#build", "builder")
    b.on_loop(join, "#build", "chat")
    b.on_loop(join, "#ops", "chat")
    k = f"{tid}-builder"
    looks = (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    )
    for suffix, ctx_args in looks:
        b.on_loop(lambda: b.state.store.routine_wake_remove(tid, "builder", None))
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, b)
            if not page.locator("#me-settings").is_visible():
                page.click("#rooms-toggle")  # a phone keeps Settings in the rooms drawer
            page.click("#me-settings")
            page.click("#settings-tab-agents" if suffix != "phone-light" else "#settings-row-agents")
            page.click(f"#agent-wake-open-{k}")
            page.fill(f"#agent-wake-url-{k}", url)
            page.fill(f"#agent-wake-token-{k}", token)
            page.evaluate("document.activeElement && document.activeElement.blur()")
            page.locator(f"#agent-wake-save-{k}").scroll_into_view_if_needed()
            shot(page, out, f"routine-wake-open-{suffix}.png")
            page.click(f"#agent-wake-save-{k}")
            expect(page.locator(f"#agent-wake-{k}")).to_contain_text("Not fired yet")
            row = b.on_loop(b.state.store.routine_wake_get, tid, "builder")
            b.on_loop(
                lambda: b.state.store.routine_wake_tried(
                    tid,
                    "builder",
                    row["routine_id"],
                    row["secret"],
                    result="ok",
                    broken=None,
                    fired=True,
                    message_id=1,
                )
            )
            page.reload()
            connected(page)
            if not page.locator("#me-settings").is_visible():
                page.click("#rooms-toggle")
            page.click("#me-settings")
            page.click("#settings-tab-agents" if suffix != "phone-light" else "#settings-row-agents")
            expect(page.locator(f"#agent-wake-{k}")).to_contain_text("Last fire")
            page.evaluate("document.activeElement && document.activeElement.blur()")
            page.locator(f"#agent-token-{tid}").scroll_into_view_if_needed()
            shot(page, out, f"routine-wake-set-{suffix}.png")
        finally:
            ctx.close()
    for t in b.on_loop(lambda: b.state.store.agent_tokens_of(None)):
        b.on_loop(lambda t=t: b.state.store.agent_token_revoke(t.id, None))
    b.on_loop(cloud_agents.set_enabled, b.state, False, "alice")


def shoot_hosted(browser: Any, out: Path, world: Any) -> None:
    """A hosted broker (issues #41, #61): the sign-in page before it's set up, Choose how you'll
    sign in with the admin's email, the People sheet with an invite to send (light, dark), Settings'
    Profile and Sign-in & security groups (light, dark, #232), Confirm it's you, the sign-in page's
    three ways in, a teammate's own Choose page, and the sign-in page on a phone (dark). The
    invite's address reads https://sb.example.com."""
    from playwright.sync_api import expect
    from ui_world import wait_js

    base = {"timezone_id": "UTC", "color_scheme": "light", "locale": "en-US", "reduced_motion": "reduce"}
    origin = world.origin
    one_time = world.claim_link().split("#t=", 1)[1]
    admin_pw, bob_pw = "correct horse battery", "bob's own secret 1"

    def as_deployed(p: Any) -> None:
        p.evaluate(PEOPLE_AS_DEPLOYED_JS, [origin, AS_DEPLOYED])

    ctx = browser.new_context(**base, **DESKTOP)
    ctx.set_default_timeout(WAIT_MS)
    try:
        page = ctx.new_page()
        virtual_authenticator(ctx, page)
        page.goto(origin + "/")
        expect(page.locator("#login-first")).to_be_visible()
        shot(page, out, "signin-setup-light.png")
        page.fill("#signin-password", one_time)
        page.click("#password-btn")
        expect(page.locator("#step-choose")).to_be_visible()
        page.fill("#setup-first", "Alice")  # who the admin is (#192)
        page.fill("#setup-last", "Liddell")
        page.fill("#setup-email", "alice@example.com")
        shot(page, out, "setup-light.png")
        page.fill("#new-password", admin_pw)
        page.fill("#new-password-2", admin_pw)
        page.click("#password-btn")
        connected(page)
        page.click("#open-people")
        expect(page.locator("#people-panel")).to_be_visible()
        page.fill("#person-first", "Bob")
        page.fill("#person-last", "Builder")
        page.fill("#person-email", "bob@example.com")
        page.click("#person-add")
        expect(page.locator("#copy-invite")).to_be_visible()
        invite = page.locator("#invite-text").inner_text()
        bob_otp = invite.split("one-time password ", 1)[1].split(" ", 1)[0]
        as_deployed(page)
        page.mouse.move(1, 1)  # nothing drawn hovered
        page.evaluate("document.activeElement && document.activeElement.blur()")
        shot(page, out, "people-light.png")
        page.emulate_media(color_scheme="dark")
        shot(page, out, "people-dark.png")
        page.emulate_media(color_scheme="light")
        ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=origin)
        page.evaluate("""() => {
          const original = window.setTimeout;
          window.setTimeout = (fn, delay, ...args) => {
            if (delay === 1600 && !window.releaseCopy) {
              window.setTimeout = original;
              window.releaseCopy = () => fn(...args);
              return 0;
            }
            return original(fn, delay, ...args);
          };
        }""")
        page.click("#copy-invite")
        expect(page.locator("#copy-invite")).to_have_attribute("aria-label", "Copied")
        page.click("#invite-done")
        email = page.locator(".person-card").nth(1).locator('input[type="email"]')
        email.click()
        email.press("ControlOrMeta+A")
        page.evaluate("() => window.releaseCopy()")
        page.keyboard.insert_text("robert@example.com")
        shot(page, out, "people-edit-light.png")
        page.emulate_media(color_scheme="dark")
        shot(page, out, "people-edit-dark.png")
        page.emulate_media(color_scheme="light")
        page.set_viewport_size(PHONE["viewport"])
        email.scroll_into_view_if_needed()
        shot(page, out, "people-edit-phone-light.png")
        page.set_viewport_size(DESKTOP["viewport"])
        # A real agent holds robert in #build. Adding a person under that name shows the
        # broker's refusal (#180); the before shot instead shows the unintended invite.
        import asyncio
        from concurrent.futures import ThreadPoolExecutor

        from fakes.fake_agent import FakeAgent

        async def agent_holds_robert() -> None:
            async with FakeAgent(world.broker.home, "shots-name-collision") as agent:
                reply = await agent.join("#build", "robert")
                assert reply["ok"], reply

        world.set_test_mode(True)
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(lambda: asyncio.run(agent_holds_robert())).result()
        world.set_test_mode(False)
        page.fill("#person-first", "Bob")
        page.fill("#person-last", "Builder")
        page.fill("#person-email", "bob2@example.com")
        page.fill("#person-name", "robert")
        page.click("#person-add")
        wait_js(
            page,
            """() => !!document.querySelector('#invite-done') ||
          !!document.querySelector('#people-result-add')?.textContent.trim()""",
        )
        if page.locator("#invite-done").is_visible():
            page.click("#invite-done")  # never put a one-time password in a preview
        as_deployed(page)
        shot(page, out, "people-name-clash-light.png")
        page.emulate_media(color_scheme="dark")
        shot(page, out, "people-name-clash-dark.png")
        page.emulate_media(color_scheme="light")
        page.set_viewport_size(PHONE["viewport"])
        shot(page, out, "people-name-clash-phone-light.png")
        page.set_viewport_size(DESKTOP["viewport"])
        page.keyboard.press("Escape")
        # Hold the initial People refresh to show what is visible on a slow connection.
        page.evaluate("""() => {
          const original = window.fetch;
          window.fetch = (...args) => {
            if (String(args[0]).endsWith('/api/people') &&
                (!args[1] || !args[1].method || args[1].method === 'GET')) {
              return new Promise(resolve => {
                window.releasePeople = () => { window.fetch = original; resolve(original(...args)); };
              });
            }
            return original(...args);
          };
        }""")
        page.click("#open-people")
        shot(page, out, "people-opening-light.png")
        page.emulate_media(color_scheme="dark")
        shot(page, out, "people-opening-dark.png")
        page.emulate_media(color_scheme="light")
        page.set_viewport_size(PHONE["viewport"])
        shot(page, out, "people-opening-phone-light.png")
        page.set_viewport_size(DESKTOP["viewport"])
        page.evaluate("() => window.releasePeople()")
        expect(page.locator("#person-first")).to_be_visible()
        page.keyboard.press("Escape")
        page.click("#me-settings")
        expect(page.locator("#app-dialog")).to_be_visible()
        expect(page.locator("#settings-name")).to_have_value("alice")  # Your name, first (#114)
        page.evaluate("document.activeElement && document.activeElement.blur()")
        shot(page, out, "settings-name-light.png")
        page.emulate_media(color_scheme="dark")
        shot(page, out, "settings-name-dark.png")
        page.emulate_media(color_scheme="light")
        page.click("#settings-tab-security")  # Settings is tabbed (#232); passkeys sit there now
        page.fill("#passkey-name", "iPhone")
        page.mouse.move(1, 1)
        shot(page, out, "passkeys-light.png")
        page.emulate_media(color_scheme="dark")
        shot(page, out, "passkeys-dark.png")
        page.emulate_media(color_scheme="light")
        page.keyboard.press("Escape")
        # the admin's check ran out: adding someone asks for the password first
        b = world.broker
        b.on_loop(lambda: b.state.passkey_checks.clear())
        page.click("#open-people")
        page.fill("#person-first", "Carol")
        page.fill("#person-last", "Ng")
        page.fill("#person-email", "carol@example.com")
        page.click("#person-add")
        expect(page.locator("#confirm-dialog")).to_be_visible()
        shot(page, out, "confirm-light.png")
        page.click("#confirm-cancel")
        page.keyboard.press("Escape")
        page.click("#me-settings")
        page.click("#settings-sign-out")
        expect(page.locator("#login-choose")).to_be_visible()
        expect(page.locator("#passkey-btn")).to_be_visible()
        page.evaluate("document.activeElement && document.activeElement.blur()")
        shot(page, out, "signin-light.png")
    finally:
        ctx.close()

    bob_ctx = browser.new_context(**base, **DESKTOP)
    bob_ctx.set_default_timeout(WAIT_MS)
    try:
        bob = bob_ctx.new_page()
        bob.goto(origin + "/")
        bob.fill("#signin-name", "bob@example.com")  # added by email (#192)
        bob.fill("#signin-password", bob_otp)
        bob.click("#password-btn")
        expect(bob.locator("#step-choose")).to_be_visible()
        bob.fill("#new-password", bob_pw)
        bob.fill("#new-password-2", bob_pw)
        shot(bob, out, "setup-person-light.png")
    finally:
        bob_ctx.close()

    phone_ctx = browser.new_context(**{**base, "color_scheme": "dark"}, **PHONE)
    phone_ctx.set_default_timeout(WAIT_MS)
    try:
        ph = phone_ctx.new_page()
        ph.goto(origin + "/")
        expect(ph.locator("#login-choose")).to_be_visible()
        ph.evaluate("document.activeElement && document.activeElement.blur()")
        shot(ph, out, "signin-phone-dark.png")
    finally:
        phone_ctx.close()


# the People sheet's text as a deployment shows it: the test broker's origin in the invite
# the address a real deployment shows, in the pictures of the invite text
AS_DEPLOYED = "https://sb.example.com"

PEOPLE_AS_DEPLOYED_JS = """([from, to]) => {
  const w = document.createTreeWalker(document.getElementById('people-body'), NodeFilter.SHOW_TEXT);
  for (let n = w.nextNode(); n; n = w.nextNode()) n.nodeValue = n.nodeValue.split(from).join(to);
}"""


def shoot_common_password(browser: Any, out: Path, world: Any) -> None:
    """A common chosen password is refused; on the old broker it completed setup (#181)."""
    from playwright.sync_api import expect

    ctx = browser.new_context(timezone_id="UTC", color_scheme="light", locale="en-US", **DESKTOP)
    ctx.set_default_timeout(WAIT_MS)
    try:
        page = ctx.new_page()
        page.goto(world.origin + "/")
        page.fill("#signin-password", world.claim_link().split("#t=", 1)[1])
        page.click("#password-btn")
        expect(page.locator("#step-choose")).to_be_visible()
        page.fill("#setup-first", "Alice")
        page.fill("#setup-last", "Liddell")
        page.fill("#setup-email", "alice@example.com")
        page.fill("#new-password", "password123")
        page.fill("#new-password-2", "password123")
        with page.expect_response(lambda r: r.url.endswith("/api/setup/password")) as result:
            page.click("#password-btn")
        if result.value.status == 200:
            connected(page)  # before: the weak password was accepted
        else:
            expect(page.locator("#setup-error")).to_contain_text("less common")
        shot(page, out, "common-password-light.png")
        page.emulate_media(color_scheme="dark")
        shot(page, out, "common-password-dark.png")
        page.emulate_media(color_scheme="light")
        page.set_viewport_size(PHONE["viewport"])
        shot(page, out, "common-password-phone-light.png")
    finally:
        ctx.close()


def shoot_mention_people(browser: Any, out: Path, world: Any) -> None:
    """Mentioning a person (#418), on a hosted broker: alice (the admin, whose page this is), bob
    (his page is open, so he's online), carol (not here) and one agent, claude-1, in #build. The
    @ popover lists the people after the agents; bob's @alice in #ops, a room alice isn't viewing,
    is a red count on its tab (the phone's Rooms toggle too), and a mention line once she opens
    it. Light, dark and the phone."""
    import asyncio
    import threading

    import httpx
    from fakes.fake_agent import FakeAgent
    from playwright.sync_api import expect

    origin = world.origin
    headers = {"Origin": origin, "X-Switchboard": "1"}
    admin_pw, bob_pw = "correct horse battery", "bob's own secret 1"
    with httpx.Client(base_url=origin, headers=headers) as c:
        one_time = world.claim_link().split("#t=", 1)[1]
        assert c.post("/api/signin/password", json={"name": "admin", "password": one_time}).status_code == 200
        assert c.post("/api/setup/password", json={"password": admin_pw}).status_code == 200
        assert c.post("/api/rooms", json={"name": "#ops"}).status_code == 200
        bob_otp = c.post("/api/people", json={"name": "bob", "email": "bob@example.com"}).json()["password"]
        assert c.post("/api/people", json={"name": "carol", "email": "carol@example.com"}).status_code == 200
        admin_cookie = c.cookies.get("switchboard_session")
    with httpx.Client(base_url=origin, headers=headers) as c:
        signed = c.post("/api/signin/password", json={"name": "bob@example.com", "password": bob_otp})
        assert signed.status_code == 200, signed.text
        assert c.post("/api/me/password", json={"password": bob_pw}).status_code == 200
        bob_cookie = c.cookies.get("switchboard_session")
    assert admin_cookie and bob_cookie

    def say_as(cookie: str, room: str, text: str) -> None:
        with httpx.Client(
            base_url=origin, headers=headers, cookies={"switchboard_session": cookie}
        ) as client:
            assert client.post(f"/api/rooms/{room}/say", json={"text": text}).status_code == 200

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    def run_agent(coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, loop).result(60)

    agent = FakeAgent(world.broker.home, "shots-mention-people")
    base = {"timezone_id": "UTC", "locale": "en-US"}

    def alice_context(**ctx_args: Any) -> Any:
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        ctx.add_cookies([{"name": "switchboard_session", "value": admin_cookie, "url": origin}])
        return ctx

    bob_ctx = browser.new_context(**base, **DESKTOP)
    bob_ctx.set_default_timeout(WAIT_MS)
    bob_ctx.add_cookies([{"name": "switchboard_session", "value": bob_cookie, "url": origin}])
    try:
        world.set_test_mode(True)  # a test agent joins only in test mode: off again before any page loads
        try:
            run_agent(agent.start())
            assert run_agent(agent.join("#build", "claude-1"))["ok"]
        finally:
            world.set_test_mode(False)
        bob = bob_ctx.new_page()
        bob.goto(origin + "/")
        connected(bob)  # his page is open: bob is online in alice's list

        for name, ctx_args in (
            ("mention-people-popover-light.png", {**DESKTOP, "color_scheme": "light"}),
            ("mention-people-popover-dark.png", {**DESKTOP, "color_scheme": "dark"}),
            ("mention-people-popover-phone-light.png", {**PHONE, "color_scheme": "light"}),
        ):
            ctx = alice_context(**ctx_args)
            try:
                page = ctx.new_page()
                page.goto(origin + "/")
                connected(page)
                tab = page.locator('#tabs .room[data-room="#build"]')
                if not tab.is_visible():
                    page.click("#rooms-toggle")
                tab.click()
                type_in(page, "@")
                expect(page.locator("#men-bob .m-status")).to_have_text("Online · Person")
                expect(page.locator("#men-carol .m-status")).to_have_text("Offline · Person")
                # the list scrolls: end on the people, under the sticky heads of both groups
                page.evaluate("document.getElementById('mentions').scrollTop = 1e6")
                shot(page, out, name)
            finally:
                ctx.close()

        say_as(bob_cookie, "ops", "@alice can you review the migration before we ship it tonight?")
        for name, ctx_args in (
            ("mention-people-badge-light.png", {**DESKTOP, "color_scheme": "light"}),
            ("mention-people-badge-dark.png", {**DESKTOP, "color_scheme": "dark"}),
            ("mention-people-badge-phone-light.png", {**PHONE, "color_scheme": "light"}),
        ):
            ctx = alice_context(**ctx_args)
            try:
                page = ctx.new_page()
                page.goto(origin + "/")
                connected(page)
                tab = page.locator('#tabs .room[data-room="#ops"]')
                if not tab.is_visible():
                    page.click("#rooms-toggle")
                expect(tab.locator(".badge")).to_have_text("1")
                shot(page, out, name)
            finally:
                ctx.close()

        for name, ctx_args in (
            ("mention-people-line-light.png", {**DESKTOP, "color_scheme": "light"}),
            ("mention-people-line-dark.png", {**DESKTOP, "color_scheme": "dark"}),
            ("mention-people-line-phone-light.png", {**PHONE, "color_scheme": "light"}),
        ):
            ctx = alice_context(**ctx_args)
            try:
                page = ctx.new_page()
                page.goto(origin + "/")
                connected(page)
                tab = page.locator('#tabs .room[data-room="#ops"]')
                if not tab.is_visible():
                    page.click("#rooms-toggle")
                tab.click()
                expect(page.locator("#log .line.mention")).to_have_count(1)
                shot(page, out, name)
            finally:
                ctx.close()
    finally:
        bob_ctx.close()
        run_agent(agent.close())
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)
        loop.close()


def shoot_approval(browser: Any, out: Path, world: Any) -> None:
    """#472: an agent whose person has a permission prompt open, in the board card that waits on it, the
    Inspector and (on a phone) Members. "before" is every agent at a prompt until now (busy); "after" is
    waiting for approval. The state is set as the Notification hook sets it, through the store: no scripted
    agent can reach it. It waits for the card's state, never for its words, so the same script shoots the
    page before the change."""
    from playwright.sync_api import expect

    for slug, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        room = "#approval-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        world.seed_review(room)
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            for stage, status in (("before", "busy"), ("after", "waiting-approval")):
                world.set_member_status(room, "codex-1", status, "hook:Notification")
                pulse = page.locator('#board .board-card[data-item="F4"] .board-pulse')
                expect(pulse).to_have_class(re.compile(r"\bs-" + status + r"\b"))
                if slug == "phone-light":
                    center(page, '#board .board-card[data-item="F4"]')
                settle(page)
                shot(page, out, f"approval-board-{stage}-{slug}.png")
                phone = slug == "phone-light"
                if phone:  # Members is a sheet on a phone, with the Inspector inside it
                    page.click("#buddy-toggle")
                    expect(page.locator("#app")).to_have_class(re.compile(r"\bsheet-open\b"))
                    settle(page)
                    shot(page, out, f"approval-members-{stage}-{slug}.png")
                with page.expect_response(
                    lambda r: "/members/codex-1" in r.url and r.request.method == "GET", timeout=WAIT_MS
                ):
                    page.click('#buddy-list .member[data-name="codex-1"] .m-open')
                expect(page.locator("#insp-name")).to_contain_text("codex-1")
                settle(page)
                shot(page, out, f"approval-inspector-{stage}-{slug}.png")
                back(page)
                if phone:
                    page.keyboard.press("Escape")
                    expect(page.locator("#app")).not_to_have_class(re.compile(r"\bsheet-open\b"))
        finally:
            ctx.close()


def shoot_agent_owner(browser: Any, out: Path, world: Any) -> None:
    """#496: whose an agent is, on a hosted broker with two people: alice (the admin, whose page this is)
    and bob, and an agent each in #build, claude-1 on alice's laptop and codex-1 on bob's. Members names
    each agent's owner under its name; the Inspector names the owner and the device. Light, dark and the
    phone. It waits for the rows and the second person, never for the owner line, so the same script
    shoots the page before the change."""
    import asyncio
    import hashlib
    import threading

    import httpx
    from fakes.fake_agent import FakeAgent
    from playwright.sync_api import expect

    from switchboard import db
    from switchboard.models import session_key

    origin = world.origin
    headers = {"Origin": origin, "X-Switchboard": "1"}
    with httpx.Client(base_url=origin, headers=headers) as c:
        one_time = world.claim_link().split("#t=", 1)[1]
        assert c.post("/api/signin/password", json={"name": "admin", "password": one_time}).status_code == 200
        assert c.post("/api/setup/password", json={"password": "correct horse battery"}).status_code == 200
        added = c.post("/api/people", json={"name": "bob", "email": "bob@example.com"})
        assert added.status_code == 200, added.text
        bob_id = int(added.json()["person"]["id"])
        # bob is in #build, as his agent there would make him (§63): People lists him
        joined = c.post("/api/rooms/build/people", json={"action": "add", "name": "bob"})
        assert joined.status_code == 200, joined.text
        admin_cookie = c.cookies.get("switchboard_session")
    assert admin_cookie

    def adopt(name: str, device: str, person: int | None) -> None:
        """Fixtures only: a scripted agent has no device, so move it onto one whose agent token is the
        person's, as a session over HTTPS is."""
        store = world.broker.state.store
        assert store.agent_token_add(person, device, hashlib.sha256(device.encode()).hexdigest())
        room = store.get_room("#build")
        member = next(m for m in store.members(room.id) if m.name == name)
        with db.tx(store.con):
            store.con.execute(
                "UPDATE participants SET host=?, session_key=? WHERE id=?",
                (device, session_key("test", device, name), member.participant_id),
            )
        world.broker.state.hub.members_changed("#build")

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    def run_agent(coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, loop).result(60)

    agents = [
        (FakeAgent(world.broker.home, "shots-owner-alice"), "claude-1", "alices-laptop", None),
        (
            FakeAgent(world.broker.home, "shots-owner-bob", person_id=bob_id),
            "codex-1",
            "bobs-desktop",
            bob_id,
        ),
    ]
    try:
        world.set_test_mode(True)  # a test agent joins only in test mode: off again before any page loads
        try:
            for agent, name, device, person in agents:
                run_agent(agent.start())
                assert run_agent(agent.join("#build", name))["ok"]
                world.broker.on_loop(adopt, name, device, person)
        finally:
            world.set_test_mode(False)
        for slug, ctx_args in (
            ("light", {**DESKTOP, "color_scheme": "light"}),
            ("dark", {**DESKTOP, "color_scheme": "dark"}),
            ("phone-light", {**PHONE, "color_scheme": "light"}),
        ):
            ctx = browser.new_context(timezone_id="UTC", locale="en-US", **ctx_args)
            ctx.set_default_timeout(WAIT_MS)
            ctx.add_cookies([{"name": "switchboard_session", "value": admin_cookie, "url": origin}])
            try:
                page = ctx.new_page()
                page.goto(origin + "/")
                connected(page)
                tab = page.locator('#tabs .room[data-room="#build"]')
                if not tab.is_visible():
                    page.click("#rooms-toggle")
                tab.click()
                phone = slug == "phone-light"
                if phone:  # Members is a sheet on a phone, with the Inspector inside it
                    page.click("#buddy-toggle")
                    expect(page.locator("#app")).to_have_class(re.compile(r"\bsheet-open\b"))
                expect(page.locator("#buddy-list .member")).to_have_count(2)
                expect(page.locator("#room-people .person-row")).to_have_count(2)  # bob is on the list
                shot(page, out, f"agent-owner-members-{slug}.png")
                with page.expect_response(
                    lambda r: "/members/codex-1" in r.url and r.request.method == "GET", timeout=WAIT_MS
                ):
                    page.click('#buddy-list .member[data-name="codex-1"] .m-open')
                expect(page.locator("#insp-name")).to_contain_text("codex-1")
                shot(page, out, f"agent-owner-inspector-{slug}.png")
            finally:
                ctx.close()
    finally:
        for agent, *_ in agents:
            run_agent(agent.close())
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)
        loop.close()


def shoot_link_card(browser: Any, out: Path, world: Any) -> None:
    """#544: a message from alice with three artifact lines, each shown as a card in a room of its own: an
    https link with a size and a checksum, a name and a path (which says "on the sender's machine only"),
    and a link back to the broker (the usual "link blocked" pill). Light, dark and the phone, clipped to
    the message so the cards are readable. The same message is what the "before" picture is made from."""
    import hashlib

    from playwright.sync_api import expect

    room = "#files"
    sha = hashlib.sha256(b"report.zip").hexdigest()
    world.create_room(room)
    world.say(
        "files",
        "Build is done. The three files:\n\n"
        f"artifact: report.zip | 12 KB | sha256:{sha} | https://files.example.com/out/report.zip\n"
        "artifact: run.log | ~/scratch/run.log\n"
        "artifact: notes.txt | 3 KB | http://localhost:8765/files/notes.txt",
    )
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for theme, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")  # a phone keeps its rooms in a drawer
            tab.click()
            expect(page.locator("#room-title")).to_have_text("files")
            if page.locator("#app.nav-open").count():
                page.keyboard.press("Escape")
            expect(page.locator("#log .md-artifact")).to_have_count(3)
            expect(page.locator("#log .md-artifact .md-blocked-pill")).to_have_count(1)
            if theme == "phone-light":  # the cards wrap inside the message: nothing scrolls sideways
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth"
                    " && [...document.querySelectorAll('#log .md-artifact')]"
                    ".every(c => c.scrollWidth <= c.clientWidth + 1)"
                )
            page.evaluate("document.activeElement && document.activeElement.blur()")
            settle(page)
            shot(page, out, f"link-card-{theme}.png", clip=log_clip(page))
        finally:
            ctx.close()


def shoot_quiet(browser: Any, out: Path, world: Any) -> None:
    """#548: a person quiets an agent from its Inspector. After pressing Quiet the Inspector shows the
    "quiet" chip and an Unquiet button (``quiet-inspector-*``), and Members ends the agent's line with
    "quiet" (``quiet-members-*``). Light, dark and the phone, each clipped to the pane (on a phone, the
    sheet). The agent is made not quiet again after each, so every picture starts the same."""
    from playwright.sync_api import expect

    b, name = world.broker, "claude-1"
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for theme, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        phone = theme == "phone-light"
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, b)
            # the room's tab, as shoot_claims does: in a full run the page reopens the last room an
            # earlier shot used, after the hash open_build sets
            tab = page.locator('#tabs .room[data-room="#build"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text("build")
            if phone:  # Members is a sheet on a phone, with the Inspector inside it
                page.click("#buddy-toggle")
                expect(page.locator("#app")).to_have_class(re.compile(r"\bsheet-open\b"))
            inspect(page, name)
            quiet = page.locator("#insp-quiet")
            expect(quiet).to_have_text("Quiet")
            quiet.click()
            expect(page.locator("#insp-body .chip-quiet")).to_have_text("quiet")
            expect(quiet).to_have_text("Unquiet")
            page.mouse.move(0, 0)  # the pointer off the button: no hover colour in the picture
            page.evaluate("document.activeElement && document.activeElement.blur()")
            # the pane, or on a phone the sheet: not the dimmed page behind it
            box = page.locator("#pane").bounding_box()
            assert box is not None
            vh = page.viewport_size["height"] if page.viewport_size else box["y"] + box["height"]
            clip = {**box, "height": min(box["height"], vh - box["y"])}
            shot(page, out, f"quiet-inspector-{theme}.png", clip=clip)
            back(page)
            page.mouse.move(0, 0)
            expect(page.locator(f'#buddy-list .member[data-name="{name}"]')).to_contain_text("quiet")
            shot(page, out, f"quiet-members-{theme}.png", clip=clip)
        finally:
            ctx.close()
            world.command("build", f"/unquiet {name}")  # a no-op reply when it is not quiet


def shoot_claim_board(browser: Any, out: Path, world: Any) -> None:
    """#545: a room's claims as a Board strip under the Pins strip. Three agents claim a key each (two with a
    note, one of them a link, one without) in a room that also has a pin, so both strips show. The header and
    the two strips with the Board open (``claim-board-*``), and the note on the holder's line in Members
    (``claim-board-members-*``), light, dark and the phone, each clipped. On the phone the strip's rows must
    wrap inside the page: nothing may scroll sideways."""
    from playwright.sync_api import expect

    room = "#sprint"
    world.create_room(room)
    names = ("claude-1", "codex-1", "devin-1")
    world.add_agents(room, names)
    pinned = world.say("sprint", "Decision: the parser fix lands first, then the board.")
    world.command("sprint", f"/pin {pinned}")
    for name, key, ttl, note in (
        ("claude-1", "pr-56", 3600, "review https://example.com/pr/56"),
        ("codex-1", "parser", 5400, "queued"),
        ("devin-1", "docs", 7200, ""),
    ):
        result = world.agent_call(room, name, "claim", key=key, ttl=ttl, **({"note": note} if note else {}))
        assert result["ok"], result
    for name in names:  # after the claims: a scripted agent makes no more calls once its harness is rewritten
        world.set_member_harness(room, name, name.split("-")[0])
    # known modes, so no "approval mode unknown" chip or marks get in the way of the strips
    world.set_approval_modes(room, {name: "prompting" for name in names})
    base = {"timezone_id": "UTC", "locale": "en-US"}
    for theme, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        phone = theme == "phone-light"
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")  # a phone keeps its rooms in a drawer
            tab.click()
            expect(page.locator("#room-title")).to_have_text("sprint")
            if page.locator("#app.nav-open").count():
                page.keyboard.press("Escape")
            expect(page.locator("#pins-toggle")).to_be_visible()
            toggle = page.locator("#claim-board-toggle")
            expect(toggle).to_contain_text("Board (3)")
            toggle.click()
            expect(toggle).to_have_attribute("aria-expanded", "true")
            expect(page.locator("#claim-board-list .claim-board-row")).to_have_count(3)
            expect(page.locator("#claim-board-list a.md-link")).to_have_attribute(
                "href", "https://example.com/pr/56"
            )
            page.mouse.move(0, 0)  # the pointer off the strip: no hover colour in the picture
            page.evaluate("document.activeElement && document.activeElement.blur()")
            settle(page)
            # from the top of the header to the bottom of the Board strip
            head = page.evaluate(
                "(() => { const h = document.querySelector('.conv-head').getBoundingClientRect(),"
                " b = document.getElementById('claim-board').getBoundingClientRect();"
                " return {x: h.left, y: h.top, width: h.width, height: b.bottom - h.top}; })()"
            )
            shot(page, out, f"claim-board-{theme}.png", clip=head)
            if phone:  # the rows wrap inside the page
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth && ["
                    "...document.querySelectorAll('#claim-board-list .claim-board-row')]"
                    ".every(r => r.scrollWidth <= r.clientWidth + 1)"
                )
                page.click("#buddy-toggle")  # Members is a sheet on a phone, over the Board
                expect(page.locator("#app")).to_have_class(re.compile(r"\bsheet-open\b"))
            claim = page.locator('#buddy-list .member[data-name="claude-1"] .m-claim')
            expect(claim).to_contain_text("pr-56")  # a pill: the key and the time left (#1168)
            expect(claim.locator(".m-claim-note")).to_have_count(0)
            page.mouse.move(0, 0)
            settle(page)  # a phone's sheet is still sliding up: measure it where it stops
            # the pane, or on a phone the sheet: not the dimmed page behind it
            box = page.locator("#pane").bounding_box()
            assert box is not None
            vh = page.viewport_size["height"] if page.viewport_size else box["y"] + box["height"]
            shot(
                page,
                out,
                f"claim-board-members-{theme}.png",
                clip={**box, "height": min(box["height"], vh - box["y"])},
            )
        finally:
            ctx.close()


def shoot_real_names(browser: Any, out: Path, world: Any) -> None:
    """#563, on a hosted broker: a room where a person is shown by their real name, and Add
    someone with the username filled from the email. ``real-names-*`` is the log, the People
    list and Members. ``real-names-add-*`` is the form. Light, dark and the phone. The phone
    must not scroll sideways. ``world`` is a HostedWorld, not the seeded desktop one."""
    import httpx
    from playwright.sync_api import expect

    origin = world.origin
    headers = {"Origin": origin, "X-Switchboard": "1"}
    with httpx.Client(base_url=origin, headers=headers) as c:
        one_time = world.claim_link().split("#t=", 1)[1]
        assert c.post("/api/signin/password", json={"name": "admin", "password": one_time}).status_code == 200
        assert (
            c.post(
                "/api/setup/password",
                json={
                    "password": "correct horse battery",
                    "email": "alice@example.com",
                    "first_name": "Alice",
                    "last_name": "Ng",
                },
            ).status_code
            == 200
        )
        added = c.post(
            "/api/people",
            json={"first_name": "Bob", "last_name": "Lee", "email": "bob.lee@example.com"},
        )
        assert added.status_code == 200 and added.json()["person"]["name"] == "bob-lee", added.text
        bob_otp = added.json()["password"]
        admin_cookie = c.cookies.get("switchboard_session")
    assert admin_cookie
    with httpx.Client(base_url=origin, headers=headers) as c:
        signed = c.post("/api/signin/password", json={"name": "bob.lee@example.com", "password": bob_otp})
        assert signed.status_code == 200, signed.text
        assert c.post("/api/me/password", json={"password": "bob's own secret 1"}).status_code == 200
        # he is in #build, so its People list has him (§63)
        joined = c.post("/api/rooms/build/people", json={"action": "add", "name": "bob-lee"})
        assert joined.status_code == 200, joined.text
        assert c.post("/api/rooms/build/say", json={"text": "The port check is in."}).status_code == 200

    base = {"timezone_id": "UTC", "locale": "en-US"}

    def alice(**ctx_args: Any) -> Any:
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        ctx.add_cookies([{"name": "switchboard_session", "value": admin_cookie, "url": origin}])
        return ctx

    def open_room(page: Any) -> None:
        page.goto(origin + "/")
        connected(page)
        tab = page.locator('#tabs .room[data-room="#build"]')
        if not tab.is_visible():
            page.click("#rooms-toggle")
        tab.click()
        expect(page.locator("#room-title")).to_have_text("build")
        if page.locator("#app.nav-open").count():
            page.keyboard.press("Escape")

    themes = (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    )
    for theme, ctx_args in themes:
        ctx = alice(**ctx_args)
        try:
            page = ctx.new_page()
            open_room(page)
            expect(page.locator("#log .nick-human").first).to_have_text("Bob Lee")
            expect(page.locator("#buddy-me .m-name")).to_have_text("Alice Ng")
            expect(page.locator('#room-people .person-row[data-name="bob-lee"] .m-name')).to_have_text(
                "Bob Lee"
            )
            if theme == "phone-light":
                page.click("#buddy-toggle")
                expect(page.locator("#app")).to_have_class(re.compile(r"\bsheet-open\b"))
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth"
                    " && document.body.scrollWidth <= window.innerWidth"
                )
            page.mouse.move(0, 0)
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, f"real-names-{theme}.png")
        finally:
            ctx.close()
    for theme, ctx_args in themes:
        ctx = alice(**ctx_args)
        try:
            page = ctx.new_page()
            open_room(page)
            if page.locator("#rooms-toggle").is_visible() and page.locator("#app.nav-open").count() == 0:
                page.click("#rooms-toggle")
            page.click("#open-people")
            expect(page.locator("#person-email")).to_be_visible()
            page.fill("#person-first", "Sam")
            page.fill("#person-last", "Lee")
            page.fill("#person-email", "sam.lee@example.com")
            expect(page.locator("#person-name")).to_have_value("sam-lee")
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, f"real-names-add-{theme}.png")
        finally:
            ctx.close()


def shoot_admin_names(browser: Any, out: Path, world: Any) -> None:
    """#566, on a hosted broker: Admin > People with a card's First name and Last name filled
    and saved. ``people-card-names-*``. Light, dark and the phone. The phone must not scroll
    sideways. ``world`` is a HostedWorld, not the seeded desktop one."""
    import httpx
    from playwright.sync_api import expect

    origin = world.origin
    headers = {"Origin": origin, "X-Switchboard": "1"}
    with httpx.Client(base_url=origin, headers=headers) as c:
        one_time = world.claim_link().split("#t=", 1)[1]
        assert c.post("/api/signin/password", json={"name": "admin", "password": one_time}).status_code == 200
        assert (
            c.post(
                "/api/setup/password",
                json={
                    "password": "correct horse battery",
                    "email": "alice@example.com",
                    "first_name": "Alice",
                    "last_name": "Ng",
                },
            ).status_code
            == 200
        )
        added = c.post("/api/people", json={"name": "carol", "email": "carol@example.com"})
        assert added.status_code == 200, added.text
        carol_id = added.json()["person"]["id"]
        admin_cookie = c.cookies.get("switchboard_session")
    assert admin_cookie
    base = {"timezone_id": "UTC", "locale": "en-US"}

    def alice(**ctx_args: Any) -> Any:
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        ctx.add_cookies([{"name": "switchboard_session", "value": admin_cookie, "url": origin}])
        return ctx

    themes = (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    )
    for theme, ctx_args in themes:
        # Each theme is a fresh page on the same broker. Clear the names first, or the second
        # save sees no change and posts nothing, so the "Saved" note never appears.
        with httpx.Client(
            base_url=origin, headers=headers, cookies={"switchboard_session": admin_cookie}
        ) as c:
            cleared = c.post(f"/api/people/{carol_id}/name", json={"first_name": None, "last_name": None})
            assert cleared.status_code == 200, cleared.text
        ctx = alice(**ctx_args)
        try:
            page = ctx.new_page()
            page.goto(origin + "/")
            connected(page)
            if page.locator("#rooms-toggle").is_visible() and page.locator("#app.nav-open").count() == 0:
                page.click("#rooms-toggle")
            page.click("#open-people")
            first = page.locator(f"#first-{carol_id}")
            expect(first).to_be_visible()
            first.scroll_into_view_if_needed()
            page.fill(f"#first-{carol_id}", "Carol")
            page.fill(f"#last-{carol_id}", "Ng")
            page.click(f"#names-save-{carol_id}")
            expect(page.locator(f"#names-result-{carol_id}")).to_have_text("Saved", timeout=WAIT_MS)
            card = page.locator(".person-card", has=page.locator(f"#first-{carol_id}"))
            expect(card.locator(".card-name")).to_have_text("Carol Ng")
            expect(card.locator(".person-handle")).to_have_text("@carol")
            card.locator(f"#first-{carol_id}").scroll_into_view_if_needed()
            if theme == "phone-light":
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth"
                    " && document.body.scrollWidth <= window.innerWidth"
                    " && document.querySelector('#people-panel .sheet-body').scrollWidth"
                    " <= document.querySelector('#people-panel .sheet-body').clientWidth + 1"
                )
            page.mouse.move(0, 0)
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, f"people-card-names-{theme}.png")
        finally:
            ctx.close()


def shoot_admins(browser: Any, out: Path, world: Any) -> None:
    """#569, on a hosted broker: Admin > People with the Owner badge, an Admin badge and
    Make admin. ``people-admins-*``. Light, dark and the phone. ``world`` is a HostedWorld."""
    import httpx
    from playwright.sync_api import expect

    origin = world.origin
    headers = {"Origin": origin, "X-Switchboard": "1"}
    with httpx.Client(base_url=origin, headers=headers) as c:
        one_time = world.claim_link().split("#t=", 1)[1]
        assert c.post("/api/signin/password", json={"name": "admin", "password": one_time}).status_code == 200
        assert (
            c.post(
                "/api/setup/password",
                json={
                    "password": "correct horse battery",
                    "email": "alice@example.com",
                    "first_name": "Alice",
                    "last_name": "Ng",
                },
            ).status_code
            == 200
        )
        # carol first, then bob: her Make admin sits on the second card and his Admin badge on
        # the next, so one view shows the Owner badge, Make admin and the Admin badge
        carol = c.post(
            "/api/people",
            json={"name": "carol", "email": "carol@example.com", "first_name": "Carol", "last_name": "Ng"},
        )
        assert carol.status_code == 200, carol.text
        bob = c.post(
            "/api/people",
            json={"name": "bob", "email": "bob@example.com", "first_name": "Bob", "last_name": "Lee"},
        )
        assert bob.status_code == 200, bob.text
        made = c.post(f"/api/people/{bob.json()['person']['id']}/admin", json={"admin": True})
        assert made.status_code == 200, made.text
        admin_cookie = c.cookies.get("switchboard_session")
    assert admin_cookie
    base = {"timezone_id": "UTC", "locale": "en-US"}

    def alice(**ctx_args: Any) -> Any:
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        ctx.add_cookies([{"name": "switchboard_session", "value": admin_cookie, "url": origin}])
        return ctx

    themes = (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    )
    for theme, ctx_args in themes:
        ctx = alice(**ctx_args)
        try:
            page = ctx.new_page()
            page.goto(origin + "/")
            connected(page)
            if page.locator("#rooms-toggle").is_visible() and page.locator("#app.nav-open").count() == 0:
                page.click("#rooms-toggle")
            page.click("#open-people")
            expect(page.locator(".person-chip", has_text="Owner")).to_be_visible()
            expect(page.locator(".person-chip", has_text="Admin")).to_be_visible()
            expect(page.locator("button", has_text="Make admin").first).to_be_visible()
            # the Add someone card sits above the owner; scroll so the badges and Make admin show
            page.evaluate(
                """() => {
                  const body = document.querySelector('#people-panel .sheet-body');
                  const owner = [...document.querySelectorAll('.person-chip')]
                    .find((n) => n.textContent === 'Owner');
                  const make = [...document.querySelectorAll('button')]
                    .find((n) => n.textContent === 'Make admin');
                  const admin = [...document.querySelectorAll('.person-chip')]
                    .find((n) => n.textContent === 'Admin');
                  if (!body) return;
                  if (owner) {
                    const top = owner.getBoundingClientRect().top - body.getBoundingClientRect().top;
                    body.scrollTop += top - 12;
                  }
                  const edge = body.getBoundingClientRect().bottom - 8;
                  const lowest = Math.max(
                    make ? make.getBoundingClientRect().bottom : 0,
                    admin ? admin.getBoundingClientRect().bottom : 0
                  );
                  if (lowest > edge) body.scrollTop += lowest - edge;
                }"""
            )
            page.mouse.move(0, 0)
            page.evaluate("document.activeElement && document.activeElement.blur()")
            shot(page, out, f"people-admins-{theme}.png")
        finally:
            ctx.close()


# The pictures of the meetings and attachments guides (#586): a few small ones, light, a desktop width.
GUIDE: dict[str, Any] = {"viewport": {"width": 1200, "height": 480}, "device_scale_factor": 1.5}


def guide_page(browser: Any, world: Any, room: str) -> Any:
    """A signed-in page of the desktop world, on ``room``, at the guides' size and in the light theme."""
    from playwright.sync_api import expect

    ctx = browser.new_context(timezone_id="UTC", locale="en-US", color_scheme="light", **GUIDE)
    ctx.set_default_timeout(WAIT_MS)
    page = ctx.new_page()
    sign_in(page, world.broker)
    tab = page.locator(f'#tabs .room[data-room="{room}"]')
    if not tab.is_visible():
        page.click("#rooms-toggle")
    tab.click()
    expect(page.locator("#room-title")).to_have_text(room.lstrip("#"))
    return page


def pane_clip(page: Any, top: str, bottom: str | None = None) -> dict[str, float]:
    """The box from the top of ``top`` to the bottom of ``bottom`` (the last row of the log when it is
    None), as wide as the room's pane, with 8 px of margin."""
    return page.evaluate(
        """([top, bottom]) => {
          const a = document.querySelector(top).getBoundingClientRect();
          const log = document.getElementById('log').getBoundingClientRect();
          let end;
          if (bottom) {
            end = document.querySelector(bottom).getBoundingClientRect().bottom;
          } else {
            const rows = [...document.getElementById('log').children]
              .filter(e => e.classList.contains('line') || e.classList.contains('day'));
            end = rows[rows.length - 1].getBoundingClientRect().bottom;
          }
          const y = Math.max(0, a.top - 8);
          return {x: log.left, y: y, width: log.width, height: end + 8 - y};
        }""",
        [top, bottom],
    )


def hide_rows_before(page: Any, text: str) -> None:
    """Hide the log's rows ahead of the one that holds ``text`` (the day divider stays): a room's start and
    the stand-in agents' joins are not what a guide's picture shows."""
    page.evaluate(
        """(text) => {
          const kids = [...document.getElementById('log').children];
          const at = kids.findIndex(e => e.textContent.includes(text));
          kids.slice(0, at).forEach(e => { if (!e.classList.contains('day')) e.style.display = 'none'; });
        }""",
        text,
    )


def shoot_meeting_guide(browser: Any, out: Path, world: Any) -> None:
    """#586, the meetings guide: a room of its own with claude-1 and codex-1, and no joinly. The command
    palette filtered to /meeting (``guide-meeting-command-light``), the bar while the bot joins
    (``guide-meeting-joining-light``) and a live Meet call with a few call lines, a call-out and the agent's
    answer (``guide-meeting-call-light``), then (#593) the voice switch turned on as a person clicks it, a snapshot
    of the shared screen, and an agent's ``@call`` line (``guide-meeting-voice-light``), then
    (#623) Members with the call under Calls and the call's details (``guide-meeting-members-light``,
    ``guide-meeting-details-light``). The call is seeded through the store and the service, as
    tests/e2e/test_meetings_ui.py does."""
    from playwright.sync_api import expect

    room, b = "#planning", world.broker
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    page = guide_page(browser, world, room)
    try:
        type_in(page, "/meeting")
        expect(page.locator("#palette")).to_be_visible()
        expect(page.locator("#palette")).to_contain_text("Transcribe a Zoom, Meet or Teams call here")
        page.mouse.move(0, 0)
        shot(page, out, "guide-meeting-command-light.png", clip=pane_clip(page, "#palette", ".composer-box"))
        clear_input(page)

        def begin() -> None:
            r = b.state.store.get_room(room)
            b.state.store.insert_meeting(r.id, started_by="alice", platform="meet")
            b.state.service.notice_in(r.id, "alice is joining a Meet call (via web)")
            b.state.service.publish_settings(r.id)

        def go_live() -> None:
            r = b.state.store.get_room(room)
            row = b.state.store.open_meeting(r.id)
            b.state.store.set_meeting_live(row.id)
            b.state.service.notice_in(r.id, 'Transcribing a Meet call as "switchboard (transcribing)".')
            b.state.service.publish_settings(r.id)

        def line(speaker: str, text: str, mentions: tuple[str, ...] = ()) -> None:
            def post() -> None:
                r = b.state.store.get_room(room)
                b.state.service.post_meeting_line(
                    r.id, sender_name=speaker, text=text, mentions=list(mentions)
                )

            b.on_loop(post)

        b.on_loop(begin)
        expect(page.locator("#banner-meeting")).to_contain_text("Joining a Meet call")
        page.evaluate("document.activeElement && document.activeElement.blur()")
        shot(
            page,
            out,
            "guide-meeting-joining-light.png",
            clip=pane_clip(page, "#banner-meeting", "#banner-meeting"),
        )

        b.on_loop(go_live)
        expect(page.locator("#banner-meeting")).to_contain_text("Transcribing a call (Meet)")
        line("bob", "The checkout page is slow on the first load.")
        line("alice", "I think it is the image sizes. Claude one, can you check them?", ("claude-1",))
        expect(page.locator("#log .line.k-meeting")).to_have_count(2)
        world.agent_say(room, "claude-1", "The hero image is 4 MB. I will resize it and open a pull request.")
        expect(page.locator("#log")).to_contain_text("The hero image is 4 MB")
        # their own avatars, not the stand-in's (the scripted agents can't call once their harness changes),
        # so the page is loaded again to show the messages' new harness
        for name in ("claude-1", "codex-1"):
            world.set_member_harness(room, name, name.split("-")[0])
        world.set_approval_modes(room, {"claude-1": "prompting", "codex-1": "prompting"})
        page.reload()
        connected(page)
        page.locator(f'#tabs .room[data-room="{room}"]').click()
        expect(page.locator("#room-title")).to_have_text("planning")
        expect(page.locator("#log .line.k-meeting")).to_have_count(2)
        # the rows before the call (the room's start and the stand-in agents' joins) are not what this shows
        hide_rows_before(page, "is joining a Meet call")
        page.mouse.move(0, 0)
        shot(page, out, "guide-meeting-call-light.png", clip=pane_clip(page, "#banner-meeting"))

        # voice on, by the switch; a snapshot of the shared screen from a person; claude-1's spoken line.
        # The scripted agents can't call any more, so the picture and the line are posted through the service.
        shared = drawn_picture(browser, SHARED_HTML, 512, 288, "jpeg")
        page.locator("#meeting-voice").click()
        expect(page.locator("#meeting-voice")).to_have_attribute("aria-checked", "true")
        expect(page.locator("#log")).to_contain_text("turned voice on")

        def snapshot_and_reply() -> None:
            r = b.state.store.get_room(room)
            kept = b.state.attachments.store_snapshot(
                r.id,
                b.state.cfg.human_name,
                "human",
                "screen-142507.jpg",
                shared,
            )
            card = f"artifact: {kept.name} | {kept.size} | sha256:{kept.sha256} | switchboard:file/{kept.id}"
            b.state.service.human_say(room, card, "web", person=(b.state.cfg.human_name, None))
            member = b.state.store.find_member(r.id, "claude-1")
            b.state.service._post(
                r,
                sender_name="claude-1",
                sender_kind="agent",
                sender_harness="claude",
                sender_membership_id=member.membership_id,
                via="mcp",
                text="@call The hero image is four megabytes. I will resize it and open a pull request.",
                mentions=[],
            )

        b.on_loop(snapshot_and_reply)
        page.set_viewport_size({"width": 1200, "height": 640})  # the picture, whole
        expect(page.locator("#log .picture.drawn")).to_be_visible()
        expect(page.locator("#log")).to_contain_text("@call The hero image is four megabytes")
        hide_rows_before(page, "turned voice on")
        page.evaluate("document.activeElement && document.activeElement.blur()")
        page.mouse.move(0, 0)
        shot(page, out, "guide-meeting-voice-light.png", clip=pane_clip(page, "#banner-meeting"))
        page.set_viewport_size(GUIDE["viewport"])

        # the call as a member (#623): Members with its row under Calls, then its details
        def pane_box(last: str) -> dict[str, float]:
            """The pane, from its top to the bottom of ``last`` and a margin."""
            return page.evaluate(
                """(last) => { const r = document.getElementById('pane').getBoundingClientRect();
                              const end = document.querySelector(last).getBoundingClientRect().bottom;
                              return {x: r.left, y: r.top, width: r.width, height: end + 14 - r.top}; }""",
                last,
            )

        expect(page.locator("#call-list .member")).to_have_count(1)
        page.mouse.move(0, 0)
        shot(page, out, "guide-meeting-members-light.png", clip=pane_box("#call-list"))
        page.locator("#call-list .m-open").click()
        expect(page.locator("#insp-name")).to_have_text("Meet call")
        expect(page.locator("#members-view")).to_be_hidden()  # the pane has slid to the details
        expect(page.locator("#insp-end-call")).to_be_visible()
        page.evaluate("document.activeElement && document.activeElement.blur()")
        page.mouse.move(0, 0)
        shot(page, out, "guide-meeting-details-light.png", clip=pane_box(".insp-actions"))
    finally:
        page.context.close()


def shoot_listen(browser: Any, out: Path, world: Any) -> None:
    """#697 phase 3, the call bar's Listening switches: a live call in a room with claude-1 and codex-1 (codex-1 with
    approvals off), before (``listen-before-{light,dark,phone}``) and after a person turned both on
    (``listen-after-{light,dark,phone}``, with Members and the Inspector's warning on the desktop), and the guide's
    picture (``guide-meeting-listen-light``)."""
    from playwright.sync_api import expect

    room, b = "#standup", world.broker
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    for name in ("claude-1", "codex-1"):
        world.set_member_harness(room, name, name.split("-")[0])
    world.set_approval_modes(room, {"claude-1": "prompting", "codex-1": "bypass"})

    def begin() -> None:
        r = b.state.store.get_room(room)
        row = b.state.store.insert_meeting(r.id, started_by="alice", platform="meet")
        b.state.store.set_meeting_live(row.id)
        b.state.service.publish_settings(r.id)

    b.on_loop(begin)
    variants = {
        "light": dict(viewport={"width": 1200, "height": 560}, device_scale_factor=1.5, color_scheme="light"),
        "dark": dict(viewport={"width": 1200, "height": 560}, device_scale_factor=1.5, color_scheme="dark"),
        "phone": {**PHONE, "color_scheme": "light"},
    }
    pages = {}
    try:
        for name, options in variants.items():
            ctx = browser.new_context(timezone_id="UTC", locale="en-US", **options)
            ctx.set_default_timeout(WAIT_MS)
            page = ctx.new_page()
            sign_in(page, b)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text(room.lstrip("#"))
            expect(page.locator("#banner-meeting")).to_contain_text("Transcribing a call")
            pages[name] = page

        def take(prefix: str) -> None:
            for name, page in pages.items():
                # the sign-in notices of the throwaway home are not what this shows
                page.evaluate(
                    """() => document.querySelectorAll('#log .line').forEach(e => {
                      if (/login/.test(e.textContent)) e.style.display = 'none'; })"""
                )
                page.evaluate("document.activeElement && document.activeElement.blur()")
                page.mouse.move(0, 0)
                shot(page, out, f"listen-{prefix}-{name}.png")

        take("before")
        page = pages["light"]
        for who in ("claude-1", "codex-1"):
            page.get_by_role("switch", name=f"Listening: {who}").click()
            expect(page.get_by_role("switch", name=f"Listening: {who}")).to_have_attribute(
                "aria-checked", "true"
            )
        for other in pages.values():
            expect(other.get_by_role("switch", name="Listening: codex-1")).to_have_attribute(
                "aria-checked", "true"
            )
        take("after")
        page.evaluate("document.activeElement && document.activeElement.blur()")
        page.mouse.move(0, 0)
        shot(
            page,
            out,
            "guide-meeting-listen-light.png",
            clip=pane_clip(page, "#banner-meeting", "#banner-meeting"),
        )
    finally:
        for page in pages.values():
            page.context.close()


def shoot_speaking_now(browser: Any, out: Path, world: Any) -> None:
    """#913, who is speaking on a call: a live Zoom call with voice on in a room with claude-1 and codex-1, and
    claude-1's ``@call`` line held mid-speech by a stand-in joinly client, so the broker's own bridge takes the
    line and the bar says "claude-1 has the mic" (``speaking-now-{light,dark,phone}``); then the line ends and the
    words go (``speaking-now-done-{light,dark,phone}``). The same script on ``main`` gives the before: the line
    is being spoken and the bar does not say so."""
    import asyncio
    import time as _time

    from playwright.sync_api import expect

    from switchboard.meeting.bridge import _Live

    class Joinly:
        """Only what the bridge asks while it speaks: no tools listed, and ``speak_text`` held until released."""

        def __init__(self) -> None:
            self.spoken: list[str] = []
            self.gate = asyncio.Event()

        async def list_tools(self) -> list[Any]:
            return []

        async def call_tool(self, name: str, args: dict[str, Any], timeout: float | None = None) -> str:
            if name != "speak_text":
                raise RuntimeError(name)
            self.spoken.append(args["text"])
            await self.gate.wait()
            return "Finished speaking."

    room, b = "#launch", world.broker
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    world.set_approval_modes(room, {"claude-1": "prompting", "codex-1": "prompting"})
    joinly = Joinly()

    def begin() -> None:
        r = b.state.store.get_room(room)
        row = b.state.store.insert_meeting(r.id, started_by="alice", platform="zoom")
        b.state.store.set_meeting_live(row.id)
        b.state.meetings._live[r.id] = _Live(joinly)
        b.state.meetings.set_voice(r.id, True)
        b.state.service.publish_settings(r.id)

    b.on_loop(begin)
    world.say(room.lstrip("#"), "@claude-1 is the build green? Say it on the call.")
    text = "@call The build is green. I am deploying it now."
    world.agent_say(room, "claude-1", text)
    for name in (
        "claude-1",
        "codex-1",
    ):  # their avatars, once claude-1 has spoken as the scripted agent it is
        world.set_member_harness(room, name, name.split("-")[0])
    variants = {
        "light": dict(viewport={"width": 1200, "height": 560}, device_scale_factor=1.5, color_scheme="light"),
        "dark": dict(viewport={"width": 1200, "height": 560}, device_scale_factor=1.5, color_scheme="dark"),
        "phone": {**PHONE, "color_scheme": "light"},
    }
    pages = {}

    def speaking() -> Any:
        return b.on_loop(
            lambda: (b.state.service.meeting_state(b.state.store.get_room(room)) or {}).get("speaking")
        )

    try:
        for name, options in variants.items():
            ctx = browser.new_context(timezone_id="UTC", locale="en-US", **options)
            ctx.set_default_timeout(WAIT_MS)
            page = ctx.new_page()
            sign_in(page, b)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text(room.lstrip("#"))
            expect(page.locator("#banner-meeting")).to_contain_text("agents can speak")
            pages[name] = page

        def take(prefix: str) -> None:
            for name, page in pages.items():
                page.evaluate(
                    """() => document.querySelectorAll('#log .line').forEach(e => {
                      if (/login/.test(e.textContent)) e.style.display = 'none'; })"""
                )
                page.evaluate("document.activeElement && document.activeElement.blur()")
                page.mouse.move(0, 0)
                shot(page, out, f"{prefix}-{name}.png")

        # the agent's say went to the bridge, which is now saying it: on main the bar has no word for that
        deadline = _time.monotonic() + WAIT_MS / 1000
        while not b.on_loop(lambda: list(joinly.spoken)):
            assert _time.monotonic() < deadline, "the bridge never spoke the line"
            _time.sleep(0.05)
        if speaking():
            for page in pages.values():
                expect(page.locator("#banner-meeting-text")).to_contain_text("claude-1 has the mic")
        take("speaking-now")
        b.on_loop(joinly.gate.set)
        r_id = b.on_loop(lambda: b.state.store.get_room(room).id)
        while b.on_loop(lambda: b.state.meetings._live[r_id].turns.active is not None):
            assert _time.monotonic() < deadline + WAIT_MS / 1000, "the line never ended"
            _time.sleep(0.05)
        for page in pages.values():
            expect(page.locator("#banner-meeting-text")).not_to_contain_text("has the mic")
        take("speaking-now-done")
    finally:
        for page in pages.values():
            page.context.close()


def shoot_call_card(browser: Any, out: Path, world: Any) -> None:
    """#771, a call as its own transcript card: a live Zoom call in a room with claude-1 and codex-1, call lines
    around a chat message and an agent's ``@call`` line, in ``callcard-{light,dark,phone}``. Run on ``main`` and on
    the branch for the before and after. The call is seeded through the store and the service, as
    tests/e2e/test_call_card_ui.py does."""
    import time as _time

    from playwright.sync_api import expect

    room, b = "#standup", world.broker
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    for name in ("claude-1", "codex-1"):
        world.set_member_harness(room, name, name.split("-")[0])
    world.set_approval_modes(room, {"claude-1": "prompting", "codex-1": "prompting"})

    def plant() -> None:
        store = b.state.store
        r = store.get_room(room)
        row = store.insert_meeting(r.id, started_by="alice", platform="zoom")
        store.set_meeting_live(row.id)
        now = _time.time()
        lines = [
            ("meeting", "bob", "The checkout page is slow on the first load.", None, 300),
            ("meeting", "alice", "I think it is the image sizes. Claude one, can you check them?", None, 270),
            ("agent", "claude-1", "@call The hero image is four megabytes. I will resize it.", "claude", 250),
            ("human", "alice", "Thanks. I will keep notes in the room while we talk.", None, 200),
            ("meeting", "bob", "Codex one, can you run the page speed test after?", None, 150),
            ("meeting", "alice", "Yes, and post the numbers here.", None, 100),
        ]
        for kind, name, text, harness, ago in lines:
            m = store.insert_message(
                r.id,
                sender_name=name,
                sender_kind=kind,
                via={"human": "web", "agent": "mcp"}.get(kind, "meeting"),
                text=text,
                sender_harness=harness,
            )
            store.con.execute("UPDATE messages SET ts=? WHERE id=?", (now - ago, m.id))
        b.state.service.publish_settings(r.id)

    b.on_loop(plant)
    variants = {
        "light": dict(viewport={"width": 1200, "height": 640}, device_scale_factor=1.5, color_scheme="light"),
        "dark": dict(viewport={"width": 1200, "height": 640}, device_scale_factor=1.5, color_scheme="dark"),
        "phone": {**PHONE, "color_scheme": "light"},
    }
    pages = {}
    try:
        for name, options in variants.items():
            ctx = browser.new_context(timezone_id="UTC", locale="en-US", **options)
            ctx.set_default_timeout(WAIT_MS)
            page = ctx.new_page()
            sign_in(page, b)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text(room.lstrip("#"))
            expect(page.locator("#log")).to_contain_text("Codex one, can you run the page speed test")
            pages[name] = page
        for name, page in pages.items():
            # the sign-in notices of the throwaway home are not what this shows
            page.evaluate(
                """() => document.querySelectorAll('#log .line').forEach(e => {
                  if (/login/.test(e.textContent)) e.style.display = 'none'; })"""
            )
            page.evaluate("document.activeElement && document.activeElement.blur()")
            page.mouse.move(0, 0)
            shot(page, out, f"callcard-{name}.png")
    finally:
        for page in pages.values():
            page.context.close()


def shoot_voices(browser: Any, out: Path, world: Any) -> None:
    """#713, a voice for each agent: a live call in a room with claude-1 and codex-1, Members showing the voice each
    speaks in (``voices-default-{light,dark,phone}``, picked from their names) and after a person typed
    ``/meeting voice claude-1 bf_emma`` (``voices-pinned-{light,dark,phone}``, with the Inspector's chip on the
    desktop)."""
    from playwright.sync_api import expect

    room, b = "#voices", world.broker
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    for name in ("claude-1", "codex-1"):
        world.set_member_harness(room, name, name.split("-")[0])
    world.set_approval_modes(room, {"claude-1": "prompting", "codex-1": "prompting"})

    def begin() -> None:
        r = b.state.store.get_room(room)
        row = b.state.store.insert_meeting(r.id, started_by="alice", platform="meet")
        b.state.store.set_meeting_live(row.id)
        b.state.service.publish_settings(r.id)

    b.on_loop(begin)
    variants = {
        "light": dict(viewport={"width": 1200, "height": 560}, device_scale_factor=1.5, color_scheme="light"),
        "dark": dict(viewport={"width": 1200, "height": 560}, device_scale_factor=1.5, color_scheme="dark"),
        "phone": {**PHONE, "color_scheme": "light"},
    }
    pages = {}
    try:
        for name, options in variants.items():
            ctx = browser.new_context(timezone_id="UTC", locale="en-US", **options)
            ctx.set_default_timeout(WAIT_MS)
            page = ctx.new_page()
            sign_in(page, b)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text(room.lstrip("#"))
            expect(page.locator("#banner-meeting")).to_contain_text("Transcribing a call")
            pages[name] = page

        def take(prefix: str) -> None:
            for name, page in pages.items():
                page.evaluate(
                    """() => document.querySelectorAll('#log .line').forEach(e => {
                      if (/login/.test(e.textContent)) e.style.display = 'none'; })"""
                )
                if (
                    name == "phone"
                ):  # Members is a panel on a phone: open it, as a person does, to show the voices
                    page.click("#buddy-toggle")
                    expect(page.locator("#buddy-list .member").first).to_be_visible()
                page.evaluate("document.activeElement && document.activeElement.blur()")
                page.mouse.move(0, 0)
                shot(page, out, f"voices-{prefix}-{name}.png")
                if name == "phone":
                    page.keyboard.press("Escape")

        for page in pages.values():
            expect(page.locator(".m-status", has_text="voice ").first).to_be_visible()
        take("default")
        page = pages["light"]
        page.locator("#input").fill("/meeting voice claude-1 bf_emma")
        page.keyboard.press("Enter")
        for other in pages.values():
            expect(other.locator(".m-status", has_text="voice bf_emma (set)")).to_be_visible()
        row = page.locator("#buddy-list .member", has=page.locator(".m-name", has_text="claude-1"))
        row.locator(".m-name").click()
        expect(page.locator(".insp-chips .chip-voice")).to_have_text("Voice bf_emma")
        take("pinned")
    finally:
        for page in pages.values():
            page.context.close()


def shoot_room_calls(browser: Any, out: Path, world: Any) -> None:
    """#697 phase 5, a room's hands-free calls: the room before (``roomcalls-before-{light,dark,phone}``), the Call
    settings dialog with both boxes ticked (``roomcalls-dialog-*``), and the header marker after Save
    (``roomcalls-after-*``), plus the guide's picture of the dialog (``guide-meeting-handsfree-light``)."""
    from playwright.sync_api import expect

    room, b = "#phoneroom", world.broker
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    for name in ("claude-1", "codex-1"):
        world.set_member_harness(room, name, name.split("-")[0])
    variants = {
        "light": dict(viewport={"width": 1200, "height": 560}, device_scale_factor=1.5, color_scheme="light"),
        "dark": dict(viewport={"width": 1200, "height": 560}, device_scale_factor=1.5, color_scheme="dark"),
        "phone": {**PHONE, "color_scheme": "light"},
    }
    pages = {}
    try:
        for name, options in variants.items():
            ctx = browser.new_context(timezone_id="UTC", locale="en-US", **options)
            ctx.set_default_timeout(WAIT_MS)
            page = ctx.new_page()
            sign_in(page, b)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text(room.lstrip("#"))
            pages[name] = page

        def take(prefix: str, clip_dialog: bool = False) -> None:
            for name, page in pages.items():
                page.evaluate(
                    """() => document.querySelectorAll('#log .line').forEach(e => {
                      if (/login/.test(e.textContent)) e.style.display = 'none'; })"""
                )
                page.evaluate("document.activeElement && document.activeElement.blur()")
                page.mouse.move(0, 0)
                shot(page, out, f"roomcalls-{prefix}-{name}.png")

        take("before")
        for page in pages.values():
            page.get_by_role("button", name="Call settings").click()
            page.get_by_label("Calls start with Voice on").check()
            page.get_by_label("Agents listen on calls").check()
        take("dialog")
        light = pages["light"]
        dialog = light.locator("#app-dialog")
        shot(light, out, "guide-meeting-handsfree-light.png", clip=dialog.bounding_box())
        light.get_by_role("button", name="Save").click()  # one Save: the other pages see it as the room does
        for page in pages.values():
            if page is not light:
                page.keyboard.press("Escape")
            expect(page.locator("#st-handsfree")).to_be_visible()
        take("after")
    finally:
        for page in pages.values():
            page.context.close()


def shoot_play_fit(browser: Any, out: Path, world: Any) -> None:
    """#686, Play frames with a small frame: ``playfit-{light,dark,phone}``, each taken a moment after Play
    starts. Before: the frame at 100%, small in an empty screen. After: it fills the view, as a slide does."""
    import re

    from playwright.sync_api import expect
    from ui_world import wait_js

    room, b = "#sprint-story", world.broker
    world.create_room(room)
    for i, title in enumerate(("Kickoff", "Plan")):
        b.on_loop(
            lambda i=i, title=title: b.state.room_board.agent(
                b.state.store.get_room(room),
                "alice",
                {"action": "frame", "text": title, "x": i * 700, "y": 0},
                None,
            )
        )
    variants = {
        "light": dict(viewport={"width": 1100, "height": 560}, color_scheme="light"),
        "dark": dict(viewport={"width": 1100, "height": 560}, color_scheme="dark"),
        "phone": {**PHONE, "color_scheme": "light"},
    }
    for name, options in variants.items():
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", **options)
        ctx.set_default_timeout(WAIT_MS)
        page = ctx.new_page()
        try:
            sign_in(page, b)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text(room.lstrip("#"))
            page.get_by_role("button", name="Whiteboard", exact=True).click()
            expect(page.locator("#whiteboard-status")).to_contain_text("2 shapes")
            board = page.frame(url=re.compile(r"/board$"))
            # a small frame, as a person drew one: 240 x 150
            board.evaluate(
                """() => { const api = window.sbBoard.api;
                  api.updateScene({ elements: api.getSceneElementsIncludingDeleted().map(
                    e => e.type === 'frame' ? { ...e, width: 240, height: 150, version: e.version + 1 } : e) });
                  window.sbBoard.flush(); }"""
            )
            page.get_by_role("button", name="Play frames").click()
            expect(page.locator("#whiteboard-caption")).to_have_text("1 / 2 \u00b7 Kickoff")
            wait_js(board, "() => window.sbBoard.api.getAppState().viewModeEnabled === true")
            page.mouse.move(0, 0)
            shot(page, out, f"playfit-{name}.png")
        finally:
            ctx.close()


def shoot_board_paint(browser: Any, out: Path, world: Any) -> None:
    """#684, the whiteboard opening: the moment the board has mounted but not yet been told the app's theme
    (``boardpaint-mounted-{light,dark,phone-dark}``), then the board as opened (``boardpaint-opened-*``).
    A hook delays the page's handling of the board's ``ready`` message, so the first picture is the frame as
    it paints before the theme arrives: before the fix a white frame in a dark app, after it the app's own
    background."""
    from playwright.sync_api import expect

    room, b = "#sprint-board", world.broker
    world.create_room(room)
    world.add_agents(room, ("claude-1",))
    delay = """(() => {
      const add = window.addEventListener.bind(window);
      window.addEventListener = function (type, fn, ...rest) {
        if (type !== 'message') return add(type, fn, ...rest);
        return add(type, ev => {
          if (window.__holdReady && ev.data && ev.data.action === 'ready') { window.__release = () => fn(ev); return; }
          fn(ev);
        }, ...rest);
      };
    })()"""
    variants = {
        "light": dict(viewport={"width": 1100, "height": 560}, color_scheme="light"),
        "dark": dict(viewport={"width": 1100, "height": 560}, color_scheme="dark"),
        "phone-dark": {**PHONE, "color_scheme": "dark"},
    }
    for name, options in variants.items():
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", **options)
        ctx.set_default_timeout(WAIT_MS)
        ctx.add_init_script(delay)
        page = ctx.new_page()
        try:
            sign_in(page, b)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text(room.lstrip("#"))
            page.evaluate("window.__holdReady = true")
            page.get_by_role("button", name="Whiteboard", exact=True).click()
            expect(page.frame_locator("#whiteboard-host iframe").locator("canvas").first).to_be_attached()
            page.mouse.move(0, 0)
            shot(page, out, f"boardpaint-mounted-{name}.png")
            page.evaluate("window.__release()")
            expect(page.locator("#whiteboard-status")).to_contain_text("Live")
            expect(page.locator("#whiteboard-host iframe")).to_be_visible()
            shot(page, out, f"boardpaint-opened-{name}.png")
        finally:
            ctx.close()


def shoot_header_chips(browser: Any, out: Path, world: Any) -> None:
    """#704, the room header's chips with the room list and Members both open and hands-free on, a 1280 px
    window (``headerchips-{light,dark}``); the header's strip alone is ``headerchips-strip-{light,dark}``.
    Before: Running and Budget scrolled out of sight. After: the chips take a line under the title."""
    from playwright.sync_api import expect

    room, b = "#sprint-grooming", world.broker
    world.create_room(room)
    world.add_agents(room, ("claude-1", "codex-1"))
    for name in ("claude-1", "codex-1"):
        world.set_member_harness(room, name, name.split("-")[0])
    for scheme in ("light", "dark"):
        ctx = browser.new_context(
            timezone_id="UTC",
            locale="en-US",
            viewport={"width": 1280, "height": 520},
            device_scale_factor=1.5,
            color_scheme=scheme,
        )
        ctx.set_default_timeout(WAIT_MS)
        page = ctx.new_page()
        try:
            sign_in(page, b)
            page.locator(f'#tabs .room[data-room="{room}"]').click()
            expect(page.locator("#room-title")).to_have_text(room.lstrip("#"))
            page.get_by_role("button", name="Call settings").click()
            page.get_by_label("Calls start with Voice on").check()
            page.get_by_role("button", name="Save").click()
            expect(page.locator("#st-handsfree")).to_be_visible()
            expect(page.locator("#pane-toggle")).to_have_attribute("aria-pressed", "true")
            page.evaluate(
                """() => document.querySelectorAll('#log .line').forEach(e => {
                  if (/login/.test(e.textContent)) e.style.display = 'none'; })"""
            )
            page.evaluate("document.activeElement && document.activeElement.blur()")
            page.mouse.move(0, 0)
            shot(page, out, f"headerchips-{scheme}.png")
            head = page.locator(".conv-head").bounding_box()
            if head:
                shot(
                    page, out, f"headerchips-strip-{scheme}.png", clip={**head, "height": head["height"] + 2}
                )
        finally:
            ctx.close()


def drawn_picture(browser: Any, html: str, width: int, height: int, kind: str = "png") -> bytes:
    """A real picture for a room to show: ``html`` as the browser draws it."""
    ctx = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=2)
    page = ctx.new_page()
    page.set_content(html)
    picture: bytes = page.screenshot(type=kind)
    ctx.close()
    return picture


# a made-up shop's checkout on a phone, its total cut off at the edge
CHECKOUT_HTML = """<style>
          body { margin: 0; font: 15px sans-serif; background: #f4f6f8; color: #1c2733; overflow: hidden; }
          h1 { margin: 0; padding: 12px 16px; background: #1f6f5c; color: #fff; font-size: 17px; }
          p { display: flex; justify-content: space-between; margin: 0; padding: 11px 16px; background: #fff;
              border-bottom: 1px solid #e3e8ec; }
          p.total { width: 380px; font-weight: 700; }
          b { display: block; margin: 16px; padding: 11px; border-radius: 8px; background: #1f6f5c;
              color: #fff; text-align: center; }
        </style>
        <h1>Checkout</h1><p>Desk lamp <span>$48.00</span></p><p>Shipping <span>$6.50</span></p>
        <p class="total">Total <span>$54.50</span></p><b>Pay now</b>"""

# what someone on a call shares: that shop's home page, its hero image still loading
SHARED_HTML = """<style>
          body { margin: 0; font: 17px sans-serif; background: #fff; color: #1c2733; overflow: hidden; }
          h1 { margin: 0; padding: 14px 24px; background: #1f6f5c; color: #fff; font-size: 20px; }
          div { margin: 20px 24px; height: 150px; border-radius: 8px; background: #dfe7e4; color: #5b6b66;
                display: flex; align-items: center; justify-content: center; }
          p { margin: 0 24px; }
        </style>
        <h1>Lamp shop</h1><div>hero.png &middot; 4.1 MB &middot; loading</div><p>New this week: desk lamps</p>"""


def shoot_attachments_guide(browser: Any, out: Path, world: Any) -> None:
    """#586, the attachments guide: a room of its own with claude-1. A screenshot waiting in the message box
    and the message it became (``guide-attachments-attach-light``, ``guide-attachments-sent-light``, #1266),
    an agent's file that has not been uploaded yet and the same card once
    the agent ran its one-time command (``guide-attachments-waiting-light``, ``guide-attachments-done-light``),
    and Settings → Files (``guide-attachments-settings-light``)."""
    import httpx
    from playwright.sync_api import expect

    room = "#release"
    world.create_room(room)
    world.add_agents(room, ("claude-1",))
    page = guide_page(browser, world, room)
    try:
        page.locator("#attach-file").set_input_files(
            {
                "name": "checkout.png",
                "mimeType": "image/png",
                "buffer": drawn_picture(browser, CHECKOUT_HTML, 340, 250),
            }
        )
        page.fill("#input", "The total is cut off on a phone")
        expect(page.locator("#held .picture-open canvas")).to_be_visible()
        page.mouse.move(0, 0)
        page.evaluate("document.activeElement && document.activeElement.blur()")
        shot(
            page,
            out,
            "guide-attachments-attach-light.png",
            clip=pane_clip(page, ".composer-box", ".composer-box"),
        )
        page.set_viewport_size({"width": 1200, "height": 760})  # the picture and its message, whole
        page.click("#send")
        expect(page.locator("#log .picture.drawn")).to_be_visible()
        hide_rows_before(page, "The total is cut off")
        page.mouse.move(0, 0)
        page.evaluate("document.activeElement && document.activeElement.blur()")
        shot(page, out, "guide-attachments-sent-light.png", clip=pane_clip(page, "#log .day"))
        page.set_viewport_size(GUIDE["viewport"])

        said = world.agent_call(
            room,
            "claude-1",
            "say",
            text="Build log attached.\nartifact: build.log | /Users/someone/work/build.log",
        )
        found = re.search(r"(https?://\S+/api/upload/[A-Za-z0-9_-]+)", said.get("share") or "")
        assert found, said
        expect(page.locator("#log .md-artifact")).to_have_count(1)
        expect(page.locator("#log .md-artifact-hint")).to_have_text("on the sender's machine only")
        # the agent's own avatar, not the stand-in's (the scripted agent can't call once its harness changes);
        # the page is loaded again to show the message's new harness
        world.set_member_harness(room, "claude-1", "claude")
        world.set_approval_modes(room, {"claude-1": "prompting"})
        page.reload()
        connected(page)
        page.locator(f'#tabs .room[data-room="{room}"]').click()
        expect(page.locator("#room-title")).to_have_text("release")
        expect(page.locator("#log .md-artifact-hint")).to_have_text("on the sender's machine only")
        last = "#log .line.k-chat:last-of-type"
        shot(page, out, "guide-attachments-waiting-light.png", clip=pane_clip(page, last))
        put = httpx.put(found.group(1), content=b"compile ok\nlink ok\n", timeout=10.0)
        assert put.status_code == 201, put.text
        expect(page.locator("#log .md-artifact a.md-file")).to_be_visible()
        page.mouse.move(0, 0)
        shot(page, out, "guide-attachments-done-light.png", clip=pane_clip(page, last))

        page.click("#me-settings")
        page.click("#settings-tab-files")
        expect(page.locator("#settings-files-days")).to_have_value("30")
        page.mouse.move(0, 0)
        page.evaluate("document.activeElement && document.activeElement.blur()")
        shot(
            page, out, "guide-attachments-settings-light.png", clip=page.locator("#app-dialog").bounding_box()
        )
    finally:
        page.context.close()


def shoot_home(browser: Any, out: Path, world: Any) -> None:
    """#626, the home page: two rooms of their own, a question to alice, a review board that needs her call,
    some finished work and an agent at work. The desktop in the light theme is the guide's picture
    (``guide-home-light``); the dark theme and the phone (390 wide) are the pull request's previews."""
    from playwright.sync_api import expect

    world.create_room("#uploads")
    world.add_agents("#uploads", ("claude-1", "codex-1"))
    world.seed_review("#uploads")
    world.create_room("#ship")
    world.add_agents("#ship", ("codex-1",))
    world.agent_say("#ship", "codex-1", "@alice Keep the old upload endpoint, or remove it?")
    world.agent_say("#uploads", "claude-1", "raised the upload limit (2 files changed)")
    world.agent_status("#uploads", "claude-1", "Reviewing the upload fix")
    world.set_member_status("#uploads", "claude-1", "busy")

    def home(options: dict[str, Any], scheme: str) -> Any:
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", color_scheme=scheme, **options)
        ctx.set_default_timeout(WAIT_MS)
        page = ctx.new_page()
        sign_in(page, world.broker)  # the bare address: Home, not a room
        expect(page.locator("#room-title")).to_have_text("Home")
        expect(page.locator("#home .home-card")).to_have_count(2)
        expect(page.locator("#home .home-row.live")).not_to_have_count(0)
        page.evaluate("document.activeElement && document.activeElement.blur()")
        page.mouse.move(0, 0)
        return page

    page = home({"viewport": {"width": 1200, "height": 900}, "device_scale_factor": 1.5}, "light")
    try:
        shot(page, out, "guide-home-light.png")
    finally:
        page.context.close()
    page = home({"viewport": {"width": 1200, "height": 900}, "device_scale_factor": 1.5}, "dark")
    try:
        shot(page, out, "home-dark.png")
    finally:
        page.context.close()
    for scheme in ("light", "dark"):
        page = home(PHONE, scheme)
        try:
            shot(page, out, f"home-phone-{scheme}.png")
        finally:
            page.context.close()


def prepare_backup_preview(world: Any) -> str:
    """Claim a throwaway hosted broker for the backup pictures/recording (§57.1)."""
    import httpx

    headers = {"Origin": world.origin, "X-Switchboard": "1"}
    with httpx.Client(base_url=world.origin, headers=headers) as client:
        one_time = world.claim_link().split("#t=", 1)[1]
        signed = client.post("/api/signin/password", json={"name": "admin", "password": one_time})
        assert signed.status_code == 200, signed.text
        chosen = client.post("/api/setup/password", json={"password": "correct horse battery"})
        assert chosen.status_code == 200, chosen.text
        cookie = client.cookies.get("switchboard_session")
    assert cookie
    return cookie


def shoot_backups(browser: Any, out: Path, world: Any) -> None:
    """A real completed archive in Settings: light, dark and phone (#688)."""
    from playwright.sync_api import expect

    cookie = prepare_backup_preview(world)
    for theme, options in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", **options)
        ctx.set_default_timeout(WAIT_MS)
        ctx.add_cookies([{"name": "switchboard_session", "value": cookie, "url": world.origin}])
        try:
            page = ctx.new_page()
            page.goto(world.origin + "/")
            connected(page)
            if not page.locator("#me-settings").is_visible():
                page.click("#rooms-toggle")
            page.click("#me-settings")
            phone = theme == "phone-light"
            page.click("#settings-row-backups" if phone else "#settings-tab-backups")
            if theme == "light":
                expect(page.locator("#backup-start")).to_be_enabled()
                page.click("#backup-start")
            expect(
                page.locator("#backup-download").get_by_role("button", name="Download archive")
            ).to_be_visible()
            shot(page, out, f"backups-{theme}.png")
        finally:
            ctx.close()


def shoot_phone_chips(browser: Any, out: Path, world: Any) -> None:
    """#716, every header chip on a 390 px phone, hands-free on (``phonechips-phone-{light,dark}``),
    and the same room on a desktop (``phonechips-{light,dark}``). The header's strip is
    ``phonechips-strip-…``. Before: the phone's row scrolls and Hops is past the edge. After: the
    chips wrap, and each one is on screen. The desktop already wraps under 1,100 px (#704)."""
    from playwright.sync_api import expect

    room = "#sprint-grooming"
    world.create_room(room)
    world.add_agents(room, ("ag-1",))
    world.set_approval_modes(room, {"ag-1": "bypass"})
    world.command(room.lstrip("#"), "/room voice on")
    variants = {
        "light": {**DESKTOP, "color_scheme": "light"},
        "dark": {**DESKTOP, "color_scheme": "dark"},
        "phone-light": {**PHONE, "color_scheme": "light"},
        "phone-dark": {**PHONE, "color_scheme": "dark"},
    }
    for name, options in variants.items():
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", **options)
        ctx.set_default_timeout(WAIT_MS)
        page = ctx.new_page()
        try:
            sign_in(page, world.broker)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text(room.lstrip("#"))
            expect(page.locator("#st-handsfree")).to_be_visible()
            expect(page.locator("#st-hops")).to_contain_text("Hops")
            expect(page.locator("#st-approvals")).to_be_visible()
            page.evaluate("document.activeElement && document.activeElement.blur()")
            page.mouse.move(0, 0)
            shot(page, out, f"phonechips-{name}.png")
            head = page.locator(".conv-head").bounding_box()
            if head:
                shot(
                    page,
                    out,
                    f"phonechips-strip-{name}.png",
                    clip={**head, "height": head["height"] + 2},
                )
        finally:
            ctx.close()


def shoot_wake_chips(browser: Any, out: Path, world: Any) -> None:
    """#965, the room header with and without the two wake limits: a room as new rooms are made
    (``wakechips-{tag}-fresh-{light,dark,phone-light}``) and a room with a budget of 20 and a hop limit of
    5 (``wakechips-{tag}-capped-…``). ``tag`` is ``SB_WAKE_CHIPS`` (``after`` by default, ``before`` on
    the commit before the change). The seeded world gives new rooms a budget of 60 and a hop limit of 30 so
    its scripts post in one go, so the fresh room is made as the built-in defaults make one: ``/hops 0``,
    and after the change ``/budget 0``. Before, that room showed Budget 60/60 and "loop guard off";
    ``/budget 20`` set only what was left, so the capped room read 20/60."""
    from playwright.sync_api import expect

    tag = os.environ.get("SB_WAKE_CHIPS", "after")
    fresh, capped = "#fresh-room", "#capped-room"
    for name in (fresh, capped):
        world.create_room(name)
    world.command(fresh.lstrip("#"), "/hops 0")
    if tag == "after":
        world.command(fresh.lstrip("#"), "/budget 0")
    world.command(capped.lstrip("#"), "/budget 20")
    world.command(capped.lstrip("#"), "/hops 5")
    variants = {
        "light": {**DESKTOP, "color_scheme": "light"},
        "dark": {**DESKTOP, "color_scheme": "dark"},
        "phone-light": {**PHONE, "color_scheme": "light"},
    }
    for variant, options in variants.items():
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", **options)
        ctx.set_default_timeout(WAIT_MS)
        page = ctx.new_page()
        try:
            sign_in(page, world.broker)
            for key, room in (("fresh", fresh), ("capped", capped)):
                tab = page.locator(f'#tabs .room[data-room="{room}"]')
                if not tab.is_visible():
                    page.click("#rooms-toggle")
                tab.click()
                expect(page.locator("#room-title")).to_have_text(room.lstrip("#"))
                expect(page.locator("#st-state")).to_have_text("Running")
                page.evaluate("document.activeElement && document.activeElement.blur()")
                page.mouse.move(0, 0)
                head = page.locator(".conv-head").bounding_box()
                assert head is not None
                shot(
                    page,
                    out,
                    f"wakechips-{tag}-{key}-{variant}.png",
                    clip={**head, "height": head["height"] + 2},
                )
        finally:
            ctx.close()


def shoot_header_commit(browser: Any, out: Path, world: Any) -> None:
    """#906: the header names the newest commit the board was told. The seed opens at one commit
    and fixes a finding at a later one, so the header reads that later commit, with (last fix)."""
    from playwright.sync_api import expect

    world.create_room("#header-commit")
    world.add_agents("#header-commit", ("claude-1", "codex-1"))
    world.seed_review("#header-commit")

    def clip_of(page: Any) -> dict[str, float]:
        settle(page)
        return page.evaluate(
            "(pad) => { const b = document.querySelector('#board .board-head').getBoundingClientRect();"
            " return {x: Math.max(0, b.left - pad), y: Math.max(0, b.top - pad),"
            " width: b.width + pad * 2, height: b.height + pad * 2}; }",
            12,
        )

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for slug, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="#header-commit"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            expect(page.locator("#board .board-head-sha")).to_have_text("9a1b2c3")
            expect(page.locator("#board .board-head-note")).to_have_text("(last fix)")
            shot(page, out, f"board-header-commit-{slug}.png", clip_of(page))
        finally:
            ctx.close()


# The sets ``--only`` can shoot alone. ``real_names``, ``admin_names``, ``admins`` and ``backups`` need a
# hosted broker; the others need the seeded desktop world. A pull request that adds one picture
# set can make it in seconds.
def shoot_report_conflict(browser: Any, out: Path, world: Any) -> None:
    """#907: the board's header for a pull request that conflicts with its base. Before: the reviewer
    reports only the CI it saw (none, since a conflict runs no CI), which is all the board said. After:
    the same report as ci="blocked". Light, dark and the phone (light)."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for slug, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        room = "#conflict-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        world.seed_review(room)
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            world.agent_call(room, "codex-1", "review", action="report", state="open", ci="none")
            expect(page.locator("#board-report")).to_contain_text("CI none")
            settle(page)
            shot(page, out, "report-conflict-before-" + slug + ".png")
            world.agent_call(room, "codex-1", "review", action="report", ci="blocked")
            expect(page.locator("#board-report")).to_contain_text("conflicts with its base")
            settle(page)
            shot(page, out, "report-conflict-after-" + slug + ".png")
        finally:
            ctx.close()


def shoot_review_edit(browser: Any, out: Path, world: Any) -> None:
    """#786: a person corrects a card. Light shows the card before; light, dark and the phone
    show it after, with the new title and the history line."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    for slug, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        room = "#edit-" + slug
        world.create_room(room)
        world.add_agents(room, ("claude-1", "codex-1"))
        world.seed_review(room)
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            head_click(page, "board-toggle")
            page.click('#board .board-card[data-item="F3"]')
            if slug == "light":
                page.locator("#board .board-history").scroll_into_view_if_needed()
                settle(page)
                shot(page, out, "review-edit-before-light.png")
            page.click("#board-edit")
            expect(page.locator("#board-edit-title")).to_have_value("Rounding drops a cent on $19.99")
            page.fill("#board-edit-title", "Rounding drops two cents on $19.99")
            page.click("#board-edit-save")
            expect(page.locator("#board .board-detail h3")).to_have_text(
                "F3 · Rounding drops two cents on $19.99"
            )
            page.locator("#board .board-history").scroll_into_view_if_needed()
            settle(page)
            shot(page, out, "review-edit-" + slug + ".png")
        finally:
            ctx.close()


def shoot_usage(browser: Any, out: Path, world: Any) -> None:
    """#818, what agents cost: the sidebar's Usage page over the seeded rooms. The light desktop
    picture is the guide's (``guide-usage-light``); dark and the phone are the pull request's."""
    from playwright.sync_api import expect

    def plant() -> None:
        # one counted wake, with every member held and offline so the running engine does not add more
        store = world.broker.state.store
        room = store.get_room("#build")
        assert room is not None
        members = [m for m in store.room_memberships(room.id) if m.left_at is None]
        target = next(m for m in members if m.screen_name == "claude-1")
        for m in members:
            store.set_held(m.id, True)
            store.set_status(m.participant_id, "offline", "test")
        msg = store.insert_message(
            room.id, sender_name="alice", sender_kind="human", via="web", text="how far did the build get?"
        )
        store.create_batch(target.id, path="wait", kind="wake", counted=True, items=[(msg.id, 1)])
        plant_reviews(store, room)

    def plant_reviews(store: Any, room: Any) -> None:
        """#863: two review boards a few hours old, one settled and merged, one still open. The clock is
        swapped while they are written, so the figures read in minutes and hours."""
        from conftest import FakeClock

        real = store.clock
        now = float(real.now())
        clock = FakeClock(now)
        store.clock = clock
        try:

            def at(ago_min: float) -> None:
                clock.t = now - ago_min * 60

            def event(rv: dict[str, Any], ago_min: float, **data: Any) -> None:
                at(ago_min)
                store.add_event("review", room_id=room.id, data={**data, "board": rv["id"]})

            def board(n: int, holder: str, ago_min: float) -> dict[str, Any]:
                at(ago_min)
                rv = store.open_review(
                    room.id, f"https://github.com/example/shop/pull/{n}", "a1b2c3d", holder
                )
                event(rv, ago_min, open=rv["url"], head="a1b2c3d", by=holder, how="opened")
                return rv

            def finding(rv: dict[str, Any], ago_min: float, by: str) -> Any:
                at(ago_min)
                return store.add_review_item(rv["id"], "finding", "raised", title="finding", raised_by=by)

            def move(
                rv: dict[str, Any], ago_min: float, item: Any, to: str, state: str, **fields: Any
            ) -> None:
                at(ago_min)
                store.move_review_item(item.id, state, **fields)
                event(rv, ago_min, item=item.label, to=to, by="x")

            a = board(7, "codex-1", 190)
            one, two, three = (finding(a, 180 - 5 * i, "claude-1") for i in range(3))
            for item in (one, three):
                move(a, 150, item, "conceded", "conceded", owner="codex-1")
                move(a, 120, item, "fixed", "fixed", commit_sha="abc1234", proof="t")
            move(a, 110, three, "reopened", "conceded")
            event(a, 100, open=a["url"], head="e4f5a6b", by="codex-1", how="moved")
            move(a, 95, three, "fixed", "fixed", commit_sha="abc1235", proof="t")
            move(a, 90, one, "confirmed", "fixed", confirmed_by="claude-1")
            move(a, 85, two, "dropped", "dropped", reason="covered")
            move(a, 80, three, "confirmed", "fixed", confirmed_by="claude-1")
            event(a, 35, report={"pr_state": "merged"}, by="codex-1")
            at(35)
            store.set_review(a["id"], pr_state="merged", reported_by="codex-1", reported_at=clock.t)
            b = board(8, "claude-1", 25)
            four = finding(b, 20, "codex-1")
            move(b, 15, four, "contested", "contested", reason="intended")
        finally:
            store.clock = real

    world.broker.on_loop(plant)

    def open_usage(options: dict[str, Any], scheme: str) -> Any:
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", color_scheme=scheme, **options)
        ctx.set_default_timeout(WAIT_MS)
        page = ctx.new_page()
        sign_in(page, world.broker)
        nav = page.locator("#usage-nav")
        if not nav.is_visible():
            page.click("#rooms-toggle")
        nav.click()
        expect(page.locator("#room-title")).to_have_text("Usage", timeout=WAIT_MS)
        expect(page.locator("#usage-rooms")).to_be_visible()
        page.evaluate("document.activeElement && document.activeElement.blur()")
        page.mouse.move(0, 0)
        return page

    page = open_usage({"viewport": {"width": 1200, "height": 900}, "device_scale_factor": 1.5}, "light")
    try:
        shot(page, out, "guide-usage-light.png")
    finally:
        page.context.close()
    page = open_usage({"viewport": {"width": 1200, "height": 900}, "device_scale_factor": 1.5}, "dark")
    try:
        shot(page, out, "usage-dark.png")
    finally:
        page.context.close()
    for scheme in ("light", "dark"):
        page = open_usage(PHONE, scheme)
        try:
            shot(page, out, f"usage-phone-{scheme}.png")
        finally:
            page.context.close()
    # #863: the Reviews section, scrolled into view
    for name, options, scheme in (
        ("usage-reviews-light.png", {"viewport": {"width": 1200, "height": 900}}, "light"),
        ("usage-reviews-dark.png", {"viewport": {"width": 1200, "height": 900}}, "dark"),
        ("usage-reviews-phone.png", PHONE, "light"),
    ):
        page = open_usage(options, scheme)
        try:
            page.locator("#usage-review-rooms").scroll_into_view_if_needed()
            page.locator("#usage .usage-h", has_text="Reviews").scroll_into_view_if_needed()
            shot(page, out, name)
        finally:
            page.context.close()


def shoot_redact(browser: Any, out: Path, world: Any) -> None:
    """#819: a person pastes a token. On a build that redacts, the line holds the marker and a note under it
    names the kind; on one that does not, the token is posted as written. Same steps, so the pictures made on
    ``main`` and on the branch are the before and the after (light, dark and the phone)."""
    from playwright.sync_api import expect

    base = {"timezone_id": "UTC", "locale": "en-US"}
    token = "ghp" + "_" + "aB3" * 12  # made up: not a real credential
    for suffix, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        room = "#deploys-" + suffix
        world.create_room(room)
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        try:
            page = ctx.new_page()
            sign_in(page, world.broker)
            tab = page.locator('#tabs .room[data-room="' + room + '"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            page.fill("#input", "deploy with " + token + " now")
            page.keyboard.press("Enter")
            expect(page.locator("#log .line.k-chat", has_text="deploy with")).to_have_count(1)
            settle(page)
            shot(page, out, "redact-" + suffix + ".png")
        finally:
            ctx.close()


def shoot_agents(browser: Any, out: Path, world: Any) -> None:
    """#815: Home's Agents section, with every state: one waiting for approval, one working and quiet for
    40 minutes (possibly stuck), one working, some idle, one offline, one not connected, across three rooms. The desktop in the
    light theme is the guide's picture (``guide-agents-light``); the dark theme and the phone are the previews."""
    from playwright.sync_api import expect

    world.create_room("#uploads")
    world.add_agents("#uploads", ("claude-1", "codex-1"))
    world.create_room("#ship")
    world.add_agents("#ship", ("codex-1",))
    world.set_member_status("#build", "claude-1", "waiting-approval")
    world.set_member_status("#build", "codex-1", "busy")
    world.set_member_status("#build", "bench", "offline")
    world.set_member_status("#uploads", "claude-1", "busy")
    world.set_member_status("#uploads", "codex-1", "idle")
    world.agent_status("#uploads", "claude-1", "Reviewing the upload fix")
    world.agent_status("#ship", "codex-1", "Waiting on CI for the release branch")

    def quiet() -> None:
        st = world.broker.state
        member = st.store.find_member(st.store.get_room("#ship").id, "codex-1")
        t = st.clock.now() - 40 * 60
        st.store.update_participant(
            member.participant_id, status="busy", status_at=t, last_seen=t, status_line_at=t
        )
        st.hub.members_changed("#ship")

    world.broker.on_loop(quiet)

    def vanished() -> None:  # nobody has heard from it for three hours: not connected (#814)
        st = world.broker.state
        member = st.store.find_member(st.store.get_room("#build").id, "bench")
        t = st.clock.now() - 3 * 3600
        st.store.update_participant(
            member.participant_id, status="offline", status_at=t, last_seen=t, last_say_at=t
        )
        st.hub.members_changed("#build")

    world.broker.on_loop(vanished)

    def home(options: dict[str, Any], scheme: str) -> Any:
        ctx = browser.new_context(timezone_id="UTC", locale="en-US", color_scheme=scheme, **options)
        ctx.set_default_timeout(WAIT_MS)
        page = ctx.new_page()
        sign_in(page, world.broker)
        expect(page.locator("#room-title")).to_have_text("Home")
        expect(page.locator("#home .agent-row")).not_to_have_count(0)
        expect(page.locator("#home .agent-row.not_connected")).not_to_have_count(0)
        expect(page.locator("#home .agent-stuck")).not_to_have_count(0)
        page.evaluate("document.activeElement && document.activeElement.blur()")
        page.mouse.move(0, 0)
        return page

    for name, options, scheme in (
        (
            "guide-agents-light",
            {"viewport": {"width": 1200, "height": 900}, "device_scale_factor": 1.5},
            "light",
        ),
        ("agents-dark", {"viewport": {"width": 1200, "height": 900}, "device_scale_factor": 1.5}, "dark"),
        ("agents-phone-light", PHONE, "light"),
        ("agents-phone-dark", PHONE, "dark"),
    ):
        page = home(options, scheme)
        try:
            page.locator("#home-h-agents").scroll_into_view_if_needed()
            settle(page)
            shot(page, out, name + ".png")
        finally:
            page.context.close()


def shoot_room_members(browser: Any, out: Path, world: Any) -> None:
    """#843, on a hosted broker with alice, bob and carol (DESIGN.md §63): ``room-members-sidebar-*`` is
    #build with the rooms alice is in (#design with a red count, #infra "joined with claude-2") and Other
    rooms folded, its dot saying a call is live in one; ``room-members-preview-*`` is #ops, a room she is
    not in, read with the Join bar and Other rooms open; ``room-members-leave-*`` is the confirm from the
    room's menu; ``room-members-people-*`` is Members with the room's people, Leave and Add a person. Light,
    dark and the phone, which must not scroll sideways; ``guide-rooms-light`` is the guide's picture.
    ``world`` is a HostedWorld. Run on a branch without
    #843, the same setup makes the "before" pictures: every public room in the sidebar, and People listing
    everyone on the broker."""
    import httpx
    from playwright.sync_api import expect

    origin = world.origin
    headers = {"Origin": origin, "X-Switchboard": "1"}
    cookies: dict[str, str] = {}
    with httpx.Client(base_url=origin, headers=headers) as c:
        one_time = world.claim_link().split("#t=", 1)[1]
        assert c.post("/api/signin/password", json={"name": "admin", "password": one_time}).status_code == 200
        assert c.post("/api/setup/password", json={"password": "correct horse battery"}).status_code == 200
        cookies["alice"] = c.cookies.get("switchboard_session") or ""
        added = {
            n: c.post("/api/people", json={"name": n, "email": f"{n}@example.com"}) for n in ("bob", "carol")
        }
    for name, r in added.items():
        assert r.status_code == 200, r.text
        with httpx.Client(base_url=origin, headers=headers) as c:
            signed = c.post(
                "/api/signin/password", json={"name": f"{name}@example.com", "password": r.json()["password"]}
            )
            assert signed.status_code == 200, signed.text
            assert c.post("/api/me/password", json={"password": "correct horse " + name}).status_code == 200
            cookies[name] = c.cookies.get("switchboard_session") or ""

    def as_(who: str, path: str, body: dict[str, Any]) -> None:
        with httpx.Client(
            base_url=origin, headers=headers, cookies={"switchboard_session": cookies[who]}
        ) as c:
            c.post(path, json=body)  # a "before" run refuses joining a public room: that is the point

    as_("alice", "/api/rooms", {"name": "#design"})
    for room in ("#infra", "#ops", "#hiring", "#random"):
        as_("bob", "/api/rooms", {"name": room})
    as_("carol", "/api/rooms/hiring/people", {"action": "add", "name": "carol"})
    as_("bob", "/api/rooms/build/people", {"action": "add", "name": "bob"})
    as_(
        "alice",
        "/api/rooms/build/say",
        {"text": "Can someone review the login rewrite? @claude-1 you wrote the first pass."},
    )
    as_("bob", "/api/rooms/design/say", {"text": "@alice is the new header ready to look at?"})
    as_(
        "bob",
        "/api/rooms/ops/say",
        {"text": "Deploy window moves to Thursday. Anything blocking? @humans please shout now."},
    )
    as_(
        "bob",
        "/api/rooms/ops/say",
        {"text": "Rollback plan is in the runbook; the canary stays at 5% until Wednesday."},
    )
    b = world.broker

    def seed() -> None:
        store, svc = b.state.store, b.state.service
        room = store.get_room("#build")
        for name, harness in (("claude-1", "claude"), ("codex-1", "codex")):
            p = store.upsert_participant(harness, f"{harness}:{name}", host="")
            m = store.create_membership(room.id, p.id, name)
            svc._post(
                room,
                sender_name=name,
                sender_kind="agent",
                sender_harness=harness,
                sender_membership_id=m.id,
                via="mcp",
                kind="join",
                text="joined (mcp-only)",
            )
        infra = store.get_room("#infra")
        if hasattr(svc, "agent_joined"):  # what an agent's join does since #843 (§63)
            svc.agent_joined(infra, 0, "claude-2")
        ops = store.get_room("#ops")
        call = store.insert_meeting(ops.id, started_by="bob", platform="zoom")
        store.set_meeting_live(call.id)
        svc.publish_settings(ops.id)
        svc.rooms_changed()

    b.on_loop(seed)
    base = {"timezone_id": "UTC", "locale": "en-US"}
    themes = (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    )

    def page_for(ctx_args: dict[str, Any]) -> Any:
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        ctx.add_cookies([{"name": "switchboard_session", "value": cookies["alice"], "url": origin}])
        page = ctx.new_page()
        page.goto(origin + "/#build")
        connected(page)
        expect(page.locator("#room-title")).to_have_text("build")
        return page

    def drawer(page: Any, open_: bool) -> None:
        if not page.locator("#rooms-toggle").is_visible():
            return
        if open_ != bool(page.locator("#app.nav-open").count()):
            page.click("#rooms-toggle")

    def wide_ok(page: Any) -> None:
        assert page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth && document.body.scrollWidth <= window.innerWidth"
        )

    def still(page: Any) -> None:
        page.mouse.move(0, 0)
        page.evaluate("document.activeElement && document.activeElement.blur()")

    for theme, ctx_args in themes:
        phone = theme.startswith("phone")
        page = page_for(ctx_args)
        try:
            drawer(page, True)
            still(page)
            shot(page, out, f"room-members-sidebar-{theme}.png")
            other = page.locator("#other-rooms")
            if other.count():
                other.click()
                page.locator('#tabs .room[data-room="#ops"]').click()
            else:
                page.locator('#tabs .room[data-room="#ops"]').click()
            drawer(page, False)
            if phone:
                wide_ok(page)
            still(page)
            shot(page, out, f"room-members-preview-{theme}.png")
            drawer(page, True)
            page.locator('#tabs .room[data-room="#build"]').click()
            drawer(page, False)
            # the room's menu holds Leave; on a phone it is the More sheet's Leave row (#995)
            leave = page.locator('#more-list [data-more="leave"]' if phone else "#room-menu-leave")
            if phone or page.locator("#room-menu-btn").is_visible():
                page.click("#room-more" if phone else "#room-menu-btn")
                leave.click()
                expect(page.locator("#app-dialog")).to_be_visible()
                still(page)
                shot(page, out, f"room-members-leave-{theme}.png")
                page.click("#app-dialog-cancel")
            if phone:
                page.click("#buddy-toggle")
                expect(page.locator("#app")).to_have_class(re.compile(r"\bsheet-open\b"))
                wide_ok(page)
            expect(page.locator("#room-people .person-row").first).to_be_visible()
            still(page)
            shot(page, out, f"room-members-people-{theme}.png")
        finally:
            page.context.close()
    # the guide's picture (docs/guide/rooms.md): a room alice is not in, read, with Other rooms open
    page = page_for(
        {"viewport": {"width": 1200, "height": 760}, "device_scale_factor": 1.5, "color_scheme": "light"}
    )
    try:
        if page.locator("#other-rooms").count():
            page.click("#other-rooms")
        page.locator('#tabs .room[data-room="#ops"]').click()
        still(page)
        shot(page, out, "guide-rooms-light.png")
    finally:
        page.context.close()


def shoot_room_filters(browser: Any, out: Path, world: Any) -> None:
    """#914 (DESIGN.md §64): a busy room, #release, where two agents talk among themselves and now and then
    address alice. ``room-filters-all-*`` is the room as it opens (All); ``room-filters-mentions-*`` the same
    room with Mentions chosen: only what is addressed to her. Light, dark and the phone, which must not scroll
    sideways; ``guide-room-filters-light`` is the guide's picture. Run on a branch without #914, the same
    setup makes the "before" pictures (``room-filters-all-*``: no row) and no Mentions ones."""
    from playwright.sync_api import expect

    room = "#release"
    world.create_room(room)
    names = ("claude-1", "codex-1")
    world.add_agents(room, names)
    lines = [
        ("claude-1", "Starting on the changelog for 2.4: I'll group it by area."),
        ("codex-1", "@claude-1 the migration notes are in docs/UPGRADING.md if you need them."),
        ("claude-1", "@alice should the 2.4 notes call out the new schema step, or keep it to Upgrading?"),
        ("codex-1", "Running the full suite on the release branch now."),
        ("claude-1", "@codex-1 thanks, I'll link them from the Upgrading section."),
        ("codex-1", "Suite is green: 3,412 passed. The image build is next."),
        ("codex-1", "@humans the release branch is ready for a last look before tagging."),
        ("claude-1", "Changelog drafted; two entries still need a sentence on what a person sees."),
        ("codex-1", "Image built and scanned: no new findings."),
        ("claude-1", "@alice the draft is up: can you check the wording of the two Fixed entries?"),
        ("codex-1", "@claude-1 one typo in the second Fixed entry: 'recieve'."),
        ("claude-1", "Fixed the typo; waiting on the last review."),
    ]
    for name, text in lines:
        world.agent_call(room, name, "say", text=text)
    for name in names:  # after the posts: a scripted agent makes no more calls once its harness is rewritten
        world.set_member_harness(room, name, name.split("-")[0])
    world.set_approval_modes(room, {name: "prompting" for name in names})
    base = {"timezone_id": "UTC", "locale": "en-US"}

    def open_room(ctx_args: dict[str, Any]) -> Any:
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        page = ctx.new_page()
        sign_in(page, world.broker)
        tab = page.locator(f'#tabs .room[data-room="{room}"]')
        if not tab.is_visible():
            page.click("#rooms-toggle")  # a phone keeps its rooms in a drawer
        tab.click()
        expect(page.locator("#room-title")).to_have_text("release")
        if page.locator("#app.nav-open").count():
            page.keyboard.press("Escape")
        expect(page.locator("#log .line.k-chat")).to_have_count(len(lines))
        return page

    def still(page: Any) -> None:
        page.mouse.move(0, 0)
        page.evaluate("document.activeElement && document.activeElement.blur()")

    def mentions(page: Any) -> bool:
        """Choose Mentions, if this page has the row; False on a branch without it."""
        if not page.locator("#room-filters").count():
            return False
        page.locator('#room-filters .room-filter[data-show="mentions"]').click()
        expect(page.locator("#room-filter-note")).to_have_text("3 messages addressed to you")
        expect(page.locator("#log .line.k-chat")).to_have_count(3)
        return True

    for theme, ctx_args in (
        ("light", {**DESKTOP, "color_scheme": "light"}),
        ("dark", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", {**PHONE, "color_scheme": "light"}),
    ):
        page = open_room(ctx_args)
        try:
            still(page)
            shot(page, out, f"room-filters-all-{theme}.png")
            if mentions(page):
                if theme.startswith("phone"):
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                still(page)
                shot(page, out, f"room-filters-mentions-{theme}.png")
        finally:
            page.context.close()
    # the guide's picture (docs/guide/rooms.md): the room with Mentions chosen
    page = open_room(
        {"viewport": {"width": 1200, "height": 760}, "device_scale_factor": 1.5, "color_scheme": "light"}
    )
    try:
        if mentions(page):
            still(page)
            shot(page, out, "guide-room-filters-light.png")
    finally:
        page.context.close()


# Stand-ins for shoot_talk: a tone for the microphone, a voice that says one thing and doesn't stop, and a worker
# that hears the same sentence every time (the real one needs its 44 MB model).
TALK_STANDINS = """
if (navigator.mediaDevices) navigator.mediaDevices.getUserMedia = async function () {
  const ctx = new AudioContext(), tone = ctx.createOscillator(), out = ctx.createMediaStreamDestination();
  tone.connect(out); tone.start();
  return out.stream;
};
window.SpeechSynthesisUtterance = function (text) { this.text = text; };
Object.defineProperty(window, 'speechSynthesis', { value: { speaking: true, pending: false,
  getVoices: function () { return []; }, cancel: function () {},
  speak: function (u) { if (!u.text) setTimeout(function () { if (u.onend) u.onend(); }, 0); } } });
"""
TALK_WORKER = """self.onmessage = function (ev) {
  self.postMessage({ id: ev.data.id, ok: true, text: 'Claude, how did the tests go on the payments branch?' });
};"""


def shoot_talk(browser: Any, out: Path, world: Any) -> None:
    """#1259 (DESIGN.md §65): Talk in rooms of their own: the microphone on, the words in the box, the
    reply read aloud, and the setting. ``guide-talk-light`` is the guide's picture."""
    from playwright.sync_api import expect

    for room in ("#payments", "#checkout"):  # the guide's, which stays short, and the others'
        world.create_room(room)
        world.add_agents(room, ("claude-1",))
        world.say(room[1:], "@claude-1 run the tests on the `payments` branch, please.")
        world.agent_call(room, "claude-1", "say", text="On it. I'll post the result here.")
    world.set_member_harness("#payments", "claude-1", "claude")  # and it makes no more calls
    world.set_approval_modes("#payments", {"claude-1": "prompting"})
    base = {"timezone_id": "UTC", "locale": "en-US"}
    guide = {"viewport": {"width": 1100, "height": 560}, "device_scale_factor": 1.5, "color_scheme": "light"}
    for theme, room, ctx_args in (
        ("guide", "#payments", guide),
        ("light", "#checkout", {**DESKTOP, "color_scheme": "light"}),
        ("dark", "#checkout", {**DESKTOP, "color_scheme": "dark"}),
        ("phone-light", "#checkout", {**PHONE, "color_scheme": "light"}),
    ):
        ctx = browser.new_context(**base, **ctx_args)
        ctx.set_default_timeout(WAIT_MS)
        ctx.add_init_script(TALK_STANDINS)
        ctx.route(
            "**/speech/worker.js", lambda route: route.fulfill(response=route.fetch(), body=TALK_WORKER)
        )
        page = ctx.new_page()
        try:
            sign_in(page, world.broker)
            tab = page.locator(f'#tabs .room[data-room="{room}"]')
            if not tab.is_visible():
                page.click("#rooms-toggle")
            tab.click()
            expect(page.locator("#room-title")).to_have_text(room[1:])
            page.click("#talk-btn")
            expect(page.locator("#talk-clock")).to_have_text("0:03")
            if theme == "guide":
                shot(page, out, "guide-talk-light.png")
                continue
            shot(page, out, f"talk-listening-{theme}.png")
            page.click("#talk-btn")
            expect(page.locator("#input")).to_have_value(
                "Claude, how did the tests go on the payments branch?"
            )
            shot(page, out, f"talk-words-{theme}.png")
            page.click("#send")
            expect(page.locator("#input")).to_have_value("")
            world.agent_call(
                room, "claude-1", "say", text="All 214 pass. The slowest is the refund test, at 3 s."
            )
            expect(page.locator("#talk-words")).to_have_text("Reading the reply aloud")
            shot(page, out, f"talk-reading-{theme}.png")
            page.click("#talk-stop")
            if "phone" in theme:
                page.click("#rooms-toggle")
            page.click("#me-settings")
            page.click("#settings-row-appearance" if "phone" in theme else "#settings-tab-appearance")
            page.locator("#settings-aloud-on").scroll_into_view_if_needed()
            shot(page, out, f"talk-settings-{theme}.png")
        finally:
            ctx.close()


ONLY: dict[str, Any] = {
    "cloud_status": shoot_cloud_status,
    "approval_who": shoot_approval_who,
    "cloud_avatar": shoot_cloud_avatar,
    "agents": shoot_agents,
    "redact": shoot_redact,
    "backups": shoot_backups,
    "home": shoot_home,
    "usage": shoot_usage,
    "long_outage": lambda browser, out, world: shoot_offline(browser, out, world, long_outage=True),
    "link_card": shoot_link_card,
    "review_guide": shoot_review_guide,
    "past_boards": shoot_past_boards,
    "review_edit": shoot_review_edit,
    "report_conflict": shoot_report_conflict,
    "review_abstain": shoot_review_abstain,
    "quiet": shoot_quiet,
    "claim_board": shoot_claim_board,
    "not_connected": shoot_not_connected,
    "grok": shoot_grok,
    "notifications": shoot_notifications,
    "webhook": shoot_webhook,
    "real_names": shoot_real_names,
    "admin_names": shoot_admin_names,
    "admins": shoot_admins,
    "meeting": shoot_meeting_guide,
    "listen": shoot_listen,
    "voices": shoot_voices,
    "call_card": shoot_call_card,
    "speaking_now": shoot_speaking_now,
    "room_calls": shoot_room_calls,
    "board_paint": shoot_board_paint,
    "header_chips": shoot_header_chips,
    "wake_chips": shoot_wake_chips,
    "wake_settings": shoot_wake_settings,
    "coordinator": shoot_coordinator,
    "ready_line": shoot_ready_line,
    "phone_chips": shoot_phone_chips,
    "play_fit": shoot_play_fit,
    "attachments": shoot_attachments_guide,
    "room_members": shoot_room_members,
    "header_commit": shoot_header_commit,
    "room_filters": shoot_room_filters,
    "talk": shoot_talk,
    "connector": shoot_connector,
    "routine_wake": shoot_routine_wake,
}

# A full run, in order: each shot with the worlds it is given. "world" is the seeded desktop world (UIWorld);
# every other name is a hosted broker of its own (HostedWorld). Within the desktop world the order matters: a
# shot that makes a room of its own comes after the shots whose sidebar it would otherwise show up in.
FULL_RUN: list[tuple[tuple[str, ...], Any]] = [
    (("world",), shoot),
    (("world",), shoot_board),
    (("world",), shoot_review_card),
    (("world",), shoot_review_abstain),
    (("world",), shoot_contest_flow),
    (("world",), shoot_board_tabs),
    (("world",), shoot_outdated_board),
    (("world",), shoot_icon_theme),
    (("world",), shoot_gitlab_lines),
    (("world",), shoot_claims),
    (("world",), shoot_proof_board),
    (("world",), shoot_handoff_board),
    (("world",), shoot_mentions),
    (("world",), shoot_mention_highlight),
    (("world",), shoot_broadcast_popover),
    (("world",), shoot_broadcast_mention),
    (("world",), shoot_humans_popover),
    (("world",), shoot_humans_mention),
    (("world",), shoot_claude_avatar),
    (("world",), shoot_offline),
    # its two rooms' unread backlog would otherwise show up (unread is recomputed per page load) in
    # shoot_offline's sidebar too
    (("world",), shoot_room_badges),
    (("world",), shoot_focus_mode),
    (("world",), shoot_wake_settings),
    (("world",), shoot_room_rename),
    (("world",), shoot_settings_tabs),
    (("world",), shoot_agent_icons),
    (("world",), shoot_settings_agents),
    (("world",), shoot_connect_codex),
    (("world",), shoot_connect_opencode),
    (("world", "consent"), shoot_oauth_consent),  # an admin whose check has run out (#386)
    (("world",), shoot_confirmed_check),  # rooms of its own, so after the others
    (("world",), shoot_approval),
    (("world",), shoot_opencode_avatar),  # a room of its own, so after the others
    (("world",), shoot_opencode_upload),  # in that room, so right after
    (("world",), shoot_link_card),  # a room of its own, after the others
    (("world",), shoot_quiet),  # quiets a #build agent for a moment
    (("world",), shoot_claim_board),  # a room of its own, after that
    (("world",), shoot_not_connected),  # a room of its own too
    (("world",), shoot_notifications),  # Settings only
    (("hosted",), shoot_hosted),
    (("weak",), shoot_common_password),
    (("people",), shoot_mention_people),  # alice, bob and carol, for mentioning a person (#418)
    (("names",), shoot_real_names),  # alice and bob, shown by their real names (#563)
    (("admin_names",), shoot_admin_names),  # the admin sets a person's names from their card (#566)
    (("admins",), shoot_admins),  # an Owner badge, an Admin badge and Make admin (#569)
    (("backups",), shoot_backups),  # background admin backup (#688)
    (("owners",), shoot_agent_owner),  # alice, bob and an agent each, for whose an agent is (#496)
]

# CI's screenshots job runs a full run as two halves side by side (`--part 1/2`, `--part 2/2`), each in worlds
# of its own, so the job takes about half as long (#1118). The second half starts at this shot, where the
# halves take about the same time: 88 and 86 seconds side by side on one machine, where a full run took 163.
# Its desktop world is a fresh one: a shot in it shows a sidebar without the rooms the first half's shots
# made, so the docs' pictures come from a full run.
SECOND_HALF = shoot_settings_tabs
PARTS = ("1/2", "2/2")


def shots_for(part: str | None) -> list[tuple[tuple[str, ...], Any]]:
    """The shots of a full run (``part`` None), or of one half of it, in the full run's order."""
    if part is None:
        return list(FULL_RUN)
    if part not in PARTS:
        raise ValueError(f"--part is one of {', '.join(PARTS)}, not {part!r}")
    cut = next(i for i, (_, fn) in enumerate(FULL_RUN) if fn is SECOND_HALF)
    return FULL_RUN[:cut] if part == PARTS[0] else FULL_RUN[cut:]


def worlds_for(shots: list[tuple[tuple[str, ...], Any]]) -> list[str]:
    """The worlds these shots are given, each once, in the order they are first needed: a half starts only
    its own."""
    return list(dict.fromkeys(name for needs, _ in shots for name in needs))


# -------------------------------------------------------------------- main
def traced(browser: Any, args: argparse.Namespace) -> Any:
    """``--traces DIR``: the browser, with a Playwright trace kept of each shot that fails (``shot_traces.py``,
    #1001). CI's ``screenshots`` job passes it, so a shot that hangs there leaves the page in its artifact."""
    if not args.traces:
        return browser
    from shot_traces import TracedBrowser  # beside this file, on the path when it runs as a script

    return TracedBrowser(browser, Path(args.traces).resolve())


def run_only(args: argparse.Namespace, pw: Any, name: str) -> None:
    """``--only NAME``: one browser and one set of pictures from ``ONLY``. ``real_names``,
    ``admin_names``, ``admins``, ``backups`` and ``room_members`` start a hosted broker; the others start the
    seeded desktop world."""
    from ui_world import HostedWorld, UIWorld

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    hosted = name in ("real_names", "admin_names", "admins", "backups", "room_members")
    world = HostedWorld(keep=args.keep) if hosted else UIWorld(keep=args.keep)
    try:
        world.start()
        env = {**os.environ, "TZ": "UTC", "HOME": REAL_HOME or os.environ["HOME"]}
        browser = traced(pw.chromium.launch(executable_path=args.chrome or None, env=env), args)
        try:
            ONLY[name](browser, out, world)
        finally:
            browser.close()
    finally:
        world.stop()
        if args.keep:
            extra = "" if hosted else f" {world.home2}"
            print(f"kept: {world.home}{extra}", file=sys.stderr)


def run(args: argparse.Namespace, pw: Any) -> None:
    from ui_world import HostedWorld, UIWorld

    if args.only:
        run_only(args, pw, args.only)
        return
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    shots = shots_for(args.part)
    worlds = {
        n: UIWorld(keep=args.keep) if n == "world" else HostedWorld(keep=args.keep) for n in worlds_for(shots)
    }
    try:
        for w in worlds.values():
            w.start()
        env = {**os.environ, "TZ": "UTC", "HOME": REAL_HOME or os.environ["HOME"]}
        browser = traced(pw.chromium.launch(executable_path=args.chrome or None, env=env), args)
        try:
            for needs, fn in shots:
                fn(browser, out, *(worlds[n] for n in needs))
        finally:
            browser.close()
    finally:
        for w in reversed(worlds.values()):
            w.stop()
        if args.keep:
            homes = [f"{w.home} {w.home2}" if n == "world" else str(w.home) for n, w in worlds.items()]
            print(f"kept: {' '.join(homes)}", file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--out", default=str(OUT), help="output directory (default docs/media/ui)")
    ap.add_argument(
        "--chrome", help="a Chrome or Chromium binary to use instead of Playwright's own Chromium"
    )
    ap.add_argument("--keep", action="store_true", help="keep the temp homes")
    ap.add_argument("--only", choices=sorted(ONLY), help="shoot only this set of pictures, not all of them")
    ap.add_argument(
        "--traces", help="keep a Playwright trace of each shot that fails, in this directory (#1001)"
    )
    ap.add_argument(
        "--part",
        choices=PARTS,
        help="shoot one half of a full run, in worlds of its own (CI runs both side by side, #1118)",
    )
    args = ap.parse_args()
    if args.only and args.part:
        ap.error("--only and --part: one or the other")
    from playwright.sync_api import sync_playwright

    # Playwright's driver starts before HOME moves: it finds its downloaded browsers under the
    # real HOME's cache (unless PLAYWRIGHT_BROWSERS_PATH says otherwise)
    pw = sync_playwright().start()
    fake_home = isolate()
    try:
        run(args, pw)
    finally:
        pw.stop()
        shutil.rmtree(fake_home, ignore_errors=True)


if __name__ == "__main__":
    main()
