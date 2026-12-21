"""People on a hosted broker in a real browser (issue #61, DESIGN.md §32): the admin's first
sign-in with the one-time password from the log, the Choose how you'll sign in page, the
People sheet (Add someone, the invite to send, Done), a teammate's first sign-in and their own
password, and Confirm it's you before the admin adds someone once their check ran out. Marker
``e2e``, opt-in; the ``UI`` fixture class of tests/e2e/test_web_ui.py watches every page for
console errors, page errors and CSP violations.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import InProcBroker, make_tmp_home, sanitize_env
from playwright.sync_api import Browser, Page, expect
from test_web_ui import PHASE_REPORTS, UI, open_settings
from ui_world import next_frames, wait_js

from switchboard.broker.auth import WebOrigin

pytestmark = pytest.mark.e2e

ADMIN_PW = "correct horse battery"
BOB_PW = "bob's own secret 1"


@pytest.fixture(scope="module")
def hosted(playwright: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[InProcBroker]:
    """A hosted broker nobody has set up yet, with one room."""
    with pytest.MonkeyPatch.context() as mp:
        sanitize_env(mp, tmp_path_factory)
        home = make_tmp_home()
        b = InProcBroker(home, web_origin=lambda port: WebOrigin.parse(f"http://sb.localhost:{port}")).start()
        b.on_loop(lambda: b.state.service.create_room("#build"))
        try:
            yield b
        finally:
            b.stop()
            shutil.rmtree(home, ignore_errors=True)


@pytest.fixture
def ui(browser: Browser, hosted: InProcBroker, request: pytest.FixtureRequest) -> Iterator[UI]:
    u = UI(browser, None)  # type: ignore[arg-type]  # no seeded world: the pages are opened by hand
    shutil.rmtree(u.artifacts_dir(request.node.nodeid), ignore_errors=True)
    yield u
    reports = request.node.stash.get(PHASE_REPORTS, {})
    failed = any(r.failed for r in reports.values()) or bool(u.problems)
    u.finish(failed, request.node.nodeid)
    if u.problems:
        pytest.fail("the browser reported problems:\n  " + "\n  ".join(u.problems), pytrace=False)


def sign_in(page: Page, name: str, password: str) -> None:
    page.fill("#signin-name", name)
    page.fill("#signin-password", password)
    page.click("#password-btn")


def choose(page: Page, password: str, email: str | None = None) -> None:
    """Choose how you'll sign in: who the admin is first when an email is given (setup asks for
    their first and last name and their email, #192)."""
    expect(page.locator("#step-choose")).to_be_visible()
    if email is not None:
        page.fill("#setup-first", "Alice")
        page.fill("#setup-last", "Liddell")
        page.fill("#setup-email", email)
    page.fill("#new-password", password)
    page.fill("#new-password-2", password)
    page.click("#password-btn")
    expect(page.locator("#st-conn")).to_have_text("Connected")


