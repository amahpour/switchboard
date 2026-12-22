"""``--install`` of Codex's two stable launchers on real Windows PowerShell 5.1 (§49.11, §49.19, #1219).

Each launcher installs a pair (.cmd and .ps1). The pair is copied beside its destinations, checked and then
moved into place, so a failed install leaves the old pair as it was and a later one replaces it.
Run with --confcutdir=tests/windows; CI's Windows job only."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from windows_helpers import (
    POWERSHELL,
    access,
    codex_env,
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
    """A plugin version folder whose launcher .cmd and .ps1 end with a line naming ``number``, and whose
    versioned helper and bridge say which version they are."""
    dest = cache / "switchboard" / number
    shutil.copytree(ROOT / "plugins/codex", dest)
    manifest = dest / ".codex-plugin/plugin.json"
    data = json.loads(manifest.read_text())
    data["version"] = number
    manifest.write_text(json.dumps(data))
    (dest / "bin/windows/headers.ps1").write_text(f"Write-Output 'versioned helper {number}'\r\n")
    (dest / "bin/two-servers.py").write_text(f"# bridge {number}\n")
    for name in (f"bin/{stem}.cmd", f"bin/windows/{stem}.ps1"):
        with open(dest / name, "a", newline="") as fh:
            fh.write(
                f"\r\nrem version {number}\r\n" if name.endswith(".cmd") else f"\r\n# version {number}\r\n"
            )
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
    return sorted(
        p.name for p in cache.iterdir() if p.name.startswith(".") and p.suffix in (".tmp", ".old", ".bak")
    )


def reaches(tmp_path: Path, cache: Path, kind: str) -> str:
    """Runs the installed launcher as Codex does and returns what it reached: the headers launcher's versioned
    helper prints its version, and the two-servers launcher's bridge is the path fake uv was given."""
    _, installed = LAUNCHERS[kind]
    launcher = str(cache / f"{installed}.cmd")
    if kind == "headers":
        ran = subprocess.run(
            ["cmd.exe", "/d", "/c", launcher], env=from_pwsh(), capture_output=True, text=True, timeout=120
        )
        assert ran.returncode == 0, ran.stdout + ran.stderr
        return ran.stdout.strip()
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    record = fake / "record.json"
    (fake / "uv_record.py").write_text(f"import json, sys\njson.dump(sys.argv[1:], open(r'{record}', 'w'))\n")
    (fake / "uv.cmd").write_text(f'@echo off\r\n"{sys.executable}" "%~dp0uv_record.py" %*\r\n')
    ran = subprocess.run(
        ["cmd.exe", "/d", "/c", launcher],
        env=codex_env(fake),
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert ran.returncode == 0 and record.exists(), ran.stdout + ran.stderr
    return str(json.loads(record.read_text()))


def newest(cache: Path, kind: str) -> str:
    """What a working launcher reaches here: version 0.10.0's helper or bridge, the newest in the cache."""
    if kind == "headers":
        return "versioned helper 0.10.0"
    return str(["run", "--script", str(cache / "switchboard/0.10.0/bin/two-servers.py")])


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
    own(home)  # the copies --install made
    assert reaches(tmp_path, cache, kind) == newest(cache, kind)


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
    # the old pair still runs: its .cmd starts the old .ps1, which reaches the newest helper or bridge
    own(home)
    assert reaches(tmp_path, cache, kind) == newest(cache, kind)


@pytest.mark.parametrize("kind", LAUNCHERS)
def test_an_install_onto_a_launcher_in_use_puts_back_what_it_moved(tmp_path: Path, kind: str) -> None:
    """Codex holds the installed .cmd open while it runs (opened here without delete sharing, as cmd.exe
    does), so the second install moves the new .ps1 into place and then can't replace the .cmd. It must put
    the old .ps1 back, leave the .cmd it never changed, say the old launcher is unchanged, and leave no
    temporary file. Fails if the .ps1 is left new beside the old .cmd (a copy straight onto each
    destination, or no rollback), or if the rollback tries to restore the .cmd it never changed, fails on the
    open file and reports the old launcher lost."""
    stem, installed = LAUNCHERS[kind]
    home, cache, a, b = setup(tmp_path, stem)
    assert install(home, a, stem).returncode == 0
    own(home)
    before = {n: (cache / n).read_bytes() for n in (f"{installed}.cmd", f"{installed}.ps1")}
    with open(cache / f"{installed}.cmd", "rb"):
        failed = install(home, b, stem)
    assert failed.returncode != 0, failed.stdout + failed.stderr
    assert "the old launcher is unchanged" in failed.stderr, failed.stderr
    assert {n: (cache / n).read_bytes() for n in before} == before
    assert leftovers(cache) == []
    own(home)
    assert reaches(tmp_path, cache, kind) == newest(cache, kind)


# Runs a launcher's --install with its own Put (the step that moves a file into place) intercepted from
# outside: PowerShell asks PostCommandLookupAction about every command it resolves, and the action may swap in
# another script block. The first Put is real, every later one is refused. The launcher itself is unchanged.
REFUSING_RUNNER = r"""
$ErrorActionPreference = 'Stop'
$global:puts = 0
$ExecutionContext.InvokeCommand.PostCommandLookupAction = {
    param($name, $lookup)
    if ($name -ceq 'Put') {
        $global:puts++
        if ($global:puts -gt 1) { $lookup.CommandScriptBlock = { throw 'refused by the test' } }
    }
}
& $args[0] --install
exit $LASTEXITCODE
"""


@pytest.mark.parametrize("kind", LAUNCHERS)
def test_an_install_whose_restore_is_refused_keeps_the_saved_copy_and_names_it(
    tmp_path: Path, kind: str
) -> None:
    """The second install puts the new .ps1 in place, the .cmd's Put is refused, and so is putting the old
    .ps1 back. The pair is now mixed, so the install must not say the old launcher is unchanged: it must exit
    1, name the saved copy it kept, and that copy must hold the old .ps1's bytes. Fails if a refused restore
    is swallowed and its saved copy deleted with the other temporaries (the old launcher then lost), or if
    the error claims nothing changed."""
    stem, installed = LAUNCHERS[kind]
    home, cache, a, b = setup(tmp_path, stem)
    assert install(home, a, stem).returncode == 0
    own(home)
    old_ps1 = (cache / f"{installed}.ps1").read_bytes()
    old_cmd = (cache / f"{installed}.cmd").read_bytes()
    runner = tmp_path / "refusing-runner.ps1"
    runner.write_text(REFUSING_RUNNER)
    failed = subprocess.run(
        [*POWERSHELL, str(runner), str(b / "bin/windows" / f"{stem}.ps1")],
        env=from_pwsh(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert failed.returncode == 1, failed.stdout + failed.stderr
    assert "could not put the old one back" in failed.stderr, failed.stderr
    assert "the old launcher is unchanged" not in failed.stderr, failed.stderr
    kept = leftovers(cache)
    assert len(kept) == 1 and kept[0].startswith(f".{installed}.ps1.") and kept[0].endswith(".old"), kept
    assert kept[0] in failed.stderr, failed.stderr
    assert (cache / kept[0]).read_bytes() == old_ps1
    assert (cache / f"{installed}.cmd").read_bytes() == old_cmd
    assert (cache / f"{installed}.ps1").read_bytes() == (b / f"bin/windows/{stem}.ps1").read_bytes()
