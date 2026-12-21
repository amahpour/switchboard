"""The two-servers bridge keeps a stable path across plugin updates (§49.19, #1206; as §49.11, #665).

The launcher is installed once beside the versioned cache and picks the newest checked version on every run,
so ``config.toml`` never names a version. Under ``sh`` it runs ``uv run --script <bridge>``; the PowerShell
one only prints the chosen bridge's path, since the cmd launcher runs uv itself and PowerShell must never sit
on the MCP stream (the real cmd.exe run is ``tests/windows/test_two_servers_launcher.py``)."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from conftest import child_env
from test_agent_plugins import CURRENT_IMPL, PWSH, impl  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def cache(tmp_path: Path, impl: str) -> Path:  # noqa: F811
    """An owned cache, independent of a real harness home."""
    base = tmp_path.resolve() / "home with spaces/.codex/plugins/cache/switchboard"
    base.mkdir(parents=True)
    return base


@pytest.fixture
def fake_uv(tmp_path: Path) -> Path:
    """A ``uv`` that records its arguments and the first line of its stdin, then echoes that line."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' "$@" >"$0.args"\nIFS= read -r line\n'
        'printf \'%s\\n\' "$line" >"$0.stdin"\n'
        "printf '%s\\n' \"$line\"\n"
    )
    uv.chmod(0o755)
    return bin_dir


def version(cache: Path, number: str) -> Path:
    plugin = cache / "switchboard" / number
    shutil.copytree(ROOT / "plugins/codex", plugin)
    manifest = plugin / ".codex-plugin/plugin.json"
    data = json.loads(manifest.read_text())
    data["version"] = number
    manifest.write_text(json.dumps(data))
    (plugin / "bin/two-servers.py").write_text(f"# bridge {number}\n")
    # copytree preserves the checkout's shared developer modes; installed fixtures are private to this user.
    for path in [plugin, *plugin.rglob("*")]:
        path.chmod(0o755 if path.is_dir() or path.suffix == "" else 0o644)
    return plugin


def run(
    script: Path, *args: str, stdin: str = "", path: Path | None = None, **extra: str
) -> subprocess.CompletedProcess[str]:
    sh = CURRENT_IMPL[0] == "sh"
    argv = ["sh", str(script)] if sh else [PWSH, "-NoProfile", "-File", str(script)]
    env = child_env(**extra)
    if path is not None:
        env["PATH"] = f"{path}:{env['PATH']}"
    return subprocess.run(argv + list(args), env=env, input=stdin, capture_output=True, text=True, timeout=30)


def source(plugin: Path) -> Path:
    return plugin / (
        "bin/two-servers-launcher" if CURRENT_IMPL[0] == "sh" else "bin/windows/two-servers-launcher.ps1"
    )


def stable(cache: Path) -> Path:
    return cache / ("codex-two-servers" if CURRENT_IMPL[0] == "sh" else "codex-two-servers.ps1")


def chosen(result: subprocess.CompletedProcess[str], fake_uv: Path) -> str | None:
    """The bridge the run chose: uv's last argument (sh), or what follows ``|`` in the one line printed
    (PowerShell prints ``<uv>|<bridge>``, and the uv must be the one on PATH)."""
    if CURRENT_IMPL[0] != "sh":
        line = result.stdout.strip()
        if not line:
            return None
        uv, _, bridge = line.rpartition("|")
        assert not uv or Path(uv).parent == fake_uv
        return bridge
    args = Path(f"{fake_uv / 'uv'}.args")
    return args.read_text().splitlines()[-1] if args.exists() else None


def test_stable_launcher_follows_numeric_updates_after_original_version_is_removed(
    cache: Path, fake_uv: Path
) -> None:
    """The configured command stays put and selects 0.10.0 over 0.9.0 without the old plugin."""
    old = version(cache, "0.8.0")
    installed = run(source(old), "--install")
    assert installed.returncode == 0, installed.stderr
    assert stable(cache).is_file()
    assert str(cache / "codex-two-servers") in installed.stdout or CURRENT_IMPL[0] != "sh"
    version(cache, "0.9.0")
    new = version(cache, "0.10.0")
    shutil.rmtree(old)
    result = run(stable(cache), stdin="hello\n", path=fake_uv)
    assert result.returncode == 0, result.stderr
    assert chosen(result, fake_uv) == str(new / "bin/two-servers.py")


