"""``ui_world.next_frames``, the one wait for a frame, ends on its deadline when the page draws nothing.

Marker ``e2e``. In #1094's run, CI killed the layout sweep's job at its 15-minute timeout, with no
log. A test there waited for two frames through a bare ``page.evaluate`` of a Promise, and Playwright
gives ``evaluate`` no timeout, so a page that stopped drawing held the test for ever. This checks the
helper against a real Chromium: it returns when the page draws, and when the page can't
(``requestAnimationFrame`` replaced by one that never calls back) it raises within its deadline
instead of hanging."""

from __future__ import annotations

import time

import pytest
from playwright.sync_api import Browser
from ui_world import next_frames

pytestmark = pytest.mark.e2e


def test_next_frames_returns_when_the_page_draws_and_fails_on_its_deadline_when_it_does_not(
    browser: Browser,
) -> None:
    """Fails if the wait has no deadline of its own (the test then hangs, and pytest's own timeout or
    CI's ends it) or if it gives up on a page that is drawing."""
    page = browser.new_page()
    try:
        page.set_content("<p>a page that draws</p>")
        next_frames(page)
        next_frames(page, 1)
        page.evaluate("() => { window.requestAnimationFrame = () => 0; }")  # a page that stopped drawing
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="drew no 2 frame"):
            next_frames(page, timeout_ms=300)
        assert time.monotonic() - started < 5
    finally:
        page.close()
