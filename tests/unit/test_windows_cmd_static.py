"""The plugins' Windows scripts find PowerShell safely (§49.11, §11, #1217), checked on every platform.

cmd.exe searches the working directory (the project a person opened) before PATH, so a .cmd that starts
``powershell.exe`` by its bare name runs a program a repository ships. Every .cmd under plugins/ must name
Windows' own PowerShell by its full path. Every PowerShell script that calls Get-Acl must set its own module
path first, since Windows PowerShell started from PowerShell 7 inherits PowerShell 7's and cannot load
Get-Acl. The Windows job runs the real thing (tests/windows/test_plugin_cmd_scripts.py)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def ps_code(path: Path) -> list[str]:
    return [ln for ln in path.read_text().splitlines() if not ln.lstrip().startswith("#")]


CMDS = sorted((ROOT / "plugins").rglob("*.cmd"))
GET_ACL = sorted(p for p in (ROOT / "plugins").rglob("*.ps1") if "Get-Acl" in "\n".join(ps_code(p)))
FULL = r"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
BARE = re.compile(r"(?<![\\\w.-])powershell(?:\.exe)?(?=\s+-)", re.I)


def code_lines(path: Path) -> list[str]:
    return [ln for ln in path.read_text().splitlines() if not ln.lstrip().lower().startswith("rem ")]


def test_the_scan_finds_the_scripts() -> None:
    """A moved folder must not make the two tests below pass over nothing."""
    assert len(CMDS) >= 9 and len(GET_ACL) >= 5


@pytest.mark.parametrize("path", CMDS, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_cmd_starts_powershell_by_a_bare_name(path: Path) -> None:
    """Fails if a .cmd runs ``powershell`` or ``powershell.exe`` with no folder: cmd would take a planted one
    from the working directory before PATH."""
    bare = [ln for ln in code_lines(path) if BARE.search(ln)]
    assert not bare, bare
    text = "\n".join(code_lines(path))
    if "powershell" in text.lower():
        assert FULL.lower() in text.lower()
        assert "setlocal DisableDelayedExpansion" in text, "a ! in the home folder's path must survive"


@pytest.mark.parametrize("path", GET_ACL, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_script_that_calls_get_acl_sets_its_module_path_first(path: Path) -> None:
    """Fails if the script's first Get-Acl comes before ``$env:PSModulePath = Join-Path $PSHOME 'Modules'``
    for Windows PowerShell (or if there is no such line)."""
    text = "\n".join(ps_code(path))
    line = "if ($PSVersionTable.PSEdition -eq 'Desktop') { $env:PSModulePath = Join-Path $PSHOME 'Modules' }"
    assert line in text
    assert text.index(line) < text.index("Get-Acl")
