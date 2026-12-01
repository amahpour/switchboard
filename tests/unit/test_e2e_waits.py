"""A browser script never waits for a frame without a deadline.

Playwright gives ``page.evaluate`` no timeout. A test that awaited a Promise resolved in
``requestAnimationFrame`` held its test, and its CI job, for as long as the page drew nothing: in
#1094's run the layout sweep's job was killed at its 15-minute timeout, and its log with it.
``tests/ui_world.next_frames`` is the one wait for frames, and a timer ends it too
(``tests/e2e/test_next_frames.py``). This fails for any other script in the tests, or in the
screenshot and recording tools, that names ``requestAnimationFrame``."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# the helper itself, its own browser test, and this file, which name it to say so
ALLOWED = {
    ROOT / "tests" / "ui_world.py",
    ROOT / "tests" / "e2e" / "test_next_frames.py",
    Path(__file__).resolve(),
}


def test_only_next_frames_waits_for_a_frame() -> None:
    """Fails on a new ``evaluate`` that waits for ``requestAnimationFrame`` itself, which would wait
    for ever if the page stopped drawing."""
    files = sorted([*(ROOT / "tests").rglob("*.py"), *(ROOT / "docs" / "media").rglob("*.py")])
    found = [
        f"{path.relative_to(ROOT)}:{n}"
        for path in files
        if path.resolve() not in ALLOWED
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "requestAnimationFrame" in line
    ]
    assert not found, "wait for a frame with ui_world.next_frames, which has a deadline:\n  " + "\n  ".join(
        found
    )
