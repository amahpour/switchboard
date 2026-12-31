"""Talk on the real page (DESIGN.md §65, #1259): speak, check the words, send, hear the reply.

The microphone is a tone or silence from the page's own audio engine, so MediaRecorder and the decoding are
the browser's; ``speechSynthesis`` is a stand-in that writes down what it was given. The worker's script is a
stand-in too (the model is 44 MB, from the internet): it is served with the real one's response headers, so
the policy it runs under is the broker's. The real worker runs here as far as the model it can't get, and the
real model is ``tests/live/test_live_talk.py``. Marker ``e2e``.
"""

from __future__ import annotations

import secrets
import shutil
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from conftest import PHASE_REPORTS, sanitize_env
from playwright.sync_api import Browser, Page, Route, expect
from test_web_ui import PHONE, UI, open_room
from test_webhook_ui import HOLD_SETTINGS_ME
from ui_world import UIWorld, wait_js

from switchboard.broker.speech import UNREACHABLE, SpeechFiles

pytestmark = pytest.mark.e2e

# The microphone and the voice. __mics is every track handed out; __said is what the voice was given, and
# __how the audio session each line was given in; __tick is the last thing the page asked to be done every
# second.
STUB = """
window.__mics = []; window.__said = []; window.__how = []; window.__session = 'auto';
Object.defineProperty(navigator, 'audioSession', { value: { set type(t) { window.__session = t; } } });
(function (every) {
  window.setInterval = function (f, ms) { if (ms === 1000) window.__tick = f; return every(f, ms); };
})(window.setInterval);
 window.__loud = true; window.__refuse = '';
if (navigator.mediaDevices) navigator.mediaDevices.getUserMedia = async function () {
  if (window.__refuse) throw new DOMException('no', window.__refuse);
  const ctx = new AudioContext();
  const tone = ctx.createOscillator(); const gain = ctx.createGain();
  const out = ctx.createMediaStreamDestination();
  gain.gain.value = window.__loud ? 0.5 : 0;
  tone.connect(gain); gain.connect(out); tone.start();
  window.__mics.push(...out.stream.getTracks());
  return out.stream;
};
(function () {
  const line = []; let now = null;
  window.SpeechSynthesisUtterance = function (text) { this.text = text; };
  const go = function () {
    if (now || !line.length) return;
    now = line.shift();
    if (!now.text) window.__end();
  };
  window.__end = function () { const u = now; now = null; if (u && u.onend) u.onend(); go(); };
  Object.defineProperty(window, 'speechSynthesis', { value: {
    get speaking() { return !!now; }, get pending() { return line.length > 0; },
    getVoices: function () { return []; },
    speak: function (u) {
      window.__said.push(u.text); window.__how.push(window.__session); line.push(u); go();
    },
    cancel: function () { line.length = 0; now = null; window.__said.push('<stop>'); },
  } });
})();
"""

# The worker's stand-in: it needs WebAssembly, as the real one does, and says how long the sound was.
WORKER = """
self.onmessage = async function (ev) {
  const id = ev.data.id;
  await WebAssembly.instantiate(new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0]));
  const s = ev.data.sound;
  self.postMessage({ id: id, ok: true, text: s ? (s instanceof Float32Array && s.length > 1600
    ? ' Run the tests [MUSIC] please.' : 'wrong sound') : '' });
};
"""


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


def stand_in(route: Route) -> None:
    route.fulfill(response=route.fetch(), body=WORKER)  # the broker's headers, its CSP with them


def talking(ui: UI, *, worker: str = WORKER, **args: Any) -> tuple[Page, str]:
    """A page with a room of its own open, with scout and bench in it, and the stand-ins in place."""
    room = "talk-" + secrets.token_hex(3)
    ui.world.create_room(f"#{room}")
    ui.world.add_agents(f"#{room}", ("scout", "bench"))
    page = ui.open(None, init_script=STUB, **args)
    if worker:
        page.context.route("**/speech/worker.js", stand_in)
    open_room(page, room)
    return page, room


