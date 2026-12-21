"""The installed two-servers launcher on real cmd.exe and PowerShell 5.1 (§49.19, #1206).

PowerShell must only pick the bridge's path: uv runs directly under cmd, so the MCP stream (stdin and
stdout) never passes through PowerShell. Run with --confcutdir=tests/windows; CI's Windows job only."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows")

ROOT = Path(__file__).resolve().parents[2]


def plugin(cache: Path, number: str) -> Path:
    dest = cache / "switchboard" / number
    shutil.copytree(ROOT / "plugins/codex", dest)
    manifest = dest / ".codex-plugin/plugin.json"
    data = json.loads(manifest.read_text())
    data["version"] = number
    manifest.write_text(json.dumps(data))
    (dest / "bin/two-servers.py").write_text(f"# bridge {number}\n")
    return dest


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
    # Order matters: a grant first, then /inheritance:r, left an inherit-only OWNER RIGHTS entry (CI run
    # 50748562490), so cut inheritance, grant the three, and remove OWNER RIGHTS by name.
    for change in (["/inheritance:r"], ["/grant:r", *grants], ["/remove:g", "*S-1-3-4"]):
        subprocess.run(["icacls", str(path), *change], check=True, capture_output=True)


def own(path: Path) -> None:
    """Give ``path`` and all in it to this account, as a person's own install is. CI's runner is elevated, and
    an elevated process makes files owned by BUILTIN\\Administrators, which the launcher refuses (as
    headers-launcher's check does): win_home.py's ``_token_sid`` has the same note."""
    subprocess.run(
        ["icacls", str(path), "/setowner", f"*{me()}", "/T", "/C", "/Q"], check=True, capture_output=True
    )


def access(leaf: Path, top: Path) -> str:
    """The owner and access of each folder from ``leaf`` up to ``top``, for a failure's message."""
    lines = []
    for p in [leaf, *leaf.parents]:
        acl = subprocess.run(["icacls", str(p)], capture_output=True, text=True).stdout
        lines.append(acl.strip())
        if p == top:
            break
    return "\n".join(lines)


def test_installed_cmd_launcher_runs_the_newest_bridge_with_stdin_untouched(tmp_path: Path) -> None:
    """``--install`` through the real .ps1, then the installed .cmd: fake uv gets ``run --script <newest>``
    and exactly the stdin line, and nothing from PowerShell reaches stdout."""
    home = tmp_path / "home"
    profile_folder(home)
    cache = home / ".codex/plugins/cache/switchboard"
    old = plugin(cache, "0.9.0")
    new = plugin(cache, "0.10.0")
    own(home)
    ps1 = old / "bin/windows/two-servers-launcher.ps1"
    base = {k: v for k, v in os.environ.items() if k not in {"SWITCHBOARD_AGENT_TOKEN"}}
    install = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ps1),
            "--install",
        ],
        env=base,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert install.returncode == 0, install.stderr + access(ps1, home)
    own(home)  # the copies --install made
    launcher = cache / "codex-two-servers.cmd"
    assert launcher.is_file() and (cache / "codex-two-servers.ps1").is_file()
    shutil.rmtree(old)

    fake = tmp_path / "fakebin"
    fake.mkdir()
    record = tmp_path / "record.json"
    (fake / "uv_record.py").write_text(
        "import json, sys\n"
        "line = sys.stdin.readline()\n"
        f"json.dump({{'argv': sys.argv[1:], 'stdin': line}}, open(r'{record}', 'w'))\n"
        "sys.stdout.write(line)\n"
    )
    (fake / "uv.cmd").write_text(f'@echo off\r\n"{sys.executable}" "%~dp0uv_record.py" %*\r\n')
    env = {**base, "PATH": f"{fake};{base['PATH']}"}
    line = '{"jsonrpc":"2.0","method":"ping"}\n'
    result = subprocess.run(
        ["cmd.exe", "/c", str(launcher), "--flag"],
        env=env,
        input=line,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr + access(launcher, home)
    assert result.stdout == line  # only the bridge's own output: nothing from PowerShell
    got = json.loads(record.read_text())
    assert got["argv"] == ["run", "--script", str(new / "bin/two-servers.py"), "--flag"]
    assert got["stdin"] == line
