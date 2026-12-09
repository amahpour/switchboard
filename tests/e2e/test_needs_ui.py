"""The Needs view in a real browser (DESIGN.md §65): the header button and its count, a card for each agent
that needs the person (an ask with answers to click, an @mention to answer in words), answering both, the
agents that need nothing, an agent's drawer of its own messages, Escape, the review board turning the view
off, a phone and the dark theme. The seeded desktop broker (the person is alice) and scripted agents that ask
through ``/mcp``. Any console error, page error or CSP violation fails the test. Marker ``e2e``."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import PHASE_REPORTS, sanitize_env
from playwright.sync_api import Browser, Page, expect
from test_web_ui import PHONE, UI, no_horizontal_scroll, tap_more
from ui_world import UIWorld

pytestmark = pytest.mark.e2e

QUESTION = "Build and run the integration suite?\nIt needs a full checkout."
OPTIONS = ["Yes, run it", "Not yet"]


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
    if u.problems:
        pytest.fail("the browser reported problems:\n  " + "\n  ".join(u.problems), pytrace=False)


def needs_room(ui: UI, slug: str, **args: Any) -> tuple[Page, dict[str, int]]:
    """#needs-<slug> with three agents: asker asks with two answers, mentioner @mentions alice, quiet says
    something to nobody. Returns the open page (the room shown) and the message ids by agent."""
    world = ui.world
    room = f"#needs-{slug}"
    world.create_room(room)
    world.add_agents(room, ("asker", "mentioner", "quiet"))
    ids = {
        "asker": world.agent_ask(room, "asker", QUESTION, OPTIONS),
        "mentioner": world.agent_say(room, "mentioner", "@alice which checkout should I use?"),
        "quiet": world.agent_say(room, "quiet", "nothing unusual in the logs"),
    }
    return ui.open(f"needs-{slug}", **args), ids


def card(page: Page, agent: str) -> Any:
    return page.locator(f'#needs .needs-card[data-agent="{agent}"]')


def test_the_needs_view_shows_a_card_for_each_agent_that_needs_you(ui: UI) -> None:
    """The header counts the two agents that need alice and the button opens the view in place of the log: a
    card for asker (its question and its two answers) and for mentioner (a text box only), and quiet in the
    list of agents that need nothing. The button is pressed; pressing it again brings the log back. Fails if
    the log and the view show together, an agent is in the wrong place, or the count is wrong."""
    page, _ids = needs_room(ui, "cards", viewport={"width": 1440, "height": 900})
    expect(page.locator("#needs-count")).to_have_text("2")
    expect(page.locator("#needs-toggle")).to_have_attribute("aria-label", "Needs view, 2 agents need you")
    page.click("#needs-toggle")
    expect(page.locator("#needs-toggle")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#needs")).to_be_visible()
    expect(page.locator("#log")).to_be_hidden()
    expect(page.locator("#needs .needs-card")).to_have_count(2)
    expect(card(page, "asker").locator(".nc-body")).to_contain_text("Build and run the integration suite?")
    expect(card(page, "asker").locator(".nc-opt")).to_have_text(OPTIONS)
    expect(card(page, "mentioner").locator(".nc-opt")).to_have_count(0)
    expect(card(page, "mentioner").locator("textarea")).to_be_visible()
    expect(page.locator('#needs .needs-row[data-nkey="row|quiet"]')).to_be_visible()
    page.click("#needs-toggle")
    expect(page.locator("#log")).to_be_visible()
    expect(page.locator("#needs")).to_be_hidden()


def test_a_clicked_answer_and_a_typed_one_are_sent_and_the_cards_follow(ui: UI) -> None:
    """alice picks asker's first answer and sends it: the card says she answered, and the room holds her
    answer naming the option by number. She types an answer to mentioner and sends it: that card leaves the
    view. Fails if Send is live before anything is picked or typed, or a card stays after its answer."""
    page, ids = needs_room(ui, "answer", viewport={"width": 1440, "height": 900})
    page.click("#needs-toggle")
    asker = card(page, "asker")
    expect(asker.locator(".nc-send")).to_be_disabled()
    asker.locator(".nc-opt", has_text="Yes, run it").click()
    expect(asker.locator(".nc-opt", has_text="Yes, run it")).to_have_attribute("aria-pressed", "true")
    expect(asker.locator(".nc-note")).to_contain_text(
        "Wakes asker now; the others get it as they get each other’s messages."
    )
    asker.locator(".nc-send").click()
    expect(asker.locator(".nc-answered")).to_contain_text("You answered")
    mentioner = card(page, "mentioner")
    mentioner.locator("textarea").fill("the spare checkout, after asker is done")
    mentioner.locator(".nc-send").click()
    expect(card(page, "mentioner")).to_have_count(0)
    expect(page.locator("#needs-count")).to_be_hidden()

    def answers() -> list[tuple[str, int | None]]:
        store = ui.world.broker.state.store
        room = store.get_room("#needs-answer")
        return [(m.text, m.reply_to) for m in store.history(room.id) if m.sender_kind == "human"]

    got = ui.world.broker.on_loop(answers)
    assert ("@asker: option 1 of your ask.", ids["asker"]) in got, got
    assert ("@mentioner the spare checkout, after asker is done", ids["mentioner"]) in got, got


def test_the_keyboard_stays_in_the_view_on_the_pager_and_after_send(ui: UI) -> None:
    """With the keyboard: asker asked twice, so its card has a pager. Enter on Next shows the second ask and
    the keyboard moves to Previous, Next being at its end; Enter on Previous goes back and it moves to Next.
    Send on asker's first ask answers it, and the keyboard goes to asker's name on the card that is left; Send
    on mentioner's card, which then leaves the view, puts it on the card in its place. Fails if focus is
    dropped to the page after a rebuild."""
    world = ui.world
    room = "#needs-keys"
    world.create_room(room)
    world.add_agents(room, ("asker", "mentioner"))
    world.agent_ask(room, "asker", QUESTION, OPTIONS)
    world.agent_ask(room, "asker", "And the docs build too?", OPTIONS)
    world.agent_say(room, "mentioner", "@alice which checkout should I use?")
    page = ui.open("needs-keys", viewport={"width": 1440, "height": 900})
    page.click("#needs-toggle")
    asker = card(page, "asker")
    expect(asker.locator(".nc-pager")).to_contain_text("1 of 2")
    asker.locator(".nc-step:not(.back)").focus()
    page.keyboard.press("Enter")
    expect(asker.locator(".nc-pager")).to_contain_text("2 of 2")
    expect(asker.locator(".nc-step.back")).to_be_focused()
    page.keyboard.press("Enter")
    expect(asker.locator(".nc-pager")).to_contain_text("1 of 2")
    expect(asker.locator(".nc-step:not(.back)")).to_be_focused()
    asker.locator(".nc-opt", has_text="Not yet").click()
    asker.locator(".nc-send").focus()
    page.keyboard.press("Enter")
    expect(asker.locator(".nc-pager")).to_have_count(0)  # one open ask left
    expect(asker.locator(".nick")).to_be_focused()
    mentioner = card(page, "mentioner")
    mentioner.locator("textarea").fill("the spare checkout")
    mentioner.locator(".nc-send").focus()
    page.keyboard.press("Enter")
    expect(card(page, "mentioner")).to_have_count(0)
    expect(page.locator("#needs .needs-card .nick").first).to_be_focused()


def test_an_agents_drawer_lists_its_own_messages_and_escape_closes_it(ui: UI) -> None:
    """Clicking quiet in the list opens its drawer: quiet's own line, drawn as the log draws it, and none of
    the other agents'. Escape closes it and puts the keyboard back on quiet's row. Opening the review board's
    past boards turns the view off. Fails if the drawer shows another agent's words or Escape strands focus.
    """
    page, ids = needs_room(ui, "drawer", viewport={"width": 1440, "height": 900})
    page.click("#needs-toggle")
    page.locator('#needs .needs-row[data-nkey="row|quiet"]').click()
    drawer = page.locator("#needs .needs-drawer")
    expect(drawer).to_be_visible()
    expect(drawer.locator(".line")).to_have_count(1)
    expect(drawer.locator(".line")).to_have_attribute("data-id", str(ids["quiet"]))
    expect(drawer.locator(".line .nick")).to_have_text("quiet")
    page.keyboard.press("Escape")
    expect(drawer).to_have_count(0)
    expect(page.locator('#needs .needs-row[data-nkey="row|quiet"]')).to_be_focused()
    page.click("#past-boards-toggle")
    expect(page.locator("#needs")).to_be_hidden()
    expect(page.locator("#needs-toggle")).to_have_attribute("aria-pressed", "false")


def test_on_a_phone_needs_is_a_row_of_more_and_fits_the_width(ui: UI) -> None:
    """At phone width the Needs button lives in the More sheet as a switch: choosing it opens the view, which
    fits the width with no sideways scroll, and the sheet's row then reads checked. Fails if the row is
    missing, opens nothing, or the cards overflow the phone."""
    page, _ids = needs_room(ui, "phone", **PHONE)
    tap_more(page, "Needs")
    expect(page.locator("#needs")).to_be_visible()
    expect(page.locator("#needs .needs-card")).to_have_count(2)
    no_horizontal_scroll(page)
    page.click("#room-more")
    expect(page.locator('#more-sheet .more-item[data-more="needs-toggle"]')).to_have_attribute(
        "aria-checked", "true"
    )


def test_the_dark_theme_draws_the_view_and_each_agent_keeps_one_color(ui: UI) -> None:
    """In the dark theme the view draws with no console error, and an agent's tile color is the same on its
    card as in the log. Fails if a tint differs between two places that show the same agent."""
    page, _ids = needs_room(ui, "dark", color_scheme="dark", viewport={"width": 1440, "height": 900})
    log_tile = page.locator('#log .line[data-from="asker"] .avatar').first
    expect(log_tile).to_be_visible()
    color = log_tile.evaluate("e => getComputedStyle(e).backgroundColor")
    page.click("#needs-toggle")
    card_tile = card(page, "asker").locator(".avatar").first
    expect(card_tile).to_be_visible()
    assert card_tile.evaluate("e => getComputedStyle(e).backgroundColor") == color