def test_the_admin_sets_up_adds_bob_and_bob_joins(ui: UI, hosted: InProcBroker) -> None:
    origin = hosted.state.web_origin.origin
    one_time = hosted.paths.test_claim_link.read_text().strip().split("#t=", 1)[1]
    ctx = ui.context()
    ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=origin)
    page = ctx.new_page()

    # not set up yet: the note about the log, the name already "admin", no passkey button yet
    page.goto(origin + "/")
    expect(page.locator("#login-first")).to_be_visible()
    expect(page.locator("#signin-name")).to_have_value("admin")
    expect(page.locator("#passkey-btn")).to_be_hidden()
    expect(page.locator("#sso-btn")).to_be_disabled()
    expect(page.locator("#sso-soon")).to_have_text("Coming soon")
    sign_in(page, "admin", one_time.lower())  # as typed: any case
    expect(page.locator("#choose-lead")).to_contain_text(
        "You’re the admin of this switchboard, signed in as alice"
    )
    # #192: setup asks who the admin is first, their name and the email they sign in with
    expect(page.locator("#setup-first")).to_be_focused()
    page.fill("#setup-first", "Alice")
    page.fill("#setup-last", "Liddell")
    page.fill("#setup-email", "Alice@Example.com")
    expect(page.locator("#setup-user")).to_have_value("Alice@Example.com")  # what a password manager saves
    # two different passwords: said here, nothing sent
    page.fill("#new-password", ADMIN_PW)
    page.fill("#new-password-2", ADMIN_PW + "!")
    page.click("#password-btn")
    expect(page.locator("#setup-error")).to_have_text("The two passwords are not the same.")
    choose(page, ADMIN_PW)
    assert hosted.state.claim is None and hosted.state.store.owner_password_hash() is not None
    assert hosted.state.store.owner_email() == "alice@example.com"
    assert hosted.state.store.owner_names() == ("Alice", "Liddell")
    expect(page.locator("#buddy-me .m-name")).to_have_text("Alice Liddell")
    expect(page.locator("#buddy-me .m-full")).to_have_text("@alice")

    # the admin section: Add someone (their names and email; the username follows the email),
    # then the invite to send, once
    expect(page.locator("#admin-section")).to_be_visible()
    page.click("#open-people")
    expect(page.locator("#people-panel")).to_be_visible()
    expect(page.locator("#person-first")).to_be_focused()
    page.fill("#person-first", "Bob")
    page.fill("#person-last", "Builder")
    page.fill("#person-email", "bob@example.com")
    expect(page.locator("#person-name")).to_have_value("bob")
    page.click("#person-add")  # fresh from the sign-in: no check asked
    expect(page.locator("#copy-invite")).to_be_focused()
    invite = page.locator("#invite-text").inner_text()
    assert invite.startswith(
        f"Hi Bob, you're invited to switchboard: {origin}\nSign in with bob@example.com and the"
        " one-time password "
    )
    bob_otp = invite.split("one-time password ", 1)[1].split(" ", 1)[0]
    # Hold Copy's fade timer: its callback re-renders People. Releasing it after selecting an
    # email must not replace the focused input and turn a replacement into an append.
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
    assert page.evaluate("navigator.clipboard.readText()") == invite
    page.click("#invite-done")
    expect(page.locator("#invite-text")).to_have_count(0)
    expect(page.locator(".person-card")).to_have_count(2)
    bob_card = page.locator(".person-card").nth(1)
    expect(bob_card).to_contain_text("hasn't signed in yet: one-time password")
    expect(bob_card.locator(".card-name")).to_have_text("Bob Builder")
    expect(bob_card.locator(".person-handle")).to_have_text("@bob")
    expect(page.locator(".person-card").nth(0).locator(".card-name")).to_have_text("Alice Liddell")
    expect(page.locator(".person-card").nth(0)).not_to_contain_text("no email yet")

    # bob, in another browser: the three ways in, his one-time password, then his own
    bob_ctx = ui.context()
    bob = bob_ctx.new_page()
    bob.goto(origin + "/")
    expect(bob.locator("#login-first")).to_be_hidden()
    expect(bob.locator("#passkey-btn")).to_be_visible()
    sign_in(bob, "bob@example.com", "WRONG-PASS-WORD-0000")
    expect(bob.locator("#login-error")).to_have_text(
        "wrong email or password (no email set for you yet? ask the admin to set one)"
    )
    bob.wait_for_timeout(300)
    assert ui.problems and all("403" in p and "/api/signin/password" in p for p in ui.problems), ui.problems
    ui.problems.clear()
    sign_in(bob, "bob@example.com", bob_otp)
    expect(bob.locator("#choose-lead")).to_contain_text("Hi Bob. Your one-time password worked.")
    choose(bob, BOB_PW)
    expect(bob.locator("#me-name")).to_have_text("Bob Builder")  # the footer, @bob on hover (#563)
    expect(bob.locator("#me-name")).to_have_attribute("title", "@bob")
    expect(bob.locator("#buddy-me .m-name")).to_have_text("Bob Builder")
    expect(bob.locator("#buddy-me .m-full")).to_have_text("@bob")
    expect(bob.locator("#admin-section")).to_be_hidden()  # the admin section is the admin's
    open_settings(bob, "agents")  # everyone makes agent tokens for their own devices
    expect(bob.locator("#agent-token-make")).to_be_visible()
    bob.keyboard.press("Escape")
    expect(bob.locator("#app-dialog")).to_be_hidden()
    # the dialog's close handler runs in a task of its own after it hides, and gives focus back to
    # Settings: wait for it, or it can land between his typing and his Enter, which then opens Settings
    expect(bob.locator("#app-dialog")).to_have_attribute("data-kind", "")
    expect(bob.locator("#me-settings")).to_be_focused()

    # bob posts as himself; the admin's page shows it under his name. Both pages open on Home (#626): each
    # opens the room first
    bob.locator('#tabs .room[data-room="#build"]').click()
    page.locator('#tabs .room[data-room="#build"]').click()
    # bob is in no room yet: #build is under Other rooms, read with a Join bar (§63); he joins it
    expect(bob.locator("#preview-join")).to_be_focused()
    bob.keyboard.press("Enter")
    expect(bob.locator("#input")).to_be_focused()
    bob.fill("#input", "hello from bob")
    bob.keyboard.press("Enter")
    expect(page.locator("#log .line.k-chat").last).to_contain_text("hello from bob")
    expect(page.locator("#log .line.k-chat").last).to_contain_text("bob")
    # his own page shows his real name, and the hover is his username
    expect(bob.locator("#log .line.k-chat").last.locator(".nick-human")).to_have_text("Bob Builder")
    expect(bob.locator("#log .line.k-chat").last.locator(".nick-human")).to_have_attribute("title", "@bob")

    # the admin's check ran out: adding someone asks for the password first
    hosted.on_loop(lambda: hosted.state.passkey_checks.clear())
    page.fill("#person-first", "Carol")
    page.fill("#person-last", "Ng")
    page.fill("#person-email", "carol@example.com")
    page.click("#person-add")
    expect(page.locator("#confirm-dialog")).to_be_visible()
    expect(page.locator("#confirm-password")).to_be_focused()
    page.fill("#confirm-password", "not it at all")
    page.click("#confirm-ok")
    expect(page.locator("#confirm-error")).to_have_text("wrong password")
    page.wait_for_timeout(300)
    assert all("403" in p and "/api/signin/check" in p for p in ui.problems), ui.problems
    ui.problems.clear()
    page.fill("#confirm-password", ADMIN_PW)
    page.click("#confirm-ok")
    expect(page.locator("#confirm-dialog")).to_be_hidden()
    expect(page.locator("#invite-text")).to_contain_text("Sign in with carol@example.com and")

    # #192: the admin changes bob's email on his card; from then on the new one signs him in,
    # and neither his old email nor his name does. What's typed outlives a render: Done
    # re-renders the sheet without carol's invite. (Done, not the copy button: its render
    # comes from the click itself, where "Copied" and its fade wait on the clipboard and a timer)
    expect(bob_card.locator(".email-row label")).to_have_text("Email")
    email_input = bob_card.locator('input[type="email"]')
    email_input.click()
    email_input.press("ControlOrMeta+A")
    page.evaluate("() => window.releaseCopy()")
    page.keyboard.insert_text("Robert@Example.com")
    page.click("#invite-done")
    expect(page.locator("#invite-text")).to_have_count(0)
    expect(bob_card.locator('input[type="email"]')).to_have_value("Robert@Example.com")
    bob_card.locator(".email-row button").click()
    expect(bob_card.locator(".email-result")).to_have_text("Saved")
    expect(bob_card).not_to_contain_text("no email yet")
    # Enter saves from the field itself, which keeps focus: the answer shows at once, though
    # background redraws wait while a field is being edited (#256)
    email_input.fill("not an email")
    email_input.press("Enter")
    expect(bob_card.locator(".email-result")).to_have_class(re.compile(r"\bbad\b"))
    expect(bob_card.locator('input[type="email"]')).to_be_focused()
    # the browser logs the refused save's 400; nothing else is expected here
    assert all("400" in p and "/email" in p for p in ui.problems), ui.problems
    ui.problems.clear()
    email_input.fill("Robert@Example.com")
    again = ui.context().new_page()
    again.goto(origin + "/")
    expect(again.locator('label[for="signin-name"]')).to_have_text("Email")
    hint = "No email set for you yet? Ask the admin to set one. The admin can sign in as admin."
    expect(again.locator("#signin-name-hint")).to_have_text(hint)
    for old in ("bob", "bob@example.com"):
        sign_in(again, old, BOB_PW)
        expect(again.locator("#login-error")).to_have_text(
            "wrong email or password (no email set for you yet? ask the admin to set one)"
        )
        again.wait_for_timeout(300)
        assert all("403" in p and "/api/signin/password" in p for p in ui.problems), ui.problems
        ui.problems.clear()
    sign_in(again, "robert@example.com", BOB_PW)
    expect(again.locator("#me-name")).to_have_attribute("title", "@bob")  # signed in, as bob
    open_settings(again, "security")
    expect(again.locator("#app-dialog")).to_contain_text(
        "You sign in with your email, robert@example.com, and this password."
    )
    expect(again.locator('#password-form input[name="username"]')).to_have_value("robert@example.com")


