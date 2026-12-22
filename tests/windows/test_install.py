"""``--install`` of Codex's two stable launchers on real Windows PowerShell 5.1 (§49.11, §49.19, #1219).

Each launcher installs a pair (.cmd and .ps1). The pair is copied beside its destinations, checked and then
moved into place, so a failed install leaves the old pair as it was and a later one replaces it.
Run with --confcutdir=tests/windows; CI's Windows job only."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from windows_helpers import (
    POWERSHELL,
    access,
    from_pwsh,
    me,
    own,
    profile_folder,
)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows")

ROOT = Path(__file__).resolve().parents[2]
# launcher script, its installed names
LAUNCHERS = {
    "headers": ("headers-launcher", "codex-headers"),
    "two-servers": ("two-servers-launcher", "codex-two-servers"),
}


def version(cache: Path, number: str, stem: str) -> Path:
    """A plugin version folder whose launcher .cmd and .ps1 end with a line naming ``number``."""
    dest = cache / "switchboard" / number
    shutil.copytree(ROOT / "plugins/codex", dest)
    for name in (f"bin/{stem}.cmd", f"bin/windows/{stem}.ps1"):
        with open(dest / name, "a", newline="") as fh:
            fh.write(f"\r\nrem version {number}\r\n" if name.endswith(".cmd") else f"\r\n# version {number}\r\n")
    return dest


def install(home: Path, plugin: Path, stem: str) -> subprocess.CompletedProcess[str]:
    own(home)
    ps1 = plugin / "bin/windows" / f"{stem}.ps1"
    return subprocess.run(
        [*POWERSHELL, str(ps1), "--install"],
        env=from_pwsh(),
        capture_output=True,
        text=True,
        timeout=120,
    )


def setup(tmp_path: Path, stem: str) -> tuple[Path, Path, Path, Path]:
    home = tmp_path / "home"
    profile_folder(home)
    cache = home / ".codex/plugins/cache/switchboard"
    a = version(cache, "0.9.0", stem)
    b = version(cache, "0.10.0", stem)
    own(home)
    return home, cache, a, b


def leftovers(cache: Path) -> list[str]:
    return sorted(p.name for p in cache.iterdir() if p.name.startswith(".") and p.suffix in (".tmp", ".old"))


@pytest.mark.parametrize("kind", LAUNCHERS)
def test_a_second_install_replaces_the_first(tmp_path: Path, kind: str) -> None:
    """Install from version 0.9.0, then from 0.10.0: the installed pair must be 0.10.0's, byte for byte, with
    no temporary file left. Fails if the second install can't move over the first (a copy that refuses an
    existing file) or leaves its temporary copies behind."""
    stem, installed = LAUNCHERS[kind]
    home, cache, a, b = setup(tmp_path, stem)
    first = install(home, a, stem)
    assert first.returncode == 0, first.stderr + access(a, home)
    assert b"0.9.0" in (cache / f"{installed}.cmd").read_bytes()
    second = install(home, b, stem)
    assert second.returncode == 0, second.stderr + access(b, home)
    assert (cache / f"{installed}.cmd").read_bytes() == (b / f"bin/{stem}.cmd").read_bytes()
    assert (cache / f"{installed}.ps1").read_bytes() == (b / f"bin/windows/{stem}.ps1").read_bytes()
    assert leftovers(cache) == []


@pytest.mark.parametrize("kind", LAUNCHERS)
def test_an_install_that_fails_part_way_leaves_the_old_launcher_working(tmp_path: Path, kind: str) -> None:
    """The second install can't read the .cmd it must copy (read denied), after the .ps1 was copied. Fails if
    the old pair changes: the .ps1 copied straight onto its destination would already be version 0.10.0's
    beside a 0.9.0 .cmd. The old pair must still be 0.9.0's byte for byte, still run, and no temporary file
    may be left."""
    stem, installed = LAUNCHERS[kind]
    home, cache, a, b = setup(tmp_path, stem)
    assert install(home, a, stem).returncode == 0
    own(home)
    before = {n: (cache / n).read_bytes() for n in (f"{installed}.cmd", f"{installed}.ps1")}
    source = b / f"bin/{stem}.cmd"
    subprocess.run(["icacls", str(source), "/deny", f"*{me()}:(R)"], check=True, capture_output=True)
    try:
        failed = install(home, b, stem)
    finally:
        subprocess.run(["icacls", str(source), "/remove:d", f"*{me()}"], capture_output=True)
    assert failed.returncode != 0 and "could not install launcher" in failed.stderr, failed.stderr
    assert {n: (cache / n).read_bytes() for n in before} == before
    assert leftovers(cache) == []
    # the old pair still runs: its .cmd starts the old .ps1, which must still find the cache
    ran = subprocess.run(
        ["cmd.exe", "/d", "/c", str(cache / f"{installed}.cmd")],
        env=from_pwsh(),
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert "Traceback" not in ran.stderr and "could not install" not in ran.stderr, ran.stderr
