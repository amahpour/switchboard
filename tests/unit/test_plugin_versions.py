"""The plugin-version claim (#789, #850, DESIGN.md §49.13): what parses as a version, and how a parsed
one's major compares with this server's. Pure functions: no broker."""

from __future__ import annotations

from pathlib import Path

import pytest

from switchboard import plugin_versions as pv


@pytest.mark.parametrize("raw", ["0.0.0", "0.16.22", " 1.2.3 ", "999999.999999.999999"])
def test_exactly_three_numbers_parse(raw: str) -> None:
    """A version is X.Y.Z of plain digits (whitespace at the ends is a proxy's, not the plugin's).
    Fails if a real plugin version is refused."""
    assert pv.parse(raw) == raw.strip()


@pytest.mark.parametrize(
    "raw",
    [
        None,
        7,
        b"1.2.3",
        "",
        " ",
        "1.2",
        "1.2.3.4",
        "v1.2.3",
        "1.2.3-rc1",
        "1.2.3+build",
        "1.2.x",
        "-1.2.3",
        "01.2.3",
        "1.02.3",
        "1,2,3",
        "1.2.3\n4.5.6",
        "1000000.0.0",
        "١.٢.٣",  # Arabic-Indic digits: \d would take them
        "9" * 100 + ".0.0",
    ],
)
def test_anything_else_is_no_version(raw: object) -> None:
    """The header is a claim from outside: a string that isn't exactly that, or isn't a string, is None,
    including a number too large to compare sanely and non-ASCII digits. Fails if any gets through."""
    assert pv.parse(raw) is None


def test_a_value_longer_than_the_cap_is_no_version() -> None:
    """A value longer than the cap is refused whole, even if its start is a version: 1.2.3 followed by
    padding and junk is not 1.2.3. Fails if the tail is cut off and the head accepted."""
    assert pv.parse("1.2.3" + " " * 200 + "x") is None
    assert pv.parse("1.2.3" + " " * (pv.HEADER_MAX - 5)) == "1.2.3"
    assert pv.parse("1.2.3" + " " * (pv.HEADER_MAX - 4)) is None


def test_the_comparison_is_by_major_and_never_current_without_a_version() -> None:
    """The same major is current, the next major is not, and nothing parsed is unknown, never current.
    Fails if a higher patch is warned, a higher major is silent, or silence reads as current."""
    pinned = pv.PINNED["claude"]
    major, minor, patch = (int(x) for x in pinned.split("."))
    assert pv.check("claude", f"{major}.{minor}.{patch}").state == "current"  # type: ignore[union-attr]
    assert pv.check("claude", f"{major}.{minor}.{patch + 1}").state == "current"  # type: ignore[union-attr]
    ahead = pv.check("claude", f"{major + 1}.0.0")
    assert ahead is not None and ahead.state == "major" and ahead.update == ""
    assert pv.check("claude", None).state == "unknown"  # type: ignore[union-attr]
    assert pv.check("claude", None).note.endswith(pv.UPDATE["claude"])  # type: ignore[union-attr]


def test_a_lower_patch_of_the_same_major_is_not_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    """0.16.9 and 0.16.10 are one major, and so is 0.9.99: the patch order used to warn, and a string
    compare of those patches goes the wrong way. A 1.x plugin against that pin is another major.
    Fails if the full version is still compared."""
    monkeypatch.setattr(pv, "PINNED", {"claude": "0.16.10", "codex": "0.8.4"})
    assert pv.check("claude", "0.16.9").state == "current"  # type: ignore[union-attr]
    assert pv.check("claude", "0.16.10").state == "current"  # type: ignore[union-attr]
    assert pv.check("claude", "0.9.99").state == "current"  # type: ignore[union-attr]
    other = pv.check("claude", "1.0.0")
    assert other is not None and other.state == "major" and other.update == ""


def test_a_harness_without_a_versioned_plugin_has_no_check() -> None:
    """Every harness's plugin reports a version (#887); the test stand-in and an unknown client have none."""
    for harness in ("test", "unknown"):
        assert pv.check(harness, "1.0.0") is None and pv.check(harness, None) is None


def test_every_versioned_harness_has_its_own_update_command() -> None:
    """The note names the command that updates that harness's plugin, not another's."""
    assert (
        set(pv.PINNED)
        == set(pv.UPDATE)
        == {
            "claude",
            "codex",
            "cursor",
            "devin",
            "opencode",
            "grok",
            "antigravity",
        }
    )
    assert "plugins/grok" in pv.UPDATE["grok"] and "~/.grok/plugins/switchboard" in pv.UPDATE["grok"]
    assert "claude plugin update" in pv.UPDATE["claude"] and "codex plugin" in pv.UPDATE["codex"]
    assert "codex" not in pv.UPDATE["claude"].lower() and "claude" not in pv.UPDATE["codex"].lower()


@pytest.mark.parametrize(
    ("harness", "command", "docs"),
    [
        ("claude", "claude plugin update switchboard@switchboard", "USAGE/#update-claude-code"),
        ("codex", "codex plugin marketplace upgrade", "guide/codex-windows/#after-each-plugin-update"),
    ],
)
def test_the_update_text_keeps_the_command_and_says_where_windows_is(
    harness: str, command: str, docs: str
) -> None:
    """On Windows with only the desktop app the command is "not recognized", so the text also names the docs
    section with the Windows form, and that section's anchor exists. It stays short enough to read in
    ``/who`` and a ``join`` answer. Fails if either half is missing, the anchor moves, or the text grows."""
    text = pv.UPDATE[harness]
    assert command in text and f"https://amahpour.github.io/switchboard/{docs}" in text
    assert len(text) <= 260
    page, anchor = docs.split("/#")
    markdown = (Path(__file__).resolve().parents[2] / "docs" / f"{page}.md").read_text("utf-8")
    headings = {
        line.lstrip("# ").lower().replace(" ", "-") for line in markdown.splitlines() if line[:1] == "#"
    }
    assert anchor in headings or f'<a id="{anchor}"></a>' in markdown


