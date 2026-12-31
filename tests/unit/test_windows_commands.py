"""The plugin commands on Windows with only a desktop app: the app's own claude.exe or codex.exe is not on
the PATH, so the page and the docs each give a PowerShell line that finds it. They must be the same line, or
one is fixed after an app update and the other is left looking in the old place. Pure: reads files."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
APP_JS = ROOT / "src" / "switchboard" / "web" / "static" / "app.js"


def page_line(app: str) -> str:
    """The line the page gives to find ``app``'s own program (a ``String.raw`` constant in app.js)."""
    found = re.search(rf"const WIN_FIND_{app.upper()} = String\.raw`([^`]+)`;", APP_JS.read_text("utf-8"))
    assert found, f"app.js has no WIN_FIND_{app.upper()}"
    return found.group(1)


def doc_lines(app: str) -> dict[str, list[str]]:
    """Every line of the README and the docs that sets ``$claude`` or ``$codex``, by file."""
    got: dict[str, list[str]] = {}
    for path in [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]:
        lines = [x.strip() for x in path.read_text("utf-8").splitlines() if x.strip().startswith(f"${app} =")]
        if lines:
            got[path.relative_to(ROOT).as_posix()] = lines
    return got


@pytest.mark.parametrize(
    ("app", "files"),
    [("claude", {"docs/USAGE.md"}), ("codex", {"docs/guide/codex-windows.md"})],
)
def test_the_page_and_the_docs_find_the_app_with_the_same_line(app: str, files: set[str]) -> None:
    """Fails if the page or any docs block finds the app another way, or a doc that had the line lost it."""
    docs = doc_lines(app)
    assert files <= set(docs)
    assert {line for lines in docs.values() for line in lines} == {page_line(app)}