def speak(page: Page) -> None:
    """Tap, speak for over half a second, tap; the words are in the box."""
    page.click("#talk-btn")
    expect(page.locator("#talk-btn")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#talk-words")).to_have_text("Listening. Tap the microphone when done")
    expect(page.locator("#talk-clock")).to_have_text("0:01")
    page.click("#talk-btn")


def said(page: Page) -> list[str]:
    return [t for t in page.evaluate("window.__said") if t]


def wait_said(page: Page, text: str) -> None:
    wait_js(page, "(t) => window.__said.includes(t)", text)


def mic_off(page: Page) -> bool:
    return page.evaluate("window.__mics.length > 0 && window.__mics.every(t => t.readyState === 'ended')")


def test_spoken_words_wait_in_the_box_and_the_reply_is_read_aloud(ui: UI) -> None:
    """The whole of it: nothing is posted by itself, the words follow what was typed, the microphone is off
    before the words are there, Enter sends, and scout's answer is said once by the browser's voice. Fails if
    the words are sent unseen, replace a draft, or the reply is only on the screen."""
    page, room = talking(ui)
    page.fill("#input", "Scout,")
    speak(page)
    expect(page.locator("#input")).to_have_value("Scout, Run the tests please.")
    expect(page.locator("#input")).to_be_focused()
    expect(page.locator("#talk-bar")).to_be_hidden()
    expect(page.locator("#talk-live")).to_have_text("In the message box: Run the tests please.")
    assert mic_off(page) and page.locator("#log .msg-text").count() == 0
    page.keyboard.press("Enter")
    expect(page.locator("#log .msg-text")).to_have_text("Scout, Run the tests please.")
    ui.world.agent_say(f"#{room}", "scout", "**Done.** All `214` pass.")
    wait_said(page, "scout says: Done. All 214 pass.")
    expect(page.locator("#talk-words")).to_have_text("Reading the reply aloud")
    page.evaluate("window.__end()")
    expect(page.locator("#talk-bar")).to_be_hidden()
    assert said(page) == ["scout says: Done. All 214 pass."]


def test_only_replies_to_a_spoken_message_and_to_this_person_are_read(ui: UI) -> None:
    """After a typed message nothing is read. After a spoken one, what an agent says to another isn't, and a
    typed message ends it. Fails if the page starts reading a room aloud to someone who didn't speak."""
    page, room = talking(ui)
    page.fill("#input", "typed")
    page.keyboard.press("Enter")
    ui.world.agent_say(f"#{room}", "scout", "First answer")
    expect(page.locator("#log .msg-text").last).to_have_text("First answer")
    speak(page)
    expect(page.locator("#input")).to_have_value("Run the tests please.")
    page.keyboard.press("Enter")
    expect(page.locator("#log .msg-text").last).to_have_text("Run the tests please.")
    ui.world.agent_say(f"#{room}", "bench", "@scout are you on it?")
    mine = ui.world.agent_say(f"#{room}", "scout", "Second answer")
    ui.world.agent_say(f"#{room}", "bench", "Good.", reply_to=mine)
    ui.world.agent_say(f"#{room}", "bench", "@alice it passes.")
    wait_said(page, "scout says: Second answer.")
    page.evaluate("window.__end()")
    wait_said(page, "bench says: alice it passes.")
    page.evaluate("window.__end()")
    page.fill("#input", "typed again")
    page.keyboard.press("Enter")
    ui.world.agent_say(f"#{room}", "scout", "Third answer")
    expect(page.locator("#log .msg-text").last).to_have_text("Third answer")
    assert said(page) == ["scout says: Second answer.", "bench says: alice it passes."]


def test_stop_ends_the_reading_and_the_setting_turns_it_off(ui: UI) -> None:
    """Stop is quiet at once and for the answers after it; Settings, Appearance, Off holds after a reload.
    Fails if the voice goes on, or the choice is the browser's and not the person's."""
    page, room = talking(ui)
    speak(page)
    expect(page.locator("#input")).to_have_value("Run the tests please.")
    page.keyboard.press("Enter")
    ui.world.agent_say(f"#{room}", "scout", "A long answer")
    wait_said(page, "scout says: A long answer.")
    page.click("#talk-stop")
    expect(page.locator("#talk-bar")).to_be_hidden()
    expect(page.locator("#talk-btn")).to_be_focused()
    ui.world.agent_say(f"#{room}", "scout", "And more")
    expect(page.locator("#log .msg-text").last).to_have_text("And more")
    assert said(page) == ["scout says: A long answer.", "<stop>"]

    page.click("#me-settings")
    page.click("#settings-tab-appearance")
    expect(page.locator("#settings-aloud-on")).to_have_attribute("aria-pressed", "true")
    page.click("#settings-aloud-off")
    expect(page.locator("#settings-aloud-off")).to_have_attribute("aria-pressed", "true")
    page.reload()
    expect(page.locator("#st-conn")).to_have_text("Connected")
    open_room(page, room)
    try:
        speak(page)
        expect(page.locator("#input")).to_have_value("Run the tests please.")
        page.keyboard.press("Enter")
        ui.world.agent_say(f"#{room}", "scout", "Quiet answer")
        expect(page.locator("#log .msg-text").last).to_have_text("Quiet answer")
        assert said(page) == []
    finally:
        page.click("#me-settings")
        page.click("#settings-tab-appearance")
        page.click("#settings-aloud-on")
        expect(page.locator("#settings-aloud-on")).to_have_attribute("aria-pressed", "true")


@pytest.mark.parametrize("lands", ["while the save is out", "after the save"])
def test_the_sheets_own_check_does_not_undo_read_aloud_off(ui: UI, lands: str) -> None:
    """Settings asks for /api/me as it opens, and that answer, from before the save, lands while Off is being
    saved (a slow CI run on Postgres) or just after. Off shows as chosen, and still does when Settings is
    opened again. Fails if the save's answer goes into the account object that check replaced, or if the
    check puts the older choice back: the button said On, and replies were read, until a reload."""
    page = ui.open(
        None, init_script=STUB + HOLD_SETTINGS_ME.replace("/api/me/webhook", "/api/me/preferences")
    )
    page.evaluate("(on) => { window.__holdMe = true; window.__releaseOnPut = on; }", "while" in lands)
    on, off = page.locator("#settings-aloud-on"), page.locator("#settings-aloud-off")
    try:
        page.click("#me-settings")
        page.click("#settings-tab-appearance")
        wait_js(page, "() => window.__meReceived")  # the held answer is from before the save
        off.click()
        expect(on).to_be_enabled()  # the save is done
        assert page.evaluate("() => window.__meApplied") == ("while" in lands)  # the order this case names
        page.evaluate("() => window.__releaseMe()")
        wait_js(page, "() => window.__meApplied")
        expect(off).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("Escape")
        expect(page.locator("#app-dialog")).to_be_hidden()
        page.click("#me-settings")
        page.click("#settings-tab-appearance")
        expect(off).to_have_attribute("aria-pressed", "true")
        expect(on).to_have_attribute("aria-pressed", "false")
    finally:
        ui.world.put("/api/me/preferences", {"read_aloud": True})


def held(page: Page, url: str) -> list[Route]:
    """Requests to ``url`` wait in the list this returns, until a test lets one go on (``continue_()``)."""
    out: list[Route] = []
    page.route(url, lambda route: out.append(route))
    return out


def test_a_save_that_lands_in_a_reopened_settings_sheet_shows_there(ui: UI) -> None:
    """Off is being saved when Settings is closed and opened again, and the save lands then. The open sheet
    shows Off. Fails if the answer marks the buttons of the sheet that was closed: the new one said On."""
    page = ui.open(None, init_script=STUB)
    saves = held(page, "**/api/me/preferences")
    off = page.locator("#settings-aloud-off")
    try:
        page.click("#me-settings")
        page.click("#settings-tab-appearance")
        with page.expect_request("**/api/me/preferences"):
            off.click()
        page.keyboard.press("Escape")
        expect(page.locator("#app-dialog")).to_be_hidden()
        with page.expect_response("**/api/me"):
            page.click("#me-settings")
        page.click("#settings-tab-appearance")
        expect(off).to_have_attribute("aria-pressed", "false")
        saves[0].continue_()
        expect(off).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#settings-aloud-on")).to_have_attribute("aria-pressed", "false")
    finally:
        ui.world.put("/api/me/preferences", {"read_aloud": True})


def test_a_theme_chosen_meanwhile_keeps_the_newer_read_aloud_choice(ui: UI) -> None:
    """A theme is chosen here while Settings' own check is out, then another browser chooses Off, and the
    check's answer says so. Both choices show. Fails if the theme's save, older than that answer, brings
    every other setting back with it."""
    page = ui.open(None, init_script=STUB)
    checks = held(page, "**/api/me")
    try:
        with page.expect_request("**/api/me"):
            page.click("#me-settings")
        page.click("#settings-tab-appearance")
        page.click("#settings-theme-dark")
        expect(page.locator("#settings-theme-dark")).to_have_attribute("aria-pressed", "true")
        ui.world.put("/api/me/preferences", {"read_aloud": False})
        checks[0].continue_()
        expect(page.locator("#settings-aloud-off")).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#settings-theme-dark")).to_have_attribute("aria-pressed", "true")
    finally:
        ui.world.put("/api/me/preferences", {"read_aloud": True, "theme": "system"})


def test_settings_shows_a_read_aloud_choice_made_in_another_browser(ui: UI) -> None:
    """The page was loaded with On, and another browser of the same person chose Off since. Settings, opened
    with no reload, shows Off. Fails if only the choices with a text or a number are brought up to date."""
    page = ui.open(None, init_script=STUB)
    try:
        ui.world.put("/api/me/preferences", {"read_aloud": False})
        page.click("#me-settings")
        page.click("#settings-tab-appearance")
        expect(page.locator("#settings-aloud-off")).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#settings-aloud-on")).to_have_attribute("aria-pressed", "false")
    finally:
        ui.world.put("/api/me/preferences", {"read_aloud": True})


def test_escape_ends_the_reading_and_leaves_the_draft_alone(ui: UI) -> None:
    """Someone types their next message while the reply is read, and Esc is the quickest way to quiet: the
    voice stops, for later answers too, and the box keeps its text and the focus. Fails if only Stop does."""
    page, room = talking(ui)
    speak(page)
    expect(page.locator("#input")).to_have_value("Run the tests please.")
    page.keyboard.press("Enter")
    ui.world.agent_say(f"#{room}", "scout", "A long answer")
    wait_said(page, "scout says: A long answer.")
    page.locator("#input").press_sequentially("and then")
    page.keyboard.press("Escape")
    expect(page.locator("#talk-bar")).to_be_hidden()
    expect(page.locator("#input")).to_have_value("and then")
    expect(page.locator("#input")).to_be_focused()
    ui.world.agent_say(f"#{room}", "scout", "And more")
    expect(page.locator("#log .msg-text").last).to_have_text("And more")
    assert said(page) == ["scout says: A long answer.", "<stop>"]


def test_a_voice_that_says_it_is_silent_is_not_cut_short(ui: UI) -> None:
    """An iPhone can answer that nothing is speaking and nothing waits while a reply is on its way. The page
    goes by the end of the voice's own line, so the reply keeps the speaker until then. Fails if a few seconds
    of that answer end the reading, which gives the sound back to the earpiece."""
    page, room = talking(ui)
    speak(page)
    expect(page.locator("#input")).to_have_value("Run the tests please.")
    page.keyboard.press("Enter")
    page.evaluate("""() => {
      const quiet = { get: () => false };
      Object.defineProperties(window.speechSynthesis, { speaking: quiet, pending: quiet });
    }""")
    ui.world.agent_say(f"#{room}", "scout", "An answer")
    wait_said(page, "scout says: An answer.")
    expect(page.locator("#talk-words")).to_have_text("Reading the reply aloud")
    page.evaluate("for (let i = 0; i < 5; i++) window.__tick()")
    assert page.evaluate("[window.__session, document.getElementById('talk-words').textContent]") == [
        "playback",
        "Reading the reply aloud",
    ]
    page.evaluate("window.__end()")
    expect(page.locator("#talk-bar")).to_be_hidden()
    assert page.evaluate("window.__session") == "auto"


@pytest.mark.parametrize("why", ["two minutes", "another app"])
def test_the_microphone_turns_itself_off_and_what_was_said_is_kept(ui: UI, why: str) -> None:
    """After 2 minutes, or when the page is hidden, the microphone goes off by itself and the words said until
    then are in the box. Fails if a forgotten microphone stays on, or a long message is lost."""
    page, _room = talking(ui)
    page.click("#talk-btn")
    expect(page.locator("#talk-clock")).to_have_text("0:01")
    if why == "two minutes":
        page.evaluate("(function (now) { Date.now = () => now() + 120000; })(Date.now)")
    else:
        page.evaluate("""() => {
          Object.defineProperty(document, 'hidden', { value: true });
          document.dispatchEvent(new Event('visibilitychange'));
        }""")
    expect(page.locator("#input")).to_have_value("Run the tests please.")
    assert mic_off(page)


@pytest.mark.parametrize("way", ["escape", "cancel", "another room", "home"])
def test_giving_up_turns_the_microphone_off_and_writes_nothing(ui: UI, way: str) -> None:
    """Esc, Cancel, or leaving the room while it listens: the microphone goes off and no words turn up later,
    in this room or the next. Fails if a microphone stays on behind another page."""
    page, _room = talking(ui)
    page.click("#talk-btn")
    expect(page.locator("#talk-btn")).to_have_attribute("aria-pressed", "true")
    assert not mic_off(page)
    if way == "escape":
        page.keyboard.press("Escape")
        expect(page.locator("#talk-btn")).to_be_focused()
    elif way == "cancel":
        page.click("#talk-stop")
        expect(page.locator("#talk-btn")).to_be_focused()
    elif way == "home":
        page.click("#home-nav")
    else:
        open_room(page, "build")
    wait_js(page, "window.__mics.every(t => t.readyState === 'ended')")
    if way != "home":
        expect(page.locator("#talk-bar")).to_be_hidden()
        speak(page)  # and it works again after
        expect(page.locator("#input")).to_have_value("Run the tests please.")


@pytest.mark.parametrize(
    ("refuse", "loud", "words"),
    [
        ("NotAllowedError", True, "The microphone is blocked for this site."),
        ("NotFoundError", True, "No microphone was found."),
        ("", False, "Nothing was heard."),
    ],
)
def test_what_went_wrong_is_said_and_the_draft_stays(ui: UI, refuse: str, loud: bool, words: str) -> None:
    """No permission, no microphone, or silence: said in words, with what was typed still there, and a refusal
    downloads nothing. Fails if silence becomes the words Whisper imagines, or the page is left listening."""
    page, _room = talking(ui)
    page.evaluate("([r, l]) => { window.__refuse = r; window.__loud = l; }", [refuse, loud])
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url) if "/speech/" in r.url else None)
    page.fill("#input", "my draft")
    if refuse:
        page.click("#talk-btn")
    else:
        speak(page)
    expect(page.locator("#log")).to_contain_text(words)
    expect(page.locator("#talk-bar")).to_be_hidden()
    expect(page.locator("#input")).to_have_value("my draft")
    assert bool(asked) is not bool(refuse)