def test_the_same_major_is_compatible_in_either_direction(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any plugin works with any server of the same major (#850). An earlier or later minor or patch
    is current, including a later minor that a string compare would call older (1.10 after 1.9).
    Fails if a same-major plugin is told it is behind, or if the order is textual."""
    monkeypatch.setattr(pv, "PINNED", {"claude": "1.9.1", "codex": "1.9.1"})
    for version in ("1.0.0", "1.8.99", "1.9.0", "1.9.1", "1.9.2", "1.10.0", "1.99.0"):
        got = pv.check("claude", version)
        assert got is not None and (got.state, got.nags, got.note, got.update) == ("current", False, "", "")


def test_a_different_major_is_said_whether_the_plugin_is_behind_or_ahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server warns only when the major differs (#850), in either direction, and compares that
    component as a number (10 is after 9). A plugin from an older major is given the update command;
    one from a newer major is not, because updating it would not bring it back. Fails if a different
    major is treated as current, if only an older plugin is warned, or if the order is textual."""
    monkeypatch.setattr(pv, "PINNED", {"claude": "1.9.1", "codex": "1.9.1"})
    behind = pv.check("claude", "0.16.22")
    ahead = pv.check("codex", "2.0.0")
    assert behind is not None and ahead is not None
    assert behind.state == "major" and behind.nags and behind.update == pv.UPDATE["claude"]
    assert "0.16.22" in behind.note and "1.9.1" in behind.note and "different major" in behind.note
    assert "older than" not in behind.note and pv.UPDATE["claude"] in behind.note
    assert ahead.state == "major" and ahead.nags and ahead.update == ""
    assert "2.0.0" in ahead.note and "1.9.1" in ahead.note and "different major" in ahead.note
    assert pv.UPDATE["codex"] not in ahead.note
    monkeypatch.setattr(pv, "PINNED", {"claude": "9.0.0", "codex": "9.0.0"})
    ten = pv.check("claude", "10.0.0")
    assert ten is not None and ten.state == "major" and ten.update == ""
    monkeypatch.setattr(pv, "PINNED", {"claude": "10.0.0", "codex": "10.0.0"})
    nine = pv.check("claude", "9.0.0")
    assert nine is not None and nine.state == "major" and nine.update == pv.UPDATE["claude"]


def test_a_codex_session_that_sent_nothing_is_not_nagged_but_a_claude_one_is() -> None:
    """Claude Code's helper always prints the version, so silence there means a plugin from before the
    header; Codex's helper is the person's opt-in, so silence there is the usual case and is not worth a
    note. Both are still unknown, never current. Fails if a token-only Codex is told to update, or a
    Claude Code that never said gets no note."""
    codex, claude = pv.check("codex", None), pv.check("claude", None)
    assert codex is not None and claude is not None
    assert (codex.state, codex.nags, codex.note) == ("unknown", False, "")
    assert (claude.state, claude.nags) == ("unknown", True) and claude.note
    old_codex = pv.check("codex", "0.0.1")
    assert old_codex is not None and old_codex.nags and pv.UPDATE["codex"] in old_codex.note


@pytest.mark.parametrize("harness", ["claude", "codex", "cursor", "devin", "opencode"])
def test_all_five_harnesses_use_the_same_major_rule(harness: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rule is one for every harness (#887): the same major is current in either direction, an older major
    is told that harness's update steps, a newer one is not told to update. Fails if a harness is checked
    differently, or its note names another harness's steps."""
    monkeypatch.setattr(pv, "PINNED", dict.fromkeys(pv.PINNED, "1.9.1"))
    assert pv.check(harness, "1.0.0").state == "current"  # type: ignore[union-attr]
    assert pv.check(harness, "1.99.0").state == "current"  # type: ignore[union-attr]
    behind, ahead = pv.check(harness, "0.1.1"), pv.check(harness, "2.0.0")
    assert behind is not None and behind.state == "major" and pv.UPDATE[harness] in behind.note
    assert ahead is not None and ahead.state == "major" and ahead.update == ""
    others = {h for h in pv.UPDATE if h != harness}
    assert not any(pv.UPDATE[o] in behind.note for o in others)


def test_only_a_harness_that_always_reports_is_nagged_for_silence() -> None:
    """Claude Code's plugin always sends its version, so silence from it means a stale plugin. The others'
    silence is the usual case for a copied-in plugin from before the header (#887): said nowhere. Fails if
    one of the three newer plugins is nagged for sending nothing."""
    for harness in ("codex", "cursor", "devin", "opencode"):
        got = pv.check(harness, None)
        assert got is not None and (got.state, got.nags, got.note) == ("unknown", False, ""), harness
    assert pv.check("claude", None).nags  # type: ignore[union-attr]


@pytest.mark.parametrize("harness", sorted(pv.UPDATE))
def test_who_has_room_for_the_whole_note(harness: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """/who cuts the note at ``NOTE_MAX``, and the note ends in the address of the Windows steps, so a cut
    one is a dead link. Fails if a text outgrows it, even with the longest versions the header allows."""
    longest = "999999.999999.999999"
    monkeypatch.setattr(pv, "PINNED", dict.fromkeys(pv.PINNED, longest))
    behind = pv.check(harness, "999998.999999.999999")
    assert behind is not None and pv.UPDATE[harness] in behind.note
    assert len(behind.note) <= pv.NOTE_MAX
