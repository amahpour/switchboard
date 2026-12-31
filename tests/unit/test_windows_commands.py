"""The plugin commands on Windows with only a desktop app: the app's own claude.exe or codex.exe is not on
the PATH, so the page and the docs each give a PowerShell line that finds it. They must be the same line, or
one is fixed after an app update and the other is left looking in the old place. Pure: reads files."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
APP_JS = ROOT / "src" / "switchboard" / "web" / "static" / "app.js"
SITE = "https://amahpour.github.io/switchboard/"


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


def anchors(page: Path) -> set[str]:
    """Where a link into a docs page can land: its headings, spelled as the site does, and ``<a id>``s."""
    text = page.read_text("utf-8")
    heads = re.findall(r"(?m)^#+ (.+)$", text)
    slugs = {re.sub(r"[ -]+", "-", re.sub(r"[^\w\s-]", "", h.lower()).strip()) for h in heads}
    return slugs | set(re.findall(r'<a id="([^"]+)">', text))


@pytest.mark.parametrize("name", ["AGENTS.md", "README.md", "src/switchboard/plugin_versions.py"])
def test_a_link_into_the_docs_lands_on_the_steps(name: str) -> None:
    """An agent on Windows starts at one of these files, and the docs build checks no link from outside
    docs/. Fails if a page or a heading they name is gone (the link would open the top of a long page), or if
    one of the four Windows places is no longer linked."""
    links = set(re.findall(re.escape(SITE) + r"([\w/-]+?)/#([\w-]+)", (ROOT / name).read_text("utf-8")))
    for page, anchor in links:
        assert anchor in anchors(ROOT / "docs" / f"{page}.md"), f"{name}: {page}/#{anchor}"
    update = {("guide/codex-windows", "after-each-plugin-update"), ("USAGE", "update-claude-code")}
    install = {("guide/codex-windows", "set-it-up"), ("USAGE", "claude-desktop-windows")}
    assert (update if name.endswith(".py") else update | install) <= links