@pytest.mark.parametrize("unsafe", ["link", "writable", "manifest", "prerelease"])
def test_launcher_skips_unsafe_or_unidentified_cache_entries(cache: Path, fake_uv: Path, unsafe: str) -> None:
    """A newer entry cannot redirect execution through a link, shared write access or false identity."""
    old = version(cache, "0.8.0")
    assert run(source(old), "--install").returncode == 0
    new = version(cache, "0.9.0" if unsafe != "prerelease" else "9.0.0-evil")
    if unsafe == "link":
        target = new / "bin/two-servers.py"
        saved = cache / "outside-bridge"
        target.rename(saved)
        target.symlink_to(saved)
    elif unsafe == "writable":
        new.chmod(0o777)
    elif unsafe == "manifest":
        (new / ".codex-plugin/plugin.json").write_text('{"name":"other","version":"0.9.0"}')
    result = run(stable(cache), stdin="x\n", path=fake_uv)
    assert result.returncode == 0, result.stderr
    assert chosen(result, fake_uv) == str(old / "bin/two-servers.py")


def test_manifest_version_must_match_the_folder(cache: Path, fake_uv: Path) -> None:
    """A folder named 0.9.0 whose manifest says another version is not trusted."""
    old = version(cache, "0.8.0")
    assert run(source(old), "--install").returncode == 0
    new = version(cache, "0.9.0")
    manifest = new / ".codex-plugin/plugin.json"
    manifest.write_text(manifest.read_text().replace('"0.9.0"', '"0.9.1"'))
    result = run(stable(cache), stdin="x\n", path=fake_uv)
    assert chosen(result, fake_uv) == str(old / "bin/two-servers.py")


def test_launcher_ignores_environment_redirects_and_fails_closed_without_a_bridge(
    cache: Path, fake_uv: Path
) -> None:
    """No environment variable supplies a cache; with no checked version it exits 1 with one line, no uv."""
    old = version(cache, "0.8.0")
    assert run(source(old), "--install").returncode == 0
    elsewhere = cache.parent / "attacker"
    version(elsewhere, "99.0.0")
    shutil.rmtree(old)
    result = run(
        stable(cache),
        stdin="x\n",
        path=fake_uv,
        CODEX_HOME=str(elsewhere),
        SWITCHBOARD_PLUGIN_ROOT=str(elsewhere),
        HOME=str(elsewhere),
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert len(result.stderr.strip().splitlines()) == 1
    assert "no checked switchboard bridge" in result.stderr
    assert not Path(f"{fake_uv / 'uv'}.args").exists()


def test_installation_refuses_a_shared_or_linked_cache(cache: Path) -> None:
    """Installing a stable executable must not write through a shared cache or a planted launcher link."""
    old = version(cache, "0.8.0")
    victim = cache / "victim"
    victim.write_text("unchanged")
    stable(cache).symlink_to(victim)
    assert run(source(old), "--install").returncode != 0
    assert victim.read_text() == "unchanged"
    stable(cache).unlink()
    cache.chmod(0o777)
    assert run(source(old), "--install").returncode != 0


def test_installed_launcher_is_private_and_passes_stdin_and_arguments_to_uv(
    cache: Path, fake_uv: Path
) -> None:
    """The installed copy is mode 700; uv gets ``run --script <bridge>`` plus our arguments, and the MCP
    stream's bytes reach it untouched (sh only: the PowerShell one never runs the bridge)."""
    old = version(cache, "0.8.0")
    assert run(source(old), "--install").returncode == 0
    if CURRENT_IMPL[0] != "sh":
        pytest.skip("the PowerShell launcher only prints the path")
    assert stat.S_IMODE(stable(cache).stat().st_mode) == 0o700
    line = '{"jsonrpc":"2.0","method":"ping","x":"é \\u00e9"}'
    result = run(stable(cache), "--flag", "two words", stdin=line + "\n", path=fake_uv)
    assert result.returncode == 0, result.stderr
    assert result.stdout == line + "\n"
    assert Path(f"{fake_uv / 'uv'}.stdin").read_text() == line + "\n"
    assert Path(f"{fake_uv / 'uv'}.args").read_text().splitlines() == [
        "run",
        "--script",
        str(old / "bin/two-servers.py"),
        "--flag",
        "two words",
    ]
