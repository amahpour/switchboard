"""Helpers the Windows tests share (#1215, #1217): the environments a PowerShell 7 terminal and a person's own
Windows PowerShell give a child, and the access a profile folder has. Run with --confcutdir=tests/windows;
CI's
Windows job only. Nothing here runs on another platform."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

POWERSHELL = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]
# Prints each path's owner and access, the way the launcher's Safe check reads them.
SHOW_ACCESS = r"""
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
"me $me"
foreach ($p in $args) {
    $a = Get-Acl -LiteralPath $p
    "$p owner " + $a.GetOwner([Security.Principal.SecurityIdentifier]).Value
    foreach ($r in $a.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        $rule = @($r.IdentityReference.Value, $r.AccessControlType, $r.FileSystemRights, $r.PropagationFlags)
        '  ' + ($rule -join ' ')
    }
}
"""


def own_powershell() -> dict[str, str]:
    """The environment of a person's own Windows PowerShell: its module path is its own. pytest may run under
    PowerShell 7 (CI's default shell), whose module path a child inherits; Windows PowerShell then fails to
    load Get-Acl from PowerShell 7's modules."""
    return {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}


def from_pwsh(**extra: str) -> dict[str, str]:
    """The environment of a process started from a PowerShell 7 terminal: PowerShell 7's module path first,
    which a Windows PowerShell child inherits. The launcher must not take Get-Acl from there, at --install
    (run by hand) or at a run (through Codex and the .cmd)."""
    env = {**own_powershell(), **extra}
    pwsh = shutil.which("pwsh")
    if pwsh:
        env["PSModulePath"] = f"{Path(pwsh).parent / 'Modules'};{os.environ.get('PSModulePath', '')}"
    return env


# A stand-in for a powershell.exe a repository ships. Whatever arguments it gets and wherever its output
# goes (approval.cmd sends both streams to nul), it leaves a file named planted-ran beside itself: a sign
# that it ran which doesn't depend on what the .cmd prints.
PLANT_SOURCE = r"""
public static class Plant {
    public static int Main(string[] args) {
        string here = System.AppDomain.CurrentDomain.BaseDirectory;
        System.IO.File.WriteAllText(System.IO.Path.Combine(here, "planted-ran"), "ran");
        return 0;
    }
}
"""


def build_plant(folder: Path) -> Path:
    """Compile PLANT_SOURCE to ``folder/plant.exe`` with Windows PowerShell's Add-Type, which needs no SDK."""
    out = folder / "plant.exe"
    script = folder / "build-plant.ps1"
    script.write_text(
        "param([string]$src, [string]$out)\r\n"
        "$code = Get-Content -Raw -LiteralPath $src\r\n"
        "Add-Type -TypeDefinition $code -OutputAssembly $out -OutputType ConsoleApplication\r\n"
    )
    src = folder / "plant.cs"
    src.write_text(PLANT_SOURCE)
    done = subprocess.run(
        [*POWERSHELL, str(script), str(src), str(out)],
        env=own_powershell(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0 and out.is_file(), done.stdout + done.stderr
    return out


def codex_env(fake_uv: Path, **extra: str) -> dict[str, str]:
    """What Codex started from a PowerShell 7 terminal hands the launcher, with fake uv first on PATH."""
    return from_pwsh(PATH=f"{fake_uv};{os.environ['PATH']}", **extra)


def me() -> str:
    who = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=True)
    return who.stdout.strip().split(",")[-1].strip('"')


def profile_folder(path: Path) -> None:
    """Make ``path`` with the access a person's profile folder has: this account, SYSTEM and Administrators,
    nothing inherited. pytest's own folders come from Python 3.13's mkdir(0o700), which also grants OWNER
    RIGHTS (S-1-3-4, win_home.py's ``_ALWAYS_ALLOWED``), and the launcher trusts only those three, as
    headers-launcher does; a Codex cache made by Codex inherits the profile's."""
    path.mkdir()
    grants = [f"*{sid}:(OI)(CI)F" for sid in (me(), "S-1-5-18", "S-1-5-32-544")]
    for change in (["/inheritance:r"], ["/grant:r", *grants], ["/remove:g", "*S-1-3-4"]):
        subprocess.run(["icacls", str(path), *change], check=True, capture_output=True)


def own(path: Path) -> None:
    """Give ``path`` and all in it to this account, as a person's own install is. CI's runner is elevated, and
    an elevated process makes files owned by BUILTIN\\Administrators, which the launcher refuses (as
    headers-launcher's check does): win_home.py's ``_token_sid`` has the same note."""
    done = subprocess.run(
        ["icacls", str(path), "/setowner", f"*{me()}", "/T", "/C"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stdout + done.stderr


def access(leaf: Path, top: Path) -> str:
    """The owner and access of ``leaf`` and each folder up to ``top``, for a failure's message."""
    paths = [leaf]
    for parent in leaf.parents:
        paths.append(parent)
        if parent == top:
            break
    script = top.parent / "show-access.ps1"
    script.write_text(SHOW_ACCESS)
    shown = subprocess.run(
        [*POWERSHELL, str(script), *map(str, paths)], env=own_powershell(), capture_output=True, text=True
    )
    return "\n" + shown.stdout + shown.stderr
