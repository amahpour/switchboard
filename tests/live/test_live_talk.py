"""Live Talk (DESIGN.md §65, #1259): a sentence spoken into the real page comes out as its words. Opt-in:
``SWITCHBOARD_LIVE=talk uv run pytest -m live tests/live/test_live_talk.py -s -q``.

Everything is the shipped code: the broker downloads the model from huggingface.co (44 MB, checked by sha256)
into a temp home, and the worker runs it in headless Chromium under its own CSP. The voice is ``espeak-ng``'s,
played to the browser as its microphone. Nothing is spent and no model provider is called. Run it after a
change to the worker, the vendored files or the model.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import child_env, sanitize_env

from switchboard.broker.speech import FILES, MODEL, matches

# Opt-in by name only: ``SWITCHBOARD_LIVE=all`` is the harnesses.
if "talk" not in os.environ.get("SWITCHBOARD_LIVE", "").split(","):
    pytest.skip("set SWITCHBOARD_LIVE=talk to run Talk with the real speech model", allow_module_level=True)

pytestmark = pytest.mark.live
# Whether the parts work together, not how well it hears: a robot's voice, so a sentence with no traps in it.
SENTENCE = "Good morning. How are you today? Thank you very much."


def test_a_spoken_sentence_becomes_its_words(
    playwright: Any, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Two takes, in one page load each: the first downloads the model through the broker, the second finds it
    in the browser and asks for none of it. All but two of its words are right. Fails if the
    download, the engine, its policy or the decoding is broken, or a browser downloads the model each time."""
    from playwright.sync_api import expect
    from ui_world import UIWorld, wait_js

    if shutil.which("espeak-ng") is None:
        pytest.skip("espeak-ng is not installed: it is the voice")
    wav = tmp_path / "sentence.wav"
    say = ["espeak-ng", "-v", "en-us", "-s", "150", "-w", str(wav), SENTENCE]
    subprocess.run(say, env=child_env(), check=True, timeout=60)
    with pytest.MonkeyPatch.context() as mp:
        sanitize_env(mp, tmp_path_factory)
        world = UIWorld().start()
        browser = playwright.chromium.launch(
            args=[
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
                f"--use-file-for-fake-audio-capture={wav}",
            ]
        )
        try:
            page = browser.new_context(permissions=["microphone"]).new_page()
            asked: list[str] = []
            wrong: list[str] = []
            page.on("request", lambda r: asked.append(r.url) if "/speech/" in r.url else None)
            page.on("console", lambda m: wrong.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: wrong.append(str(e)))
            page.goto(world.broker.login_url())
            for take in ("first", "second"):
                asked.clear()
                row = page.locator('#tabs .room[data-room="#build"]')
                expect(row).to_be_visible(timeout=15_000)
                row.dispatch_event("click")
                page.locator("#talk-btn").click()
                # the browser plays the file round and round: twice its length holds the whole sentence once
                wait_js(page, "/^0:(09|[1-5]\\d)$/.test(document.getElementById('talk-clock').textContent)")
                page.locator("#talk-btn").click()
                expect(page.locator("#input")).not_to_have_value("", timeout=300_000)
                heard = page.locator("#input").input_value()
                print(f"{take} take: {heard!r}, {len(asked)} requests")
                want = set(re.findall(r"[a-z]{3,}", SENTENCE.lower()))
                assert len(want & set(re.findall(r"[a-z]+", heard.lower()))) >= len(want) - 2, heard
                top = world.broker.paths.speech_dir
                assert all(matches(top / MODEL / name, file, top) for name, file in FILES.items())
                model = [u for u in asked if f"/{MODEL}/" in u or "/engine-" in u]
                assert len(model) == (len(FILES) + 1 if take == "first" else 0), model
                page.reload()
            assert wrong == []
        finally:
            browser.close()
            world.stop()