@pytest.fixture
def capped(playwright: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[InProcBroker]:
    """A hosted broker nobody has set up, whose host lets the workspace have two people (#1099)."""
    with pytest.MonkeyPatch.context() as mp:
        sanitize_env(mp, tmp_path_factory)
        home = make_tmp_home()
        b = InProcBroker(
            home,
            web_origin=lambda port: WebOrigin.parse(f"http://sb.localhost:{port}"),
            app_kw={"people_cap": lambda: 2},
        ).start()
        try:
            yield b
        finally:
            b.stop()
            shutil.rmtree(home, ignore_errors=True)


def test_the_people_page_says_the_workspace_is_full_and_removing_someone_makes_room(
    ui: UI, capped: InProcBroker
) -> None:
    """With a cap of two (the admin and one more), the second Add shows the refusal where the admin
    tried, adds nobody, and works again once bob is removed. Without the cap the card would show an invite."""
    origin = capped.state.web_origin.origin
    page = ui.context().new_page()
    page.goto(origin + "/")
    one_time = capped.paths.test_claim_link.read_text().strip().split("#t=", 1)[1]
    sign_in(page, "admin", one_time)
    choose(page, ADMIN_PW, "alice@example.com")
    page.click("#open-people")

    def add_one(first: str) -> None:
        page.fill("#person-first", first)
        page.fill("#person-last", "Tester")
        page.fill("#person-email", f"{first.lower()}@example.com")
        page.click("#person-add")

    add_one("Bob")
    expect(page.locator("#invite-text")).to_be_visible()
    page.click("#invite-done")
    # the refused add's 409 is the page's one console error (the browser reports the failed request): wait for
    # that event, not for time to pass, then check it is the only problem
    with page.expect_console_message(lambda m: m.type == "error" and "409" in m.text):
        add_one("Carol")
    expect(page.locator("#people-result-add")).to_have_text("This workspace can have at most 2 people.")
    expect(page.locator(".person-card")).to_have_count(2)
    assert [p.name for p in capped.on_loop(lambda: capped.state.store.people())] == ["bob"]
    assert ui.problems and all("409" in p and "/api/people" in p for p in ui.problems), ui.problems
    ui.problems.clear()

    page.locator(".person-card").nth(1).get_by_role("button", name="Remove").click()
    expect(page.locator("#app-dialog")).to_contain_text("Remove bob?")
    page.click("#app-dialog .btn-danger, #app-dialog .danger")
    expect(page.locator(".person-card")).to_have_count(1)
    add_one("Carol")
    expect(page.locator("#invite-text")).to_contain_text("carol@example.com")


def invite_with_copy_held(ui: UI, capped: InProcBroker) -> Page:
    """The admin signed in with Bob's invite showing, Copy clicked and its fade timer held:
    `window.releaseCopy()` runs that timer's callback, a render that isn't the person's own."""
    origin = capped.state.web_origin.origin
    ctx = ui.context()
    ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=origin)
    page = ctx.new_page()
    page.goto(origin + "/")
    one_time = capped.paths.test_claim_link.read_text().strip().split("#t=", 1)[1]
    sign_in(page, "admin", one_time)
    choose(page, ADMIN_PW, "alice@example.com")
    page.click("#open-people")
    page.fill("#person-first", "Bob")
    page.fill("#person-last", "Builder")
    page.fill("#person-email", "bob@example.com")
    page.click("#person-add")
    expect(page.locator("#invite-text")).to_be_visible()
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
    return page


