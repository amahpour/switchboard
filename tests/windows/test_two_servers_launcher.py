"""The installed two-servers launcher on real cmd.exe and PowerShell 5.1 (§49.19, #1206).

PowerShell must only pick the paths: uv runs directly under cmd, so the MCP stream (stdin and stdout) never
passes through PowerShell. cmd searches the working directory before PATH and parses a for /f command a
second time, so the launcher must neither find uv there nor put a path in that command. Everything runs as
if from a PowerShell 7 terminal, whose module path Windows PowerShell inherits, so the launcher sets its own.
Run with --confcutdir=tests/windows; CI's Windows job only."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows")

ROOT = Path(__file__).resolve().parents[2]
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


def plugin(cache: Path, number: str) -> Path:
    dest = cache / "switchboard" / number
    shutil.copytree(ROOT / "plugins/codex", dest)
    manifest = dest / ".codex-plugin/plugin.json"
    data = json.loads(manifest.read_text())
    data["version"] = number
    manifest.write_text(json.dumps(data))
    (dest / "bin/two-servers.py").write_text(f"# bridge {number}\n")
    return dest


def installed(home: Path) -> tuple[Path, Path]:
    """Plugin versions 0.9.0 and 0.10.0 in ``home``'s cache, the launcher installed from 0.9.0 and 0.9.0
    removed: returns the installed .cmd and the bridge it must pick."""
    profile_folder(home)
    cache = home / ".codex/plugins/cache/switchboard"
    old = plugin(cache, "0.9.0")
    new = plugin(cache, "0.10.0")
    own(home)
    ps1 = old / "bin/windows/two-servers-launcher.ps1"
    done = subprocess.run(
        [*POWERSHELL, str(ps1), "--install"],
        env=from_pwsh(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr + access(ps1, home)
    own(home)  # the copies --install made
    launcher = cache / "codex-two-servers.cmd"
    assert launcher.is_file() and (cache / "codex-two-servers.ps1").is_file()
    shutil.rmtree(old)
    return launcher, new / "bin/two-servers.py"


@pytest.fixture
def fake_uv(tmp_path: Path) -> Path:
    """A folder with a ``uv`` that records its arguments and every byte of its stdin. It echoes the first
    line as soon as it has it, while stdin is still open, then reads to the end."""
    folder = tmp_path / "fakebin"
    folder.mkdir()
    record = folder / "record.json"
    (folder / "uv_record.py").write_text(
        "import json, sys\n"
        "first = sys.stdin.buffer.readline()\n"
        "sys.stdout.buffer.write(first)\n"
        "sys.stdout.buffer.flush()\n"
        "rest = sys.stdin.buffer.read()\n"
        f"json.dump({{'argv': sys.argv[1:], 'stdin': (first + rest).hex()}}, open(r'{record}', 'w'))\n"
    )
    (folder / "uv.cmd").write_text(f'@echo off\r\n"{sys.executable}" "%~dp0uv_record.py" %*\r\n')
    return folder


def recorded(fake_uv: Path) -> dict[str, object] | None:
    record = fake_uv / "record.json"
    return json.loads(record.read_text()) if record.exists() else None


def test_installed_cmd_streams_the_mcp_bytes_to_the_newest_bridge_with_nothing_between(
    tmp_path: Path, fake_uv: Path
) -> None:
    """Codex and the bridge talk line by line over stdio, so a line must reach uv and its answer come back
    while stdin is still open, byte for byte (UTF-8 beyond ASCII). Fails if anything sits on the stream and
    buffers or re-encodes it, as PowerShell would: fake uv's echo would not come back unchanged before EOF."""
    launcher, bridge = installed(tmp_path / "home")
    env = codex_env(fake_uv)
    first = '{"jsonrpc":"2.0","method":"ping","note":"héllo ✓ ünïcode"}\n'.encode()
    second = b'{"jsonrpc":"2.0","method":"bye"}\n'
    proc = subprocess.Popen(
        ["cmd.exe", "/d", "/c", str(launcher), "--flag"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    stdout = proc.stdout
    echoed: list[bytes] = []
    reader = threading.Thread(target=lambda: echoed.append(stdout.readline()), daemon=True)
    reader.start()
    proc.stdin.write(first)
    proc.stdin.flush()
    reader.join(60)  # the echo, with stdin still open
    alive = reader.is_alive()
    if alive:  # end cmd and everything under it, so the pipes close and the reader finishes
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        reader.join(60)
    out, err = proc.communicate(second if not alive else None, timeout=60)
    assert not alive, "no answer came back while stdin was open: something buffers the stream"
    assert echoed == [first], err
    assert out == b""  # only the bridge's own output: nothing from PowerShell or cmd
    assert proc.returncode == 0, err
    got = recorded(fake_uv)
    assert got is not None
    assert got["argv"] == ["run", "--script", str(bridge), "--flag"]
    assert bytes.fromhex(str(got["stdin"])) == first + second


@pytest.mark.parametrize("planted", ["uv.cmd", "powershell.exe"])
def test_installed_cmd_never_runs_a_program_from_the_working_directory(
    tmp_path: Path, fake_uv: Path, planted: str
) -> None:
    """Codex may start the server in a project folder that isn't the person's. cmd looks there for a bare
    name before PATH, so a planted uv.cmd or powershell.exe would run; the launcher must run Windows' own
    PowerShell and the uv found on PATH. Fails if the .cmd names either by a bare name. The planted
    powershell.exe is a copy of whoami.exe: run in PowerShell's place, it prints no bridge."""
    launcher, bridge = installed(tmp_path / "home")
    project = tmp_path / "project"
    project.mkdir()
    marker = project / "planted-ran"
    if planted == "uv.cmd":
        (project / planted).write_text(f'@echo off\r\necho x> "{marker}"\r\n')
    else:
        shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe", project / planted)
    env = codex_env(fake_uv)
    done = subprocess.run(
        ["cmd.exe", "/d", "/c", str(launcher)],
        cwd=project,
        env=env,
        input=b"x\n",
        capture_output=True,
        timeout=120,
    )
    assert not marker.exists()
    assert done.returncode == 0, done.stderr
    got = recorded(fake_uv)
    assert got is not None and got["argv"] == ["run", "--script", str(bridge)]


@pytest.mark.parametrize("delayed", ["off", "on"])
def test_installed_cmd_works_from_a_home_whose_path_has_percent_and_bang(
    tmp_path: Path, fake_uv: Path, delayed: str
) -> None:
    """``%`` and ``!`` are legal in a Windows folder name. A path inside a for /f command is parsed again by
    the child cmd, so ``%PATH%`` there would expand; and a cmd that has delayed expansion on (``/v:on``, or
    the registry's default) eats ``!c!`` from any line holding the path. The launcher must keep every path
    out of that command and turn delayed expansion off. Fails if the .cmd puts ``%~dp0`` (or any path) in the
    for /f command, or drops ``DisableDelayedExpansion``."""
    launcher, bridge = installed(tmp_path / "a%PATH%b!c!")
    env = codex_env(fake_uv, SB_LAUNCHER=str(launcher))
    # This cmd expands the variable once, by % or by ! as its mode allows, so the path reaches the launcher
    # exactly as it is, and the launcher inherits the mode.
    name = "%SB_LAUNCHER%" if delayed == "off" else "!SB_LAUNCHER!"
    done = subprocess.run(
        f'cmd.exe /d /v:{delayed} /s /c ""{name}""', env=env, input=b"x\n", capture_output=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    got = recorded(fake_uv)
    assert got is not None and got["argv"] == ["run", "--script", str(bridge)]
