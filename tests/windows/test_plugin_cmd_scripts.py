"""The plugins' Windows .cmd scripts on real cmd.exe and PowerShell 5.1 (§49.4, §49.11, §11, #1217).

cmd.exe looks in the working directory, which is the project a person opened, before PATH. Each script must
therefore start Windows' own PowerShell by its full path, so a ``powershell.exe`` a repository ships never
runs;
and each PowerShell script that checks ownership with Get-Acl must work when started from a PowerShell 7
terminal, whose module path Windows PowerShell inherits. Run with --confcutdir=tests/windows; CI's Windows job
only. The same rules for every .cmd under plugins/ are held statically by
tests/unit/test_windows_cmd_static.py."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from windows_helpers import POWERSHELL, codex_env, from_pwsh, own, own_powershell, profile_folder

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows")

ROOT = Path(__file__).resolve().parents[2]
CLAUDE = ROOT / "plugins/claude/bin"
CODEX = ROOT / "plugins/codex/bin"
# Every .cmd that starts powershell.exe, with the arguments to start it with. A hook's .cmd may fail for
# other reasons here (no server, no session): all that matters is which powershell.exe it started.
SCRIPTS = [
    pytest.param(CLAUDE / "headers.cmd", ["{data}"], id="claude-headers"),
    pytest.param(CLAUDE / "headers.cmd", ["{data}", "2"], id="claude-headers-second"),
    pytest.param(CLAUDE / "listen.cmd", [], id="claude-listen"),
    pytest.param(CLAUDE / "meeting-host.cmd", ["status"], id="claude-meeting-host"),
    pytest.param(CLAUDE / "session.cmd", [], id="claude-session"),
    pytest.param(CODEX / "approval.cmd", [], id="codex-approval"),
    pytest.param(CODEX / "headers.cmd", ["{data}"], id="codex-headers"),
    pytest.param(CODEX / "headers-launcher.cmd", [], id="codex-headers-launcher"),
    pytest.param(CODEX / "meeting-host.cmd", ["status"], id="codex-meeting-host"),
]


def whoami_text() -> str:
    done = subprocess.run(["whoami"], capture_output=True, text=True, check=True)
    return done.stdout.strip().lower()


def quiet_env(data: Path) -> dict[str, str]:
    """A person's own Windows PowerShell environment, with no switchboard or plugin setting, so a hook has no
    server to reach and ends at once."""
    env = {
        k: v
        for k, v in own_powershell().items()
        if not k.upper().startswith(("SWITCHBOARD_", "CLAUDE_", "CODEX_"))
    }
    env["CLAUDE_PLUGIN_DATA"] = str(data)
    env["SWITCHBOARD_PLUGIN_DATA"] = str(data)
    return env


@pytest.mark.parametrize(("script", "args"), SCRIPTS)
def test_cmd_never_runs_a_powershell_exe_from_the_working_directory(
    tmp_path: Path, script: Path, args: list[str]
) -> None:
    """A repository can ship a ``powershell.exe`` at its root, and the harness runs these scripts there. cmd
    searches the working directory before PATH, so a bare ``powershell.exe`` in the .cmd would run it,
    with the person's rights, at session start. The planted program is a copy of whoami.exe: run in
    PowerShell's place it prints the account's name. Fails if the .cmd names powershell.exe without its
    full path. The script may fail for another reason (no server, no cache); that is fine, only what ran
    is checked."""
    project = tmp_path / "project"
    project.mkdir()
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe", project / "powershell.exe")
    data = tmp_path / "data"
    data.mkdir()
    argv = [a.replace("{data}", str(data)) for a in args]
    done = subprocess.run(
        f'cmd.exe /d /s /c ""{script}" {" ".join(argv)}"',
        cwd=project,
        env=quiet_env(data),
        input=b"",
        capture_output=True,
        timeout=120,
    )
    shown = (done.stdout + done.stderr).decode("utf-8", "replace").lower()
    assert whoami_text() not in shown, "the powershell.exe in the working directory ran"


@pytest.mark.parametrize(
    ("script", "args"),
    [
        pytest.param(CLAUDE / "headers.cmd", ["{data}"], id="claude"),
        pytest.param(CODEX / "headers.cmd", ["{data}"], id="codex"),
    ],
)
def test_headers_helper_makes_its_key_when_started_from_powershell_7(
    tmp_path: Path, script: Path, args: list[str]
) -> None:
    """The headers helper checks that the key file is private with Get-Acl. Started from a PowerShell 7
    terminal, Windows PowerShell inherits its module path and cannot load Get-Acl; the helper then falls
    back to sending no key, and Codex or Claude Code cannot reach the server. Here the process that
    starts cmd is this test's, as Codex's or Claude Code's is. Fails if the script doesn't set its own
    module path: the answer has no X-Switchboard-Listener."""
    data = tmp_path / "data"
    data.mkdir()
    done = subprocess.run(
        f'cmd.exe /d /s /c ""{script}" {args[0].format(data=data)}"',
        env=from_pwsh(),
        input=b"",
        capture_output=True,
        timeout=120,
    )
    out = done.stdout.decode("utf-8", "replace")
    assert "X-Switchboard-Listener" in out, out + done.stderr.decode("utf-8", "replace")


def test_installed_codex_headers_launcher_reaches_the_versioned_helper_from_powershell_7(
    tmp_path: Path,
) -> None:
    """The Codex headers launcher is the one people hit: its Safe check reads every folder up the cache with
    Get-Acl, and with no module path of its own every version fails the check, so it prints ``{}`` from None
    and Codex has no headers. Installs it (run from PowerShell 7's environment, as a person does by hand),
    runs the installed codex-headers.cmd from that environment too, and shows the versioned headers.ps1 ran,
    which here prints its own version."""
    home = tmp_path / "home"
    profile_folder(home)
    cache = home / ".codex/plugins/cache/switchboard"
    plugin = cache / "switchboard" / "0.9.0"
    shutil.copytree(ROOT / "plugins/codex", plugin)
    manifest = plugin / ".codex-plugin/plugin.json"
    data = json.loads(manifest.read_text())
    data["version"] = "0.9.0"
    manifest.write_text(json.dumps(data))
    (plugin / "bin/windows/headers.ps1").write_text("Write-Output 'versioned helper 0.9.0'\r\n")
    own(home)
    ps1 = plugin / "bin/windows/headers-launcher.ps1"
    done = subprocess.run(
        [*POWERSHELL, str(ps1), "--install"],
        env=from_pwsh(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    own(home)  # the copies --install made
    launcher = cache / "codex-headers.cmd"
    ran = subprocess.run(
        ["cmd.exe", "/d", "/c", str(launcher)], env=from_pwsh(), capture_output=True, text=True, timeout=120
    )
    assert "versioned helper 0.9.0" in ran.stdout, ran.stdout + ran.stderr


def test_installed_codex_headers_launcher_never_runs_a_powershell_exe_from_the_working_directory(
    tmp_path: Path,
) -> None:
    """The installed copy of the launcher is what Codex's config names, and Codex runs it in the project.
    Fails if the installed .cmd names powershell.exe by its bare name: the planted whoami.exe would print the
    account's name."""
    home = tmp_path / "home"
    profile_folder(home)
    cache = home / ".codex/plugins/cache/switchboard"
    cache.mkdir(parents=True)
    own(home)
    shutil.copy(CODEX / "headers-launcher.cmd", cache / "codex-headers.cmd")
    project = tmp_path / "project"
    project.mkdir()
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe", project / "powershell.exe")
    done = subprocess.run(
        ["cmd.exe", "/d", "/c", str(cache / "codex-headers.cmd")],
        cwd=project,
        env=codex_env(project),
        capture_output=True,
        timeout=120,
    )
    shown = (done.stdout + done.stderr).decode("utf-8", "replace").lower()
    assert whoami_text() not in shown