@pytest.mark.parametrize("key", [None, "Shift", "a"])
def test_a_click_on_a_people_button_survives_a_render_deferred_by_a_focused_input(
    ui: UI, capped: InProcBroker, key: str | None
) -> None:
    """A render waits while an email input has focus, and runs when the input blurs. Pressing a
    button blurs it, and a frame before the release the render swapped the button out, so the
    release landed on another element and Done never got its click (#1200). The press is held
    for one animation frame here, which is what a person's press always lasts; the invite must
    still go. With Shift pressed during the press, as a person holds it for a click, it must
    too, and with a letter: only Tab's keydown ends a press (#1201's review, F3)."""
    page = invite_with_copy_held(ui, capped)
    email_input = page.locator(".person-card").nth(1).locator('input[type="email"]')
    email_input.click()
    expect(email_input).to_be_focused()
    page.evaluate("() => window.releaseCopy()")  # a render is pending now
    # the mouse is not Playwright's click, which scrolls: bring Done into view, then take its middle
    x, y = wait_js(
        page,
        """() => {
          const b = document.getElementById('invite-done');
          b.scrollIntoView({ block: 'center' });
          const r = b.getBoundingClientRect();
          return [r.x + r.width / 2, r.y + r.height / 2];
        }""",
    )
    page.mouse.move(x, y)
    page.mouse.down()  # blurs the input
    if key:
        page.keyboard.down(key)
    next_frames(page, 1)
    page.mouse.up()
    if key:
        page.keyboard.up(key)
    expect(page.locator("#invite-text")).to_have_count(0)


def test_a_release_that_missed_the_page_does_not_hold_a_render_after_tab(
    ui: UI, capped: InProcBroker
) -> None:
    """A press whose release never reaches the page (an alert or a context menu during it)
    left the panel thinking a pointer was still down. The next blur from Tab then waited for
    some later press to end, and the held render (Copy's label going back) never ran (#1201's
    review). The keydown of Tab must end that stale press, so the render runs on the blur."""
    page = invite_with_copy_held(ui, capped)
    page.evaluate("() => document.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }))")
    email_input = page.locator(".person-card").nth(1).locator('input[type="email"]')
    email_input.focus()  # no pointer events: the press above is never released
    expect(email_input).to_be_focused()
    page.evaluate("() => window.releaseCopy()")  # held while the input has focus
    expect(page.locator("#copy-invite")).to_have_attribute("aria-label", "Copied")
    page.keyboard.press("Tab")
    expect(page.locator("#copy-invite")).to_have_attribute("aria-label", "Copy the invite")