def test_the_real_worker_says_why_the_server_has_no_model(ui: UI) -> None:
    """The worker as it ships, under its own policy, with a server that can't reach the internet: it starts,
    fetches the engine, and the person reads the server's own words. Fails if the shipped worker doesn't
    start, asks another host for the model, or the reason is lost on the way."""

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    state = ui.world.broker.state
    real = state.speech
    state.speech = SpeechFiles(ui.world.broker.paths.speech_dir, transport=httpx.MockTransport(refuse))
    try:
        page, _room = talking(ui, worker="")
        asked: list[str] = []
        page.on("request", lambda r: asked.append(r.url))
        speak(page)
        expect(page.locator("#log")).to_contain_text(UNREACHABLE)
        base = ui.world.broker.base
        assert [u for u in asked if u.startswith(base + "/speech/engine-")]
        assert not [u for u in asked if not u.startswith((base, "blob:" + base))]
        # a browser may log each 503 it was given: those, and nothing else, are expected
        ui.problems[:] = [p for p in ui.problems if not ("503" in p and "/speech/" in p)]
    finally:
        state.speech = real


def test_the_page_itself_still_may_not_compile_webassembly(ui: UI) -> None:
    """The exception is the worker's alone (#1259): the same eight bytes the worker compiles are refused in
    the page. Fails if ``'wasm-unsafe-eval'`` reaches the page's policy."""
    page, _room = talking(ui)
    got = page.evaluate(
        "WebAssembly.instantiate(new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0]))"
        ".then(() => 'compiled', e => e.name)"
    )
    assert got == "CompileError"
    assert ui.problems and all("Content Security Policy" in p or "CSP" in p for p in ui.problems), ui.problems
    ui.problems.clear()


