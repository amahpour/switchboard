"""The Windows launchers' --install never writes onto a launcher in use (§49.11, #1219), checked on every
platform.

Codex may start a launcher while --install runs, and cmd.exe reads a batch file as it goes, so a copy straight
onto the destination can be read half written. The POSIX launchers write a temporary file and rename it; the
two PowerShell launchers must do the same. The Windows job runs the real thing
(tests/windows/test_install.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LAUNCHERS = [
    ROOT / "plugins/codex/bin/windows/headers-launcher.ps1",
    ROOT / "plugins/codex/bin/windows/two-servers-launcher.ps1",
]


def code(path: Path) -> str:
    return "\n".join(ln for ln in path.read_text().splitlines() if not ln.lstrip().startswith("#"))


@pytest.mark.parametrize("path", LAUNCHERS, ids=lambda p: p.name)
def test_install_does_not_copy_straight_onto_a_destination(path: Path) -> None:
    """Fails if --install uses Copy-Item (which writes the destination in place): a launcher read mid-copy is
    a partly written .cmd or .ps1."""
    assert "Copy-Item" not in code(path)


@pytest.mark.parametrize("path", LAUNCHERS, ids=lambda p: p.name)
def test_install_moves_checked_temporary_copies_into_place(path: Path) -> None:
    """Fails if --install stops writing a temporary file beside the destination and moving it over it, or
    moves it with Move-Item: on Windows PowerShell 5.1, Move-Item -Force deletes the old launcher before the
    move, and a Codex that starts in that gap finds none. ReplaceFile swaps the name in one step."""
    text = code(path)
    assert "[IO.File]::Copy($pair[0], $tmp, $false)" in text
    assert "Put $temps[$i] $pairs[$i][1] $aside" in text
    assert "[IO.File]::Replace($from, $to, $aside)" in text
    assert "Move-Item" not in text


@pytest.mark.parametrize("path", LAUNCHERS, ids=lambda p: p.name)
def test_the_refusals_say_an_elevated_install_is_the_cause(path: Path) -> None:
    """Fails if the 'must be owned by you' and 'unsafe destination' errors stop naming the elevated
    PowerShell: copies an administrator's --install makes belong to Administrators, which the check
    refuses."""
    text = code(path)
    assert text.count("elevated") >= 2 and "normal PowerShell" in text