def test_talk_on_a_phone(ui: UI) -> None:
    """At phone width the line has a row of its own, nothing is wider than the screen, both buttons are big
    enough for a finger and on one line with the others, and the newest message stays in view. Send has the
    focus and then the microphone, so no keyboard covers the room or the reply, and the tap on Send readies
    the voice for the speaker. Fails if the line squeezes the box, or a spoken send opens the keyboard."""
    page, room = talking(ui, **PHONE)
    for i in range(12):
        ui.world.say(room, f"line {i}\n\nmore of it")
    last = page.locator("#log .msg-text").last
    expect(last).to_contain_text("line 11")
    expect(last).to_be_in_viewport(ratio=1)
    page.click("#talk-btn")
    expect(page.locator("#talk-btn")).to_have_attribute("aria-pressed", "true")
    expect(last).to_be_in_viewport(ratio=1)
    layout = """() => {
      const at = (id) => document.getElementById(id).getBoundingClientRect();
      const [bar, box, talk, stop, send] = ['talk-bar', 'input', 'talk-btn', 'talk-stop', 'send'].map(at);
      const middle = (b) => b.top + b.height / 2;
      return bar.bottom <= box.top && bar.right >= send.right && box.width > 180
        && [talk, stop].every(b => b.width >= 44 && b.height >= 44)
        && [talk, at('attach-btn')].every(b => Math.abs(middle(b) - middle(send)) < 1)
        && document.documentElement.scrollWidth <= window.innerWidth;
    }"""
    wait_js(page, layout)
    expect(page.locator("#talk-clock")).to_have_text("0:01")
    page.click("#talk-btn")
    expect(page.locator("#input")).to_have_value("Run the tests please.")
    expect(page.locator("#send")).to_be_focused()
    page.tap("#send")
    expect(last).to_have_text("Run the tests please.")
    expect(page.locator("#talk-btn")).to_be_focused()
    assert page.evaluate("[window.__said.at(-1), window.__how.at(-1)]") == ["", "playback"]
