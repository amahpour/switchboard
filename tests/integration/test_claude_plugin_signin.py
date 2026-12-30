"""Claude Code's plugin when the agent signed in through the browser and no token is typed (#488, #499,
DESIGN.md §49.11).

Claude Code keeps a browser sign-in's token to itself, so the plugin's scripts have none to send. Its MCP
server sends a header made by ``bin/headers`` (the sha256 of a listener key the script keeps in a file of the
plugin's data folder that only the user can read), the server learns the key over the signed-in connection,
and ``bin/listen`` and ``bin/session`` present the key. These tests run the three scripts as Claude Code runs
them, against stand-in servers for each answer and against a broker for the whole way, once for the ``sh``
scripts of Linux and macOS and once for their PowerShell twins of Windows (``impl``, under ``pwsh`` where it
is installed: the helper's Windows-only parts, its access list and its walk to Claude Code's pid, are checked
in ``test_claude_plugin_windows.py`` and were run on Windows itself for #499). What the server does with a
key is in ``test_listener_keys.py``."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import test_agent_plugins
from conftest import InProcBroker
from test_agent_plugins import (  # noqa: F401  (impl is a fixture)
    CLAUDE_PLUGIN,
    CURRENT_IMPL,
    HELPER_COMMAND,
    SESSION_1,
    TOKEN,
    Gateway,
    Stub,
    impl,
    listen_log,
    run_listen,
    run_session,
    script_run,
    skip_unless_pwsh,
)
from test_agents_http import make_token
from test_agents_http_claude import SESSION_2
from test_agents_http_wake import parked, participant, until
from test_listener_keys import SignedIn

from switchboard.broker import agent_tokens

KEY = "sbl_" + "0123456789abcdef" * 4
KEY_RE = re.compile(r"sbl_[0-9a-f]{64}")
HASH_RE = re.compile(r"[0-9a-f]{64}")
HEADER = "X-Switchboard-Listener"
VERSION_HEADER = "X-Switchboard-Plugin-Version"  # the plugin's own version, sent whatever else happens (#789)
UNKNOWN = '{"error": "unknown_key", "message": "the listener key was not accepted"}'
REVOKED = '{"error": "revoked", "message": "the listener key was not accepted"}'
REFUSED = '{"error": "unauthorized", "message": "an agent token is needed"}'
WRONG = '{"error": "wrong_session", "message": "the listener key is for another session"}'
TIMEOUT = '{"error": "timeout", "message": "nothing yet: listen again"}'  # the server's own 408
NOTHING = '{"error": "nothing", "message": "nothing to wake for"}'  # and its 409s
NOT_IDLE = '{"error": "not_idle", "status": "busy", "message": "busy: its next Stop listens"}'
PROXY_408 = "<html><body><h1>408 Request Timeout</h1></body></html>"  # a proxy's, before the key check
NO_TOKEN = ""  # nothing typed in the plugin's settings: the agent signed in through the browser
ME = os.getpid()  # Claude Code, as the scripts these tests start see it: the process that starts them


def run_headers(
    data: Path | str,
    *,
    root: Path = CLAUDE_PLUGIN,
    path: str | None = None,
    command: str = HELPER_COMMAND,
    via_shell: bool | None = None,
    connecting: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """The helper as Claude Code runs a headersHelper, in the implementation under test. ``sh``: the command
    in ``sh -c`` (Claude Code, here the test, is the shell's parent, or the script's when the shell runs a
    single command in place), the plugin's root and data folder filled in. ``pwsh``: ``headers.ps1`` with the
    data folder as its argument, which is what ``headers.cmd`` starts under ``cmd.exe`` on Windows. Claude
    Code gives it nothing else (not the plugin's settings, which is why a typed token goes in a header of its
    own). ``via_shell`` puts a shell that stays between the test and the script (``True``), or none
    (``False``); ``None`` is the default way. ``connecting`` is the address of the entry it is run for, which
    Claude Code names in ``CLAUDE_CODE_MCP_SERVER_URL`` (seen in 2.1.353, its variables filled in)."""
    sh = shutil.which("sh") or "/bin/sh"
    env = {"PATH": path if path is not None else os.environ["PATH"]}
    if connecting is not None:
        env["CLAUDE_CODE_MCP_SERVER_URL"] = connecting
    if CURRENT_IMPL[0] == "pwsh":
        argv, throwaway = script_run("headers", env)
        try:
            argv = [*argv, str(data)]
            if via_shell:
                argv = [sh, "-c", '"$@"; exit $?', "sh", *argv]
            return subprocess.run(
                argv, env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL
            )
        finally:
            if throwaway is not None:
                shutil.rmtree(throwaway, ignore_errors=True)
    cmd = command.replace("${CLAUDE_PLUGIN_ROOT}", root.as_posix()).replace(
        "${CLAUDE_PLUGIN_DATA}", str(data)
    )
    if via_shell is False:
        argv = [str(root / "bin" / "headers"), str(data)]
    else:
        argv = [sh, "-c", cmd + ("; exit $?" if via_shell else "")]
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)


def printed_hash(r: subprocess.CompletedProcess[str]) -> str:
    assert (r.returncode, r.stderr) == (0, ""), r
    headers = json.loads(r.stdout)
    headers.pop(VERSION_HEADER, None)  # a copy of bin/ alone has no manifest to read it from
    [(name, h)] = headers.items()
    assert name == HEADER and HASH_RE.fullmatch(h), r.stdout
    return str(h)


def plugin_version() -> str:
    """The version in the plugin's manifest, which the helper sends as a header of its own (§49.13)."""
    return str(json.loads((CLAUDE_PLUGIN / ".claude-plugin" / "plugin.json").read_text())["version"])


def only_the_version() -> str:
    """What the helper prints when it can make no key: no listener header, and still the plugin's version."""
    return json.dumps({VERSION_HEADER: plugin_version()}) + "\n"


def key_file(data: Path, owner: int = ME) -> Path:
    return data / f"listener-key-{owner}"


def ok_file(data: Path, owner: int = ME, slot: str = "") -> Path:
    """Where ``bin/listen`` keeps the last key the server accepted for a Claude Code's session (§49.11)."""
    return data / f"listener-keyok{slot}-{owner}"


def put_ok(data: Path, key: str, owner: int = ME, slot: str = "") -> Path:
    """What the listener leaves after an authenticated round: the key in a 0600 file of its own."""
    data.mkdir(parents=True, exist_ok=True)
    f = ok_file(data, owner, slot)
    f.write_text(key + "\n")
    f.chmod(0o600)
    return f


OLD = (
    "sbl_" + "fedcba9876543210" * 4
)  # a key the server accepted earlier; KEY is the newest, which it never learned
REFUSALS = {"unknown_key": (401, UNKNOWN), "revoked": (401, REVOKED), "wrong_session": (403, WRONG)}


def put_key(data: Path, key: str = KEY, owner: int = ME) -> Path:
    """What ``bin/headers`` leaves: the key in a 0600 file named for Claude Code's pid."""
    data.mkdir(parents=True, exist_ok=True)
    f = key_file(data, owner)
    f.write_text(key + "\n")
    f.chmod(0o600)
    return f


# ------------------------------------------------------------------------------------ the helper
@pytest.mark.usefixtures("impl")
def test_the_helper_makes_a_key_for_this_claude_code_and_prints_only_its_hash(tmp_path: Path) -> None:
    """Run as Claude Code runs it, the helper keeps a new key (``sbl_`` and 64 hex) in a file only the user
    can read (0600; on Windows an access list of the user alone, which the Windows tests check) named for
    Claude Code's pid and prints one header, the key's sha256, and nothing else: the key never leaves the
    machine in this output. A second run (the next connection) makes a new key in the same file and leaves no
    temporary file behind. Fails if the key is printed, is guessable or is readable by others."""
    data = tmp_path / "data"
    first = run_headers(data)
    h = printed_hash(first)
    f = key_file(data)
    key = f.read_text().strip()
    assert KEY_RE.fullmatch(key) and hashlib.sha256(key.encode()).hexdigest() == h
    assert key not in first.stdout and key not in first.stderr
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    again = run_headers(data)
    assert printed_hash(again) != h
    assert f.read_text().strip() != key and KEY_RE.fullmatch(f.read_text().strip())
    assert [p.name for p in data.iterdir()] == [f.name]


@pytest.mark.usefixtures("impl")
def test_the_helper_is_started_by_a_shell_or_directly_and_names_claude_codes_pid_all_ways(
    tmp_path: Path,
) -> None:
    """Claude Code runs a helper as ``sh -c <command>`` on Linux and macOS (seen in 2.1.307: claude, then the
    shell, then the script; a shell that runs one command may run it in place) and with ``cmd.exe`` on
    Windows (seen in 2.1.308: claude.exe, then cmd.exe, then the script), and the file must carry the pid its
    command hooks get as ``CLAUDE_PID``, which is Claude Code's own. The script takes the first ancestor that
    is not a shell, so a Claude Code that one day starts it with no shell in between, or with two, still
    names the same pid. Fails if the file is named for a shell."""
    for how, via_shell in (("default", None), ("a shell between", True), ("directly", False)):
        data = tmp_path / how
        printed_hash(run_headers(data, via_shell=via_shell))
        assert [p.name for p in data.iterdir()] == [f"listener-key-{ME}"], how


@pytest.mark.usefixtures("impl")
def test_the_helper_names_the_first_ancestor_that_is_not_a_shell(tmp_path: Path) -> None:
    """The pid in the file's name is the first ancestor that is not a shell, not the last one: a Claude Code
    started by a program of the user's (a supervisor, an editor, another Claude Code) has that program above
    it, and the file must still carry Claude Code's own pid. Checked by starting the helper from a Python
    process of its own, which is the ancestor to find, under the test. Fails if the file is named for the
    test (the program above) or for a shell."""
    data = tmp_path / "data"
    pidfile = tmp_path / "ancestor.pid"
    wrapper = (
        "import os, subprocess, sys\n"
        "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "sys.exit(subprocess.run(sys.argv[2:]).returncode)\n"
    )
    env = {"PATH": os.environ["PATH"]}
    if CURRENT_IMPL[0] == "pwsh":
        argv, throwaway = script_run("headers", env)
    else:
        argv, throwaway = [str(CLAUDE_PLUGIN / "bin" / "headers")], None
    try:
        r = subprocess.run(
            [sys.executable, "-I", "-c", wrapper, str(pidfile), *argv, str(data)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        if throwaway is not None:
            shutil.rmtree(throwaway, ignore_errors=True)
    printed_hash(r)
    ancestor = int(pidfile.read_text())
    assert ancestor != ME
    assert [p.name for p in data.iterdir()] == [f"listener-key-{ancestor}"]


@pytest.mark.usefixtures("impl")
def test_the_helper_removes_the_keys_of_claude_codes_that_have_gone(tmp_path: Path) -> None:
    """Each connection leaves a file, so the helper removes those of processes that no longer exist and
    keeps the live ones' and anything else in the folder. Fails if the folder fills with dead keys, or a
    live Claude Code's key is removed."""
    data = tmp_path / "data"
    data.mkdir()
    gone = subprocess.Popen(["sleep", "0"])
    gone.wait()
    alive = subprocess.Popen(["sleep", "60"])
    try:
        for pid in (gone.pid, alive.pid):
            put_key(data, owner=pid)
        (data / "listener-key-notapid").write_text("x")
        (data / "listen.log").write_text("x")
        printed_hash(run_headers(data))
        assert sorted(p.name for p in data.iterdir()) == sorted(
            [f"listener-key-{alive.pid}", f"listener-key-{ME}", "listener-key-notapid", "listen.log"]
        )
    finally:
        alive.kill()
        alive.wait()


def server_file(data: Path, owner: int = ME, slot: str = "") -> Path:
    """Where the helper says which switchboard the key beside it is for (§54)."""
    return data / f"listener-server{slot}-{owner}"


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize(
    ("connecting", "server"),
    [
        ("https://sb.example.com/mcp?via=plugin", "https://sb.example.com"),
        (
            "https://sb.example.com//mcp?via=plugin",
            "https://sb.example.com",
        ),  # a setting that ends in a slash
        ("https://example.com/team/mcp?via=plugin", "https://example.com/team"),
        ("http://127.0.0.1:8765/mcp", "http://127.0.0.1:8765"),
        ("/mcp?via=plugin", None),  # an entry whose address isn't set
        ("https://sb.example.com/$(id)/mcp?via=plugin", None),
        ("https://sb.example.com/\nhttps://evil.example.net/mcp", None),
        ("", None),
        (None, None),  # a Claude Code that doesn't say
    ],
)
def test_the_helper_says_beside_the_key_which_server_it_is_for(
    tmp_path: Path, connecting: str | None, server: str | None
) -> None:
    """Hosting a call takes the server's address from a command line, and the key is only for the server the
    helper made it for: so the helper writes that address, in a private file of its own (the key's file is
    read whole, by every version of the listener). With no address, or one with a character an address of
    ours never has, there is no such file. Fails if the file is missing or wrong, or in the key's."""
    data = tmp_path / "data"
    printed_hash(run_headers(data, connecting=connecting))
    assert KEY_RE.fullmatch(key_file(data).read_text().strip())
    f = server_file(data)
    if server is None:
        assert [p.name for p in data.iterdir()] == [key_file(data).name]
        return
    assert f.read_text() == server + "\n" and stat.S_IMODE(f.stat().st_mode) == 0o600
    assert sorted(p.name for p in data.iterdir()) == sorted([key_file(data).name, f.name])


@pytest.mark.usefixtures("impl")
def test_a_connection_to_another_server_leaves_nothing_of_the_last_ones(tmp_path: Path) -> None:
    """The address in the plugin's setting can change while Claude Code runs. The next connection's key is
    for the new one, so the old address and the last key the old server accepted go with it; connecting to
    the same one again keeps both. Fails if an old server's key could be taken for the new one's."""
    data = tmp_path / "data"
    one, two = "https://one.example.com/mcp?via=plugin", "https://two.example.com/mcp?via=plugin"
    printed_hash(run_headers(data, connecting=one))
    first = key_file(data).read_text()
    put_ok(data, OLD)
    printed_hash(run_headers(data, connecting=one))
    assert key_file(data).read_text() != first and ok_file(data).read_text() == OLD + "\n"
    assert server_file(data).read_text() == "https://one.example.com\n"
    printed_hash(run_headers(data, connecting=two))
    assert server_file(data).read_text() == "https://two.example.com\n" and not ok_file(data).exists()
    put_ok(data, OLD)
    printed_hash(run_headers(data))  # and one that names no server at all is for none we know
    assert [p.name for p in data.iterdir()] == [key_file(data).name]


@pytest.mark.usefixtures("impl")
def test_the_helper_replaces_a_link_planted_at_the_keys_name_and_never_follows_it(tmp_path: Path) -> None:
    """The key is written to a temporary file and renamed over its name, so a link someone planted there
    (to a file of the person's) is replaced and never written through. Fails if the file the link points
    at is changed."""
    data = tmp_path / "data"
    data.mkdir()
    victim = tmp_path / "victim"
    victim.write_text("precious")
    key_file(data).symlink_to(victim)
    printed_hash(run_headers(data))
    assert victim.read_text() == "precious"
    f = key_file(data)
    assert not f.is_symlink() and KEY_RE.fullmatch(f.read_text().strip())


@pytest.mark.usefixtures("impl")
def test_the_helper_works_with_spaces_and_an_apostrophe_in_the_folders_names(tmp_path: Path) -> None:
    """The command is quoted for ``sh`` and ``cmd.exe`` alike, so a plugin folder or a data folder with a
    space or an apostrophe in its name is no trouble (the plugin's own folder is checked for ``sh``, which
    starts the script by its path). Fails if either breaks the command."""
    root = tmp_path / "it's a plugin folder"
    shutil.copytree(CLAUDE_PLUGIN / "bin", root / "bin")
    data = tmp_path / "plugin data's folder"
    printed_hash(run_headers(data, root=root))
    assert key_file(data).is_file()


def tools_without(tmp_path: Path, *missing: str) -> str:
    """A PATH of links to the ordinary tools the helper uses, less the ones named."""
    bin_ = tmp_path / "tools"
    bin_.mkdir()
    for name in (
        "sh",
        "uname",
        "od",
        "tr",
        "cut",
        "sed",
        "mktemp",
        "mv",
        "chmod",
        "cat",
        "ps",
        "rm",
        "mkdir",
    ):
        if name not in missing and (found := shutil.which(name)):
            (bin_ / name).symlink_to(found)
    return str(bin_)


@pytest.mark.parametrize("why", ["unwritable", "relative", "none", "no hash tool", "windows"])
def test_the_helper_prints_an_empty_object_when_it_cant_make_a_key(tmp_path: Path, why: str) -> None:
    """Whatever stops it (a folder it can't write, a relative or no folder, a machine with no way to hash,
    Git Bash on Windows, where it can't find Claude Code's pid), it prints ``{}`` and exits 0, so the
    connection simply has no key and the scripts do nothing, as before: it never breaks the connection.
    Fails if it prints an error, a partial header or a code that makes Claude Code complain. (The ``sh``
    script; the PowerShell one is next.)"""
    data = tmp_path / "data"
    data.mkdir()
    path: str | None = None
    arg: Path | str = data
    if why == "unwritable":
        data.chmod(0o500)
    elif why == "relative":
        arg = "relative/folder"
    elif why == "none":
        arg = ""
    elif why == "no hash tool":
        path = tools_without(tmp_path, "sha256sum", "shasum", "openssl")
        for hasher in ("sha256sum", "shasum", "openssl"):  # not even one found elsewhere on the machine
            assert shutil.which(hasher, path=path) is None
    else:
        stub = tmp_path / "stub"
        stub.mkdir()
        (stub / "uname").write_text("#!/bin/sh\necho MSYS_NT-10.0\n")
        (stub / "uname").chmod(0o755)
        path = f"{stub}:{os.environ['PATH']}"
    try:
        r = run_headers(arg, path=path)
    finally:
        data.chmod(0o700)
    assert (r.returncode, r.stdout, r.stderr) == (0, only_the_version(), ""), r
    assert [p.name for p in data.iterdir()] == []


@pytest.fixture
def pwsh_only() -> Any:
    """For a test of the PowerShell helper alone: ``run_headers`` runs ``headers.ps1`` under ``pwsh``.
    Skipped where this run makes no PowerShell runs (``skip_unless_pwsh``)."""
    skip_unless_pwsh()
    CURRENT_IMPL[0] = "pwsh"
    yield
    CURRENT_IMPL[0] = "sh"


@pytest.mark.usefixtures("pwsh_only")
@pytest.mark.parametrize("why", ["unwritable", "relative", "a file where the folder should be"])
def test_the_powershell_helper_prints_an_empty_object_when_it_cant_make_a_key(
    tmp_path: Path, why: str
) -> None:
    """The same promise for the PowerShell helper: a folder it can't write, a relative one, a name that is a
    file already, and it prints ``{}`` and exits 0, never an error, a partial header or a leftover temporary
    file. Fails otherwise. (Run under pwsh, which fails the same ways on Linux and macOS as Windows
    PowerShell does on Windows.)"""
    data = tmp_path / "data"
    data.mkdir()
    arg: Path | str = data
    if why == "unwritable":
        data.chmod(0o500)
    elif why == "relative":
        arg = "relative/folder"
    else:
        arg = data / "afile"
        arg.write_text("x")
    try:
        r = run_headers(arg)
    finally:
        data.chmod(0o700)
    assert (r.returncode, r.stdout, r.stderr) == (0, only_the_version(), ""), r
    assert sorted(p.name for p in data.iterdir()) == (["afile"] if why.startswith("a file") else [])


@pytest.mark.usefixtures("pwsh_only")
def test_the_powershell_helper_without_an_argument_falls_back_to_the_profiles_cache(tmp_path: Path) -> None:
    """Started with no folder and no ``CLAUDE_PLUGIN_DATA``, it keeps the key in ``.cache/switchboard`` of the
    user's profile, as the ``sh`` one does with ``$HOME`` (never a shared folder like the temp folder, where
    another account could plant the name first). Fails if the key lands anywhere else."""
    home = tmp_path / "profile"
    home.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(home)}
    argv, _ = script_run("headers", env)
    r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    printed_hash(r)
    assert key_file(home / ".cache" / "switchboard").is_file()


def test_the_command_for_the_helper_runs_in_sh_and_names_the_plugins_own_folders() -> None:
    """The headersHelper is one command string that ``sh`` (Linux, macOS) and ``cmd.exe`` (Windows, which
    runs it under ``cmd.exe /d /s /c``, seen in Claude Code 2.1.308) both read the same way: the script's
    full path in double quotes, and the data folder in double quotes. Nothing else would do for both: ``;``
    does not separate commands in ``cmd.exe``, ``./`` is a switch there, and ``cmd.exe`` finds ``headers.cmd``
    for the path with no extension. Fails if the command changes, or the script isn't one a shell can
    start."""
    assert HELPER_COMMAND == '"${CLAUDE_PLUGIN_ROOT}/bin/headers" "${CLAUDE_PLUGIN_DATA}"'
    assert os.access(CLAUDE_PLUGIN / "bin" / "headers", os.X_OK)


# ----------------------------------------------------------------------------------- the listener
@pytest.mark.usefixtures("impl")
def test_the_listener_presents_the_key_with_or_without_a_typed_token(tmp_path: Path) -> None:
    """In the plugin the listener reads the key from its file and sends it as the bearer, for the one route it
    uses, whether or not a token is typed in the settings: the server records the key for the token the
    connection really used, which a typed one need not be (#1278). Fails if a typed token hides the key."""
    data = tmp_path / "data"
    put_key(data)
    for token in (NO_TOKEN, TOKEN):
        stub = Stub([(200, "a message")])
        try:
            r = run_listen(None, token, SESSION_1, url=stub.url, data=data)
        finally:
            stub.close()
        assert (r.returncode, r.stderr) == (2, "a message"), r
        [(method, path, headers, _)] = stub.requests
        assert (method, path) == ("POST", "/mcp/listen")
        assert headers["Authorization"] == f"Bearer {KEY}" and headers["X-Switchboard-Session"] == SESSION_1


def test_the_listener_keeps_the_key_and_the_token_off_every_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Other processes can read a command line, so the credential reaches ``curl`` on its stdin (``-K -``) and
    in no argument: not the key, not a token. Checked by putting a ``curl`` in front of the real one that
    records what it was given. Fails if either credential is ever an argument."""
    shim = tmp_path / "shim"
    shim.mkdir()
    real = shutil.which("curl")
    assert real is not None
    log = tmp_path / "argv.log"
    (shim / "curl").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{log}"\nexec "{real}" "$@"\n')
    (shim / "curl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}:{os.environ['PATH']}")
    data = tmp_path / "data"
    put_key(data)
    wake = (200, "a message")
    for token, replies in ((NO_TOKEN, [wake]), (TOKEN, [(401, UNKNOWN), wake])):
        stub = Stub(replies)  # a refused key, so that the typed token reaches curl too
        try:
            assert run_listen(None, token, SESSION_1, url=stub.url, data=data).returncode == 2
        finally:
            stub.close()
    seen = log.read_text()
    assert (
        "-K" in seen and KEY not in seen and TOKEN not in seen and "sbl_" not in seen and "sbat_" not in seen
    )


@pytest.mark.usefixtures("impl")
def test_a_listener_at_session_start_waits_for_the_helpers_key_file(tmp_path: Path) -> None:
    """Claude Code starts the SessionStart hooks and connects the server about together, so the helper may
    not have made the key yet. A listener at SessionStart waits for the file (up to a minute) and goes on
    with it. Fails if it gives up at once, as a Stop's does."""
    data = tmp_path / "data"
    data.mkdir()
    stub = Stub([(200, "woken before the first turn")])
    try:
        with ThreadPoolExecutor(1) as pool:
            run = pool.submit(
                run_listen,
                None,
                NO_TOKEN,
                SESSION_1,
                stub.url,
                None,
                None,
                data,
                None,
                None,
                "SessionStart",
                "resume",
            )
            assert not run.done()  # no key yet, so nothing has been asked of the server
            assert stub.requests == []
            put_key(data)
            r = run.result(30)
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (2, "woken before the first turn"), r


@pytest.mark.usefixtures("impl")
def test_a_listener_at_stop_does_not_wait_for_a_key_that_is_not_there(tmp_path: Path) -> None:
    """By the end of a turn the connection has long made its key, or there never will be one (an older
    Claude Code, a machine that can't make it), so a Stop's listener ends at once and says why in
    ``listen.log``, quietly: it asks nothing of the server and wakes nobody. Fails if it waits, asks, or
    wakes."""
    data = tmp_path / "data"
    data.mkdir()
    stub = Stub([(200, "never sent")])
    began = time.monotonic()
    try:
        r = run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data, grace_s=30)
    finally:
        stub.close()
    assert time.monotonic() - began < 10, "a Stop's listener waited for the key's file"
    assert (r.returncode, r.stderr, stub.requests) == (0, "", []), r
    [line] = listen_log(data)
    assert "status=nokey" in line and "no listener key" in line, line


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize(
    "held",
    ["sbl_short", "x" * 68, "sbl_" + "G" * 64, "sbl_" + "0" * 65, "sbat_" + "x" * 43, ""],
    ids=["too-short", "no-prefix", "non-hex-digits", "too-long", "agent-token-shape", "empty"],
)
def test_a_key_file_that_doesnt_hold_a_key_is_no_key(tmp_path: Path, held: str) -> None:
    """The file is read as input: only ``sbl_`` and 64 hex are sent, and a file of anything else (a token
    someone put there, a half-written file) is no key at all, so nothing is asked of the server. Fails if
    whatever is in the file goes to the server."""
    data = tmp_path / "data"
    put_key(data, held)
    stub = Stub([(200, "never sent")])
    try:
        r = run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data)
    finally:
        stub.close()
    assert (r.returncode, r.stderr, stub.requests) == (0, "", []), r


@pytest.mark.usefixtures("impl")
def test_a_listener_at_session_start_asks_again_while_the_server_doesnt_know_the_key(tmp_path: Path) -> None:
    """The signed-in connection's first request, which tells the server about the key, can come a moment
    after a resumed session's listener (answered 401 ``unknown_key``): the listener asks again, as a first
    round each time, and goes on to wait and to wake when the server knows the key. Fails if one refusal
    ends it, or a retry passes for a later round."""
    data = tmp_path / "data"
    put_key(data)
    stub = Stub([(401, UNKNOWN), (401, UNKNOWN), (200, "now it is known")])
    try:
        r = run_listen(
            None, NO_TOKEN, SESSION_1, url=stub.url, data=data, event="SessionStart", source="resume"
        )
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (2, "now it is known"), r
    assert stub.again == ["0", "0", "0"]
    assert listen_log(data) == []


@pytest.mark.usefixtures("impl")
def test_a_listener_gives_up_quietly_on_a_key_the_server_never_learns(tmp_path: Path) -> None:
    """A person who never signed in has a key the server never hears of. At SessionStart the listener asks
    again for the grace it has (here 2 s, a minute in the plugin), then ends: logged, and no wake, because
    nobody asked this session to be woken, and a wake would start a turn in a session that did nothing.
    A Stop's listener doesn't ask twice. Fails if it wakes the model, never ends, or leaves no line."""
    data = tmp_path / "data"
    put_key(data)
    stub = Stub([(401, UNKNOWN)] * 50)
    try:
        r = run_listen(
            None,
            NO_TOKEN,
            SESSION_1,
            url=stub.url,
            data=data,
            event="SessionStart",
            source="startup",
            grace_s=2,
        )
        assert (r.returncode, r.stderr) == (0, ""), r
        assert 2 <= len(stub.requests) < 10
        [line] = listen_log(data)
        assert "status=401" in line and "unknown_key" in line, line
        stub.requests.clear()
        r = run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data)  # a Stop's
        assert (r.returncode, r.stderr, len(stub.requests)) == (0, "", 1), r
    finally:
        stub.close()


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("event,source", [("SessionStart", "startup"), ("Stop", "")])
def test_a_listener_that_no_key_works_for_asks_for_a_minute_then_wakes_the_session_once(
    tmp_path: Path, event: str, source: str
) -> None:
    """This Claude Code had a key the server accepted (it is recorded), and the server no longer knows it
    (it aged out, or the server lost it), so no key works. A Stop's listener as much as a SessionStart's asks
    again every second for the grace it has (here 2 s, a minute in the plugin: the connection's own request
    may claim a new key a moment later), then wakes the session once, in a notice that says switchboard
    didn't recognize the key and to reconnect it in Claude Code; the same refusal at the next one is logged
    and quiet. Fails if the session goes deaf without a word (#436: the 3-day sweep then removed such
    sessions from their rooms), or is woken at every Stop."""
    data = tmp_path / "data"
    put_key(data)
    put_ok(data, KEY)
    stub = Stub([(401, UNKNOWN)] * 50)
    try:
        r = run_listen(
            None, NO_TOKEN, SESSION_1, url=stub.url, data=data, event=event, source=source, grace_s=2
        )
        assert r.returncode == 2, r
        assert "didn't recognize its listener key" in r.stderr and "Reconnect" in r.stderr, r.stderr
        assert "/mcp, choose switchboard, then Reconnect, or Authenticate if it asks" in r.stderr, r.stderr
        assert KEY not in r.stderr and KEY not in (data / "listen.log").read_text()
        assert 2 <= len(stub.requests) < 10
        assert set(stub.again) == {"0"}  # never past its first round
        [line] = listen_log(data)
        assert "status=401" in line and "unknown_key" in line, line
        stub.requests.clear()
        r = run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data, grace_s=2)  # the next Stop
        assert (r.returncode, r.stderr) == (0, ""), r
        assert len(stub.requests) >= 2  # it asked again, and said nothing: the notice is once
    finally:
        stub.close()


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("why", list(REFUSALS))
def test_a_recorded_key_the_server_refuses_too_is_no_key_that_works(tmp_path: Path, why: str) -> None:
    """The newest key is unknown and the recorded one is refused (unknown, revoked, or for another session):
    no key works, so the listener tells the session once, as it does for no recorded key, and the newest's
    refusal is what it logs. Fails if a recorded key's refusal is taken for a working key, or hides the
    notice."""
    data = tmp_path / "data"
    put_key(data)
    put_ok(data, OLD)
    stub = Stub([(401, UNKNOWN), REFUSALS[why]] * 30)
    try:
        r = run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data, grace_s=1)
    finally:
        stub.close()
    assert r.returncode == 2 and "didn't recognize its listener key" in r.stderr, r
    assert [req[2]["Authorization"] for req in stub.requests[:2]] == [f"Bearer {KEY}", f"Bearer {OLD}"]
    assert "unknown_key" in listen_log(data)[-1]


@pytest.mark.usefixtures("impl")
def test_the_notice_is_told_again_after_an_authenticated_round(tmp_path: Path) -> None:
    """The once-only marker is cleared by any round the server authenticated, not only by a wake, so a later
    outage is told too: refusal (told), the same refusal (quiet), a round the server answered (here 409),
    the refusal (told again), for a Claude Code that had a working key (it is recorded). Fails if the marker
    outlives a working listener, which would leave the next outage silent, or isn't there to keep the same
    refusal from waking the session at every Stop."""
    data = tmp_path / "data"
    put_key(data)
    put_ok(data, KEY)
    results = []
    for answer in (UNKNOWN, UNKNOWN, None, UNKNOWN):
        stub = Stub([(401, UNKNOWN)] * 20 if answer else [(409, NOTHING)])
        try:
            r = run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data, grace_s=1)
        finally:
            stub.close()
        results.append(r.returncode)
    assert results == [2, 0, 0, 2]


@pytest.mark.usefixtures("impl")
def test_a_stop_listener_whose_newest_key_is_unknown_parks_with_the_recorded_key(tmp_path: Path) -> None:
    """A reconnect that never reached the server left a newest key it never learned, but the last key it
    accepted is recorded: in the same round the listener tries that one, and (as a Stop's listener, a first
    round) parks and wakes with it. Fails if the 401 ends or delays the listener, or the recorded key isn't
    the one that is presented second."""
    data = tmp_path / "data"
    put_key(data)
    put_ok(data, OLD)
    stub = Stub([(401, UNKNOWN), (200, "woken by the recorded key")])
    try:
        r = run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data)
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (2, "woken by the recorded key"), r
    assert [req[2]["Authorization"] for req in stub.requests] == [f"Bearer {KEY}", f"Bearer {OLD}"]
    assert stub.again == ["0", "0"] and listen_log(data) == []
    assert ok_file(data).read_text().strip() == OLD


@pytest.mark.usefixtures("impl")
def test_a_recorded_key_wakes_an_idle_session_at_a_broker_that_never_learned_the_newest_key(
    build: InProcBroker, tmp_path: Path
) -> None:
    """The whole way: the connection's key is known to the broker and recorded, then a reconnect that never
    reached the broker leaves a newest key it has never heard of. The listener parks with the recorded key
    and an @mention wakes the session. Fails if a session with an unknown newest key goes deaf."""
    data = tmp_path / "plugin-data"
    claude, _token = signed_in(build, data)
    assert claude.call("join", room="#build", screen_name="claude-1")["ok"]
    claude.call("read", room="#build")
    pid = participant(build, "claude-1").id
    known = key_file(data).read_text().strip()
    put_ok(data, known)
    put_key(data, KEY)  # what a later reconnect that never reached the server leaves
    with ThreadPoolExecutor(1) as pool:
        waking = pool.submit(run_listen, build, NO_TOKEN, SESSION_1, data=data)
        until(lambda: parked(build, pid), timeout=30)
        build.call("human.say", {"room": "#build", "text": "@claude-1 still reachable"})
        r = waking.result(60)
    assert r.returncode == 2 and "still reachable" in r.stderr, r
    assert listen_log(data) == []


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize(
    "replies,kept",
    [
        pytest.param([(200, "a message")], True, id="200"),
        pytest.param([(408, TIMEOUT), (403, WRONG)], True, id="408"),
        pytest.param([(409, NOTHING)], True, id="409"),
        pytest.param([(409, NOT_IDLE)], True, id="409-not_idle"),
        pytest.param([(410, "[switchboard] it ended")], True, id="410"),
        pytest.param([(408, PROXY_408), (403, WRONG)], False, id="a-proxys-408"),
        pytest.param([(409, "Conflict")], False, id="a-proxys-409"),
        pytest.param([(401, UNKNOWN)], False, id="401-unknown_key"),
        pytest.param([(401, REVOKED)], False, id="401-revoked"),
        pytest.param([(403, WRONG)], False, id="403-wrong_session"),
        pytest.param([(502, ""), (403, WRONG)], False, id="a-proxys-5xx"),
        pytest.param([(0, ""), (403, WRONG)], False, id="a-dropped-connection"),
    ],
)
def test_the_key_is_recorded_only_after_the_server_authenticated_it(
    tmp_path: Path, replies: list[tuple[int, str]], kept: bool
) -> None:
    """The listener records the key it presented only when the answer shows the server checked it: a 200, a
    410, and a 408 or 409 with the server's own error word come after the key check; a 401, a 403, a proxy's
    408, 409 or 5xx and a dropped connection don't (#1126's review: a proxy may answer 408 itself). The
    file is the user's alone (0600), and it is made by a rename, so a link planted at its name is replaced
    and never followed. Fails if a key the server refused is recorded (a bad key would then stand in for
    the newest), or the file can be read by others or written through a link."""
    data = tmp_path / "data"
    put_key(data)
    target = tmp_path / "elsewhere"
    target.write_text("untouched")
    ok_file(data).symlink_to(target)
    stub = Stub(list(replies))
    try:
        run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data, grace_s=0)
    finally:
        stub.close()
    f = ok_file(data)
    assert target.read_text() == "untouched"
    if kept:
        assert not f.is_symlink() and f.read_text() == KEY + "\n"
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    else:
        assert f.is_symlink()  # left as it was: nothing recorded
    assert [p.name for p in data.iterdir() if p.name.startswith(".")] == []  # no temporary file left


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("moved", [True, False])
def test_a_listener_still_waiting_at_the_last_server_records_nothing_for_the_new_one(
    tmp_path: Path, moved: bool
) -> None:
    """A listener waits for minutes, so the plugin's address can change under it. What it was waiting for is
    then answered by the old server, and the key it presented is that one's: recorded now, it would stand
    beside the new server's address as the key that one accepted. With the address its own, it is recorded as
    before. Fails if the old server's key comes back once the helper has cleared it."""
    data = tmp_path / "data"
    stub = Stub([None, (403, WRONG)], release_reply=(408, TIMEOUT))
    try:
        printed_hash(run_headers(data, connecting=stub.url + "/mcp?via=plugin"))
        first = key_file(data).read_text()
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(run_listen, None, NO_TOKEN, SESSION_1, url=stub.url, data=data, grace_s=0)
            until(lambda: stub.requests, timeout=30)
            if moved:
                printed_hash(run_headers(data, connecting="https://two.example.com/mcp?via=plugin"))
            stub.release.set()
            waiting.result(60)
    finally:
        stub.close()
    assert len(stub.requests) == 2  # it heard the answer that would have recorded the key
    assert ok_file(data).exists() is not moved
    if not moved:
        assert ok_file(data).read_text() == first


@pytest.mark.usefixtures("impl")
def test_a_key_being_recorded_when_the_address_changes_never_stands_beside_the_new_one(
    tmp_path: Path,
) -> None:
    """The narrowest case: the listener has looked at the slot's address, which was its own, and the plugin
    connects to another server before the rename. A stand-in for ``mv`` waits there until the helper has run,
    and notes what stands at the recorded key's name just after the rename. Fails if the old server's key is
    there for a moment, beside the new server's address: hosting a call would send it to that one."""
    if CURRENT_IMPL[0] != "sh":
        pytest.skip("the PowerShell listener starts no program there to stand in for")
    data, tools = tmp_path / "data", tmp_path / "tools"
    tools.mkdir()
    paused, moved, seen = (tmp_path / name for name in ("paused", "moved", "seen"))
    (tools / "mv").write_text(f"""#!/bin/sh
real={shutil.which("mv")}
case "$*" in *{ok_file(data).name}) ;; *) exec "$real" "$@" ;; esac
: >'{paused}'
i=0
until [ -e '{moved}' ] || [ "$i" -ge 600 ]; do sleep 0.05; i=$((i + 1)); done
"$real" "$@"
code=$?
{{ cat '{server_file(data)}'; cat '{ok_file(data)}'; }} >'{seen}' 2>/dev/null
exit $code
""")
    (tools / "mv").chmod(0o755)
    two = "https://two.example.com"
    stub = Stub([(409, NOTHING)])
    try:
        printed_hash(run_headers(data, connecting=stub.url + "/mcp?via=plugin"))
        with ThreadPoolExecutor(1) as pool, pytest.MonkeyPatch.context() as mp:
            path = os.environ["PATH"]
            mp.setenv("PATH", f"{tools}:{path}")
            waiting = pool.submit(run_listen, None, NO_TOKEN, SESSION_1, url=stub.url, data=data, grace_s=0)
            until(paused.exists, timeout=30)
            printed_hash(run_headers(data, path=path, connecting=two + "/mcp?via=plugin"))
            moved.touch()
            waiting.result(60)
    finally:
        stub.close()
    assert seen.read_text() == two + "\n"  # the new address, and no key accepted by another server
    assert not ok_file(data).exists() and list(data.glob(".listener-keyok*")) == []


@pytest.mark.usefixtures("pwsh_only")
def test_the_powershell_listener_never_makes_a_key_file_again_once_it_was_taken_away(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PowerShell listener makes its file, makes it the user's alone, then writes the key in it, and the
    helper takes such a file away when the address changes. A copy of the script loses it just before the key
    is written. Fails if the key is written all the same: into a new file, with the folder's permissions."""
    plugin, data = tmp_path / "plugin", tmp_path / "data"
    shutil.copytree(CLAUDE_PLUGIN, plugin)
    script = plugin / "bin" / "windows" / "listen.ps1"
    private = "            MakePrivate $tmp\n"
    assert script.read_text().count(private) == 1
    script.write_text(script.read_text().replace(private, private + "            [IO.File]::Delete($tmp)\n"))
    monkeypatch.setattr(test_agent_plugins, "script_run", partial(script_run, plugin=plugin))
    put_key(data)
    stub = Stub([(409, NOTHING)])
    try:
        run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data, grace_s=0)
    finally:
        stub.close()
    assert len(stub.requests) == 1  # it heard the answer that has the key recorded
    assert not ok_file(data).exists() and list(data.glob(".listener-keyok*")) == []


@pytest.mark.usefixtures("impl")
def test_a_revoked_sign_in_wakes_the_session_once_and_says_to_sign_in_again(tmp_path: Path) -> None:
    """The server says ``revoked`` when the sign-in the key belongs to was revoked. That is the person's
    doing and the session should hear it, once, as it does for a refused token: the status and the error
    word, never the rest of the body, and what to do (sign in again with /mcp). The key is in neither the log
    nor the wake. Fails if the session goes deaf without a word, is told about it at every Stop, or the key
    is printed."""
    data = tmp_path / "data"
    put_key(data)
    stub = Stub([(401, REVOKED)])
    try:
        r = run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data)
    finally:
        stub.close()
    assert r.returncode == 2, r
    assert "401 (revoked)" in r.stderr and "/mcp" in r.stderr and "Authenticate" in r.stderr, r.stderr
    assert "agent token" not in r.stderr and "was not accepted" not in r.stderr
    assert KEY not in r.stderr and KEY not in (data / "listen.log").read_text()
    stub = Stub([(401, REVOKED)])
    try:
        again = run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data)
    finally:
        stub.close()
    assert (again.returncode, again.stderr) == (0, ""), again  # the same reason: logged, not told again


@pytest.mark.usefixtures("impl")
def test_a_key_for_another_session_is_logged_and_not_told(tmp_path: Path) -> None:
    """A key is for one session, so a round for another (the key's session was ended by /clear, and this
    listener is the old one's) is refused ``wrong_session``. That is ordinary and wakes nobody, but it is
    logged. A 403 from a proxy in front of the server, with no such word, is told like any unexpected status.
    Fails if the model is woken for the first, or the second goes unsaid."""
    data = tmp_path / "data"
    put_key(data)
    stub = Stub([(403, WRONG)])
    try:
        r = run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data)
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (0, ""), r
    assert "wrong_session" in listen_log(data)[-1]
    stub = Stub([(403, "<html>Sign in to the guest network</html>")])
    try:
        r = run_listen(None, NO_TOKEN, SESSION_1, url=stub.url, data=data)
    finally:
        stub.close()
    assert r.returncode == 2 and "403" in r.stderr and "guest network" not in r.stderr, r


@pytest.mark.usefixtures("impl")
def test_a_token_is_still_told_to_check_the_settings_not_to_sign_in(tmp_path: Path) -> None:
    """The refused-token message is the one it was for a typed token. Fails if the sign-in wording reaches a
    setup that has a token to check."""
    data = tmp_path / "data"
    data.mkdir()
    stub = Stub([(401, '{"error": "unauthorized", "message": "an agent token is needed"}')])
    try:
        r = run_listen(None, TOKEN, SESSION_1, url=stub.url, data=data)
    finally:
        stub.close()
    assert r.returncode == 2 and "Check the plugin settings" in r.stderr and "Authenticate" not in r.stderr, r


@pytest.mark.usefixtures("impl")
def test_the_listener_takes_the_newest_key_each_round(tmp_path: Path) -> None:
    """A reconnect makes a new key in the same file; the listener reads the file at every round, so a
    listener that has waited through one still presents a key the server knows. Fails if it keeps the key it
    started with."""
    data = tmp_path / "data"
    put_key(data, KEY)
    newer = "sbl_" + "fedcba9876543210" * 4
    stub = Stub([(408, TIMEOUT), (200, "the message")])
    try:
        with ThreadPoolExecutor(1) as pool:
            run = pool.submit(run_listen, None, NO_TOKEN, SESSION_1, stub.url, None, 10, data)
            until(lambda: len(stub.requests) == 1, timeout=30)
            put_key(data, newer)  # the listener sleeps a second after a round that ran out
            r = run.result(30)
    finally:
        stub.close()
    assert r.returncode == 2, r
    assert [req[2]["Authorization"] for req in stub.requests] == [f"Bearer {KEY}", f"Bearer {newer}"]


# --------------------------------------------------------------------------------- the session report
@pytest.mark.usefixtures("impl")
def test_the_session_script_presents_the_key_for_no_typed_token(tmp_path: Path) -> None:
    """The report of a session's start and end carries the key as the bearer, with the event and the
    session's id and nothing else, with a token typed or not (#1278). Fails if the key isn't used, or anything
    but the usual fields are sent."""
    data = tmp_path / "data"
    put_key(data)
    for token in (NO_TOKEN, TOKEN):
        stub = Stub([(200, "{}")])
        try:
            r = run_session(
                None, token, SESSION_1, "SessionEnd", url=stub.url, data=data, owner=ME, reason="logout"
            )
        finally:
            stub.close()
        assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), r
        [(method, path, headers, body)] = stub.requests
        assert (method, path) == ("POST", "/mcp/session")
        assert headers["Authorization"] == f"Bearer {KEY}"
        assert json.loads(body) == {
            "event": "SessionEnd",
            "session_id": SESSION_1,
            "source": "",
            "reason": "logout",
            "permission_mode": "",
        }


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize(
    "held",
    [None, "sbl_short", "x" * 68, "sbat_" + "x" * 43],
    ids=["no-file", "too-short", "no-prefix", "agent-token-shape"],
)
def test_the_session_script_sends_nothing_without_a_key_it_can_use(tmp_path: Path, held: str | None) -> None:
    """No key file, or one that holds anything but a key, and no token: the script exits 0 quietly and asks
    nothing of the server, as it did with no token before. Fails if it sends a request, or complains."""
    data = tmp_path / "data"
    data.mkdir()
    if held is not None:
        put_key(data, held)
    stub = Stub([(200, "{}")])
    try:
        r = run_session(None, NO_TOKEN, SESSION_1, "SessionEnd", url=stub.url, data=data, owner=ME)
    finally:
        stub.close()
    assert (r.returncode, r.stdout, r.stderr, stub.requests) == (0, "", "", []), r


@pytest.mark.usefixtures("impl")
def test_the_session_script_falls_back_to_the_recorded_key_when_the_newest_is_unknown(tmp_path: Path) -> None:
    """A SessionStart or SessionEnd report whose newest key the server doesn't know (401 ``unknown_key``)
    presents the recorded key at once, once, and its answer is used. No second try for another refusal
    (revoked), or for a recorded key that is the newest, when no token is typed. Fails if the report is lost
    to a key the server never learned, or the script asks more than twice."""
    data = tmp_path / "data"
    put_key(data)
    put_ok(data, OLD)
    stub = Stub([(401, UNKNOWN), (200, "context for the session")])
    try:
        r = run_session(None, NO_TOKEN, SESSION_1, "SessionStart", url=stub.url, data=data, owner=ME)
    finally:
        stub.close()
    assert (r.returncode, r.stdout, r.stderr) == (0, "context for the session\n", ""), r
    assert [req[2]["Authorization"] for req in stub.requests] == [f"Bearer {KEY}", f"Bearer {OLD}"]
    for held, token, first in (
        (OLD, NO_TOKEN, REVOKED),
        (KEY, NO_TOKEN, UNKNOWN),
    ):
        put_ok(data, held)
        stub = Stub([(401, first), (200, "never read")])
        try:
            r = run_session(None, token, SESSION_1, "SessionEnd", url=stub.url, data=data, owner=ME)
        finally:
            stub.close()
        assert (r.returncode, r.stdout, r.stderr, len(stub.requests)) == (0, "", "", 1), (held, token, first)
    stub = Stub([(401, UNKNOWN), (401, UNKNOWN), (200, "never read")])  # the recorded key refused too
    put_ok(data, OLD)
    try:
        r = run_session(None, NO_TOKEN, SESSION_1, "SessionEnd", url=stub.url, data=data, owner=ME)
    finally:
        stub.close()
    assert (r.returncode, r.stdout, r.stderr, len(stub.requests)) == (0, "", "", 2), r


@pytest.mark.usefixtures("impl")
def test_the_helper_removes_a_gone_claude_codes_recorded_key_and_keeps_a_live_ones(tmp_path: Path) -> None:
    """The recorded key goes with its Claude Code's key, and so does the server it is for: the helper removes
    ``listener-keyok-<pid>`` and ``listener-server-<pid>`` of a process that no longer exists, keeps a live
    one's, and leaves other slots' recorded keys and anything
    else alone. Fails if recorded keys pile up in the folder, or a live session's fallback is removed."""
    data = tmp_path / "data"
    data.mkdir()
    gone = subprocess.Popen(["sleep", "0"])
    gone.wait()
    alive = subprocess.Popen(["sleep", "60"])
    try:
        for pid in (gone.pid, alive.pid):
            put_key(data, owner=pid)
            put_ok(data, OLD, owner=pid)
            put_ok(data, OLD, owner=pid, slot="2")  # another slot's: not this helper's to remove
            for slot in ("", "2"):
                server_file(data, pid, slot).write_text("https://sb.example.com\n")
        put_ok(data, OLD, owner=ME)
        (data / "listener-keyok-notapid").write_text("x")
        printed_hash(run_headers(data))
        assert sorted(p.name for p in data.iterdir()) == sorted(
            [
                f"listener-key-{alive.pid}",
                f"listener-key-{ME}",
                f"listener-keyok-{alive.pid}",
                f"listener-keyok-{ME}",
                f"listener-keyok2-{alive.pid}",
                f"listener-keyok2-{gone.pid}",
                f"listener-server-{alive.pid}",
                f"listener-server2-{alive.pid}",
                f"listener-server2-{gone.pid}",
                "listener-keyok-notapid",
            ]
        )
        assert KEY_RE.fullmatch(ok_file(data).read_text().strip())  # the helper never rewrites a recorded key
    finally:
        alive.kill()
        alive.wait()


# ------------------------------------------------------------------------------- the whole way
@pytest.fixture
def build(broker: InProcBroker) -> InProcBroker:
    broker.call("room.create", {"name": "#build"})
    return broker


def signed_in(b: InProcBroker, data: Path, session: str = SESSION_1) -> tuple[SignedIn, str]:
    """A Claude Code whose helper just ran and whose connection is signed in: the connection carries the hash
    the helper printed, and its tokens' device is laptop."""
    token = make_token(b, "laptop")
    return SignedIn(b, token, session, header=printed_hash(run_headers(data))), token


@pytest.mark.usefixtures("impl")
def test_a_signed_in_claude_with_no_typed_token_is_woken_while_idle_and_goes_offline_when_it_quits(
    build: InProcBroker, tmp_path: Path
) -> None:
    """The whole way, with the real scripts and a broker: the helper's hash rides a signed-in connection, the
    session joins, and the listener, which has no token, wakes it with an @mention while it is idle; the
    session report then takes it offline. Fails if any link of the chain breaks: the claim, the key's
    session, the listener's door or the session route's."""
    data = tmp_path / "plugin-data"
    claude, _token = signed_in(build, data)
    assert claude.call("join", room="#build", screen_name="claude-1")["ok"]
    claude.call("read", room="#build")
    pid = participant(build, "claude-1").id
    with ThreadPoolExecutor(1) as pool:
        waking = pool.submit(run_listen, build, NO_TOKEN, SESSION_1, data=data)
        until(lambda: parked(build, pid), timeout=30)
        build.call("human.say", {"room": "#build", "text": "@claude-1 wake up"})
        r = waking.result(60)
    assert r.returncode == 2 and "wake up" in r.stderr, r
    r = run_session(build, NO_TOKEN, SESSION_1, "SessionEnd", data=data, owner=ME, reason="logout")
    assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), r
    until(lambda: participant(build, "claude-1").status == "offline")


@pytest.mark.usefixtures("impl")
def test_a_resumed_signed_in_claude_is_woken_before_its_first_turn_though_its_key_is_not_known_yet(
    build: InProcBroker, tmp_path: Path
) -> None:
    """#413's case with a sign-in: the listener of a resumed session starts as the connection does, and its
    first request reaches the server before the connection's first has told it the key (a real 401
    ``unknown_key``). It asks again, and once the signed-in connection has spoken it parks and an @mention
    wakes it, with no turn typed. Fails if the first refusal ends the listener."""
    data = tmp_path / "plugin-data"
    header = printed_hash(run_headers(data))
    token = make_token(build, "laptop")
    gw = Gateway(
        build, lambda: True, cuts=0
    )  # in front of the broker, to see each request the listener makes
    try:
        with ThreadPoolExecutor(1) as pool:
            waking = pool.submit(
                run_listen,
                None,
                NO_TOKEN,
                SESSION_1,
                gw.url,
                None,
                None,
                data,
                None,
                None,
                "SessionStart",
                "resume",
            )
            until(
                lambda: len(gw.again) >= 1, timeout=30
            )  # it asked, and the broker said it doesn't know the key
            claude = SignedIn(build, token, SESSION_1, header=header)  # the connection's first requests
            assert claude.call("join", room="#build", screen_name="claude-1")["ok"]
            claude.call("read", room="#build")
            pid = participant(build, "claude-1").id
            until(lambda: parked(build, pid), timeout=30)
            build.call("human.say", {"room": "#build", "text": "@claude-1 resumed and woken"})
            r = waking.result(60)
    finally:
        gw.close()
    assert r.returncode == 2 and "resumed and woken" in r.stderr, r
    assert len(gw.again) >= 2 and set(gw.again) == {"0"}, gw.again  # never past its first round
    assert listen_log(data) == []


@pytest.mark.usefixtures("impl")
def test_a_key_made_for_one_claude_code_wakes_no_other_session(build: InProcBroker, tmp_path: Path) -> None:
    """The key a Claude Code made is for its session: a listener of that Claude Code for any other session
    (the pid's file is the same) is refused and wakes nobody, and says so in the log. Fails if the key works
    for a session its connection never named."""
    data = tmp_path / "plugin-data"
    claude, _token = signed_in(build, data)
    assert claude.call("join", room="#build", screen_name="claude-1")["ok"]
    r = run_listen(build, NO_TOKEN, SESSION_2, data=data)
    assert (r.returncode, r.stderr) == (0, ""), r
    assert "status=403" in listen_log(data)[-1] and "wrong_session" in listen_log(data)[-1]


@pytest.mark.usefixtures("impl")
def test_a_revoked_sign_in_tells_the_idle_session_through_its_listener(
    build: InProcBroker, tmp_path: Path
) -> None:
    """The person revokes the sign-in in Settings. The idle session's listener, which holds only a key, is
    refused ``revoked`` and wakes the session once to say so. Fails if the session goes deaf quietly."""
    data = tmp_path / "plugin-data"
    token = build.on_loop(agent_tokens.make, build.state, None, "laptop", "alice")
    claude = SignedIn(build, token["token"], SESSION_1, header=printed_hash(run_headers(data)))
    assert claude.call("join", room="#build", screen_name="claude-1")["ok"]
    build.on_loop(agent_tokens.revoke, build.state, None, token["id"], "alice")
    r = run_listen(build, NO_TOKEN, SESSION_1, data=data)
    assert r.returncode == 2 and "401 (revoked)" in r.stderr and "Authenticate" in r.stderr, r


def test_the_helper_sends_the_plugins_version_with_the_key_hash_and_without_it(tmp_path: Path) -> None:
    """The plugin's version goes out as its own header, read from its manifest, next to the key hash, so the
    server can tell an old plugin from a new one (#789); the two tests above that print no key check it is
    still sent alone. Fails if the header is missing or isn't the manifest's version."""
    data = tmp_path / "data"
    r = run_headers(data)
    assert (r.returncode, r.stderr) == (0, ""), r
    got = json.loads(r.stdout)
    assert got[VERSION_HEADER] == plugin_version() and HASH_RE.fullmatch(got[HEADER]), r.stdout
    assert only_the_version() == json.dumps({VERSION_HEADER: plugin_version()}) + "\n"
    assert re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", plugin_version())


# ---------------------------------------------------------------------- a typed token and a sign-in (#1278)
def bearers(stub: Stub) -> list[str]:
    return [req[2]["Authorization"].removeprefix("Bearer ") for req in stub.requests]


@pytest.mark.usefixtures("impl")
def test_a_session_signed_in_as_another_device_than_the_typed_tokens_is_woken_and_goes_offline(
    build: InProcBroker, tmp_path: Path
) -> None:
    """The bug (#1278), the whole way: the connection is signed in as laptop, so the session is laptop's, and
    desktop's token is typed in the settings. The listener presents the key, which the server has for laptop:
    a mention wakes the session, and the session report takes it offline. Fails if the typed token is
    presented first: desktop has no such session, so the listener ends without a word and nobody is told."""
    data = tmp_path / "plugin-data"
    claude, _token = signed_in(build, data)
    typed = make_token(build, "desktop")
    assert claude.call("join", room="#build", screen_name="claude-1")["ok"]
    claude.call("read", room="#build")
    pid = participant(build, "claude-1").id
    with ThreadPoolExecutor(1) as pool:
        waking = pool.submit(run_listen, build, typed, SESSION_1, data=data)
        until(lambda: waking.done() or parked(build, pid), timeout=30)
        assert not waking.done(), (waking.result(), listen_log(data))
        build.call("human.say", {"room": "#build", "text": "@claude-1 wake up"})
        r = waking.result(60)
    assert r.returncode == 2 and "wake up" in r.stderr, r
    r = run_session(build, typed, SESSION_1, "SessionEnd", data=data, owner=ME, reason="logout")
    assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), r
    until(lambda: participant(build, "claude-1").status == "offline")


@pytest.mark.usefixtures("impl")
def test_a_typed_token_of_the_same_device_is_woken_once_by_one_message(
    build: InProcBroker, tmp_path: Path
) -> None:
    """The setup of someone who only typed a token: the helper's key is claimed by that token's own
    connection, so presenting the key changes nothing they see. One message wakes the session once, with
    nothing logged, and it was the key that the server took (it is recorded). Fails if the typed token is
    presented first, or the wake is lost, doubled or comes with a notice."""
    data = tmp_path / "plugin-data"
    claude, token = signed_in(build, data)
    assert claude.call("join", room="#build", screen_name="claude-1")["ok"]
    claude.call("read", room="#build")
    pid = participant(build, "claude-1").id
    with ThreadPoolExecutor(1) as pool:
        waking = pool.submit(run_listen, build, token, SESSION_1, data=data)
        until(lambda: waking.done() or parked(build, pid), timeout=30)
        build.call("human.say", {"room": "#build", "text": "@claude-1 just the once"})
        r = waking.result(60)
    assert r.returncode == 2 and r.stderr.count("just the once") == 1, r
    assert listen_log(data) == [] and ok_file(data).read_text() == key_file(data).read_text()


def a_wait_writes_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: Path) -> None:
    """Stand in for the listener's one-second wait with one that first writes the key file, as a helper that
    is still running would: a listener that waits for the file then presents the key, and one that doesn't
    presents the token, with no timing to get wrong."""
    if CURRENT_IMPL[0] == "sh":
        tools = tmp_path / "tools"
        tools.mkdir()
        (tools / "sleep").write_text(
            f"#!/bin/sh\n[ \"$1\" != 1 ] || printf '%s\\n' {KEY} >'{key_file(data)}'\n"
            f'exec {shutil.which("sleep")} "$@"\n'
        )
        (tools / "sleep").chmod(0o755)
        monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
        return
    put_first_in_the_powershell_listener(
        tmp_path,
        monkeypatch,
        f"function Start-Sleep {{ [IO.File]::WriteAllText('{key_file(data)}', '{KEY}'); "
        "Microsoft.PowerShell.Utility\\Start-Sleep -Milliseconds 100 }\n",
    )


def put_first_in_the_powershell_listener(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """Run a copy of the plugin whose ``listen.ps1`` starts with ``text``: functions that stand in for the
    commands of the same names."""
    plugin = tmp_path / "plugin"
    shutil.copytree(CLAUDE_PLUGIN, plugin)
    script = plugin / "bin" / "windows" / "listen.ps1"
    after = "$ErrorActionPreference = 'Stop'\n"
    assert script.read_text().count(after) == 1
    script.write_text(script.read_text().replace(after, after + text))
    monkeypatch.setattr(test_agent_plugins, "script_run", partial(script_run, plugin=plugin))


def a_clock_that_only_waits_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stand in for the listener's clock and its one-second waits: a wait takes no time and moves the clock on
    by a second. Returns the file with a line for each wait, so a limit is counted and never measured."""
    waits = tmp_path / "waits"
    waits.write_text("")
    if CURRENT_IMPL[0] == "sh":
        tools = tmp_path / "tools"
        tools.mkdir()
        for name, fake in (
            ("sleep", f"[ \"$1\" != 1 ] || {{ echo 1 >>'{waits}'; exit 0; }}"),
            ("date", f"[ \"$1\" != +%s ] || {{ echo $((1000 + $(wc -l <'{waits}'))); exit 0; }}"),
        ):
            (tools / name).write_text(f'#!/bin/sh\n{fake}\nexec {shutil.which(name)} "$@"\n')
            (tools / name).chmod(0o755)
        monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
        return waits
    put_first_in_the_powershell_listener(
        tmp_path,
        monkeypatch,
        "$script:clock = [datetime]'2026-01-01'\n"
        "function Get-Date { $script:clock }\n"
        "function Start-Sleep([int]$Seconds) { $script:clock = $script:clock.AddSeconds($Seconds); "
        f"[IO.File]::AppendAllText('{waits}', \"$Seconds`n\") }}\n",
    )
    return waits


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize(
    "event,source,sent",
    [("Stop", "", TOKEN), ("SessionStart", "startup", KEY), ("SessionStart", "resume", KEY)],
)
def test_with_a_typed_token_only_a_session_start_waits_for_the_key_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str, source: str, sent: str
) -> None:
    """With no key file yet and a typed token, a Stop's listener presents the token at once, and a
    SessionStart's waits for the helper, which may still be running, and presents its key. Fails if a Stop
    waits, or a SessionStart doesn't."""
    data = tmp_path / "data"
    data.mkdir()
    a_wait_writes_the_key(tmp_path, monkeypatch, data)
    stub = Stub([(200, "a message")])
    try:
        r = run_listen(None, TOKEN, SESSION_1, url=stub.url, data=data, event=event, source=source)
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (2, "a message"), r
    assert bearers(stub) == [sent]


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("grace,seconds", [(3, 3), (600, 10)])
def test_a_session_start_with_no_key_file_presents_the_typed_token_after_a_short_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grace: int, seconds: int
) -> None:
    """A machine whose helper makes no key: the wait for the file ends at the grace or at 10 seconds,
    whichever is shorter, and the typed token is presented. Fails if the listener gives up, doesn't wait, or
    waits any longer."""
    data = tmp_path / "data"
    data.mkdir()
    waits = a_clock_that_only_waits_move(tmp_path, monkeypatch)
    stub = Stub([(200, "a message")])
    try:
        r = run_listen(
            None, TOKEN, SESSION_1, url=stub.url, data=data, event="SessionStart", source="startup",
            grace_s=grace,
        )  # fmt: skip
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (2, "a message"), r
    assert bearers(stub) == [TOKEN] and listen_log(data) == []
    assert waits.read_text().split() == ["1"] * seconds


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("why", list(REFUSALS))
def test_a_refused_newest_key_is_followed_by_the_recorded_one_before_a_typed_token(
    tmp_path: Path, why: str
) -> None:
    """With a token typed, any refusal of the newest key leaves the last key the server accepted, as in the
    session script: it can still name the device the tools use, which the typed token need not. Fails if the
    listener goes on to the token, whose device may not have the session."""
    data = tmp_path / "data"
    put_key(data)
    put_ok(data, OLD)
    stub = Stub([REFUSALS[why], (200, "woken by the recorded key")])
    try:
        r = run_listen(None, TOKEN, SESSION_1, url=stub.url, data=data)
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (2, "woken by the recorded key"), r
    assert bearers(stub) == [KEY, OLD]


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("before", [[], [(401, UNKNOWN)]], ids=["the newest key", "the recorded key"])
def test_a_listener_a_newer_one_replaced_presents_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: list[tuple[int, str]]
) -> None:
    """A newer listener starts while this one waits for a key's refusal. Another first round from this one
    would take over the newer one's park and then be cancelled itself, which leaves the session with no
    listener. Fails if the recorded key or the typed token is presented after that refusal."""
    data = tmp_path / "data"
    put_key(data)
    put_ok(data, OLD)
    if CURRENT_IMPL[0] == "sh":  # the watcher's kill comes too late here, as when the request is already out
        (tmp_path / "tools").mkdir()
        shell = tmp_path / "tools" / "sh"
        shell.write_text(f"#!/bin/sh\ntrap '' TERM\nexec {shutil.which('sh')} \"$@\"\n")
        shell.chmod(0o755)
        monkeypatch.setenv("PATH", f"{shell.parent}:{os.environ['PATH']}")
    stub = Stub([*before, None, (200, "never read")], release_reply=(401, UNKNOWN))
    held = len(before) + 1
    try:
        with ThreadPoolExecutor(1) as pool:
            older = pool.submit(run_listen, None, TOKEN, SESSION_1, url=stub.url, data=data)
            until(lambda: older.done() or len(stub.requests) == held, timeout=30)
            (data / f"listening-{SESSION_1}").write_text("1")  # what a newer listener leaves: its own pid
            stub.release.set()
            r = older.result(60)
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (0, ""), r
    assert bearers(stub) == [KEY, OLD][:held]


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("why", list(REFUSALS))
def test_a_refused_key_is_followed_by_the_typed_token_in_the_same_round(tmp_path: Path, why: str) -> None:
    """A key the server refuses, however it does, leaves the typed token, presented in the same round: it
    parks (here a round that ran out, then a wake), and is never recorded as a key. Fails if the
    refusal ends the listener, delays it, or the token is written to listener-keyok."""
    data = tmp_path / "data"
    put_key(data)
    stub = Stub([REFUSALS[why], (408, TIMEOUT), REFUSALS[why], (200, "woken by the token")])
    try:
        r = run_listen(None, TOKEN, SESSION_1, url=stub.url, data=data)
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (2, "woken by the token"), r
    assert bearers(stub) == [KEY, TOKEN, KEY, TOKEN] and stub.again == ["0", "0", "1", "1"]
    assert listen_log(data) == [] and not ok_file(data).exists()


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("why", list(REFUSALS))
def test_a_refused_key_and_a_refused_typed_token_give_the_tokens_notice_once(
    tmp_path: Path, why: str
) -> None:
    """When nothing works, the token's answer stands, with the notice a refused token has: check the plugin
    settings, told once. Fails if the key's refusal or the sign-in's wording takes its place, or every Stop
    wakes the session."""
    data = tmp_path / "data"
    put_key(data)
    put_ok(data, OLD)
    results = []
    for _ in range(2):
        stub = Stub([REFUSALS[why], (401, UNKNOWN), (401, REFUSED)])
        try:
            results.append(run_listen(None, TOKEN, SESSION_1, url=stub.url, data=data))
        finally:
            stub.close()
        assert bearers(stub) == [KEY, OLD, TOKEN]
    first, again = results
    assert first.returncode == 2 and "Check the plugin settings" in first.stderr, first
    assert "401 (unauthorized)" in first.stderr and "Authenticate" not in first.stderr, first.stderr
    assert (again.returncode, again.stderr) == (0, ""), again


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("event,source", [("SessionStart", "resume"), ("Stop", "")])
def test_a_key_about_to_be_claimed_is_asked_again_though_the_typed_token_has_nothing(
    tmp_path: Path, event: str, source: str
) -> None:
    """The newest key is unknown and the typed token's device has no such session (409 ``nothing``): the
    signed-in connection may be about to claim the key, so the listener asks again, as a first round each
    time, and is woken once it is claimed. Fails if that 409 ends the listener."""
    data = tmp_path / "data"
    put_key(data)
    recorded = event == "Stop"  # a Stop's asks again only where there is a recorded key
    if recorded:
        put_ok(data, OLD)
    keys, sent = [(401, UNKNOWN)] * (1 + recorded), [KEY] + [OLD] * recorded
    stub = Stub([*keys, (409, NOTHING), *keys, (409, NOTHING), (200, "claimed now")])
    try:
        r = run_listen(None, TOKEN, SESSION_1, url=stub.url, data=data, event=event, source=source)
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (2, "claimed now"), r
    assert bearers(stub) == [*sent, TOKEN, *sent, TOKEN, KEY]
    assert set(stub.again) == {"0"} and listen_log(data) == []


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize(
    "event,source,recorded",
    [("SessionStart", "startup", False), ("Stop", "", True), ("Stop", "", False)],
)
def test_a_key_never_claimed_with_nothing_for_the_typed_token_ends_with_one_log_line(
    tmp_path: Path, event: str, source: str, recorded: bool
) -> None:
    """The same, with a key that is never claimed: after the grace (a Stop with no recorded key has none) the
    listener ends quietly, with one line that says the session isn't on the typed token's device. Fails if it
    wakes the session, never ends, or leaves no line."""
    data = tmp_path / "data"
    put_key(data)
    if recorded:
        put_ok(data, OLD)
    stub = Stub([*[(401, UNKNOWN)] * (1 + recorded), (409, NOTHING)] * 30)
    try:
        # fmt: off
        r = run_listen(None, TOKEN, SESSION_1, url=stub.url, data=data,
                       event=event, source=source, grace_s=2)
        # fmt: on
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (0, ""), r
    asked = bearers(stub).count(TOKEN)
    assert asked == 1 if (event, recorded) == ("Stop", False) else 2 <= asked < 10
    [line] = listen_log(data)
    assert "status=409" in line and "isn't on the typed token's device" in line, line


@pytest.mark.usefixtures("impl")
def test_a_busy_session_ends_the_listener_though_the_key_is_unknown(tmp_path: Path) -> None:
    """409 ``not_idle`` is an ordinary end, not a key about to be claimed. Fails if it is asked again."""
    data = tmp_path / "data"
    put_key(data)
    stub = Stub([(401, UNKNOWN), (409, NOT_IDLE), (200, "never read")])
    try:
        # fmt: off
        r = run_listen(None, TOKEN, SESSION_1, url=stub.url, data=data,
                       event="SessionStart", source="resume")
        # fmt: on
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (0, ""), r
    assert bearers(stub) == [KEY, TOKEN] and "not_idle" in listen_log(data)[-1]


@pytest.mark.usefixtures("impl")
def test_the_session_script_tries_the_newest_key_the_recorded_one_then_the_typed_token(
    tmp_path: Path,
) -> None:
    """A report moves on only after a 401 or 403, each credential once: a refused newest key, a refused
    recorded one, then the typed token. Anything else ends it. Fails if the token goes first, is never
    reached, or a server's error moves it on."""
    data = tmp_path / "data"
    put_key(data)
    put_ok(data, OLD)
    for replies, sent in (
        ([(401, UNKNOWN), (401, REVOKED), (200, "context")], [KEY, OLD, TOKEN]),
        ([(403, WRONG), (403, WRONG), (200, "context")], [KEY, OLD, TOKEN]),
        ([(401, REVOKED), (200, "context")], [KEY, OLD]),
        ([(502, ""), (200, "context")], [KEY]),
    ):
        stub = Stub(list(replies))
        try:
            r = run_session(None, TOKEN, SESSION_1, "SessionStart", url=stub.url, data=data, owner=ME)
        finally:
            stub.close()
        assert (r.returncode, r.stderr, bearers(stub)) == (0, "", sent), (replies, r)
        assert r.stdout == ("context\n" if len(sent) > 1 else ""), r


@pytest.mark.parametrize(
    "event,token,took,limits",
    [
        ("SessionEnd", TOKEN, ["0.250000", "0,600900", "0.1"], ["1.000", "0.750", "0.150"]),
        ("SessionEnd", TOKEN, ["0.250000", "0.750000"], ["1.000", "0.750"]),
        ("SessionEnd", TOKEN, ["1.000012"], ["1.000"]),
        ("SessionStart", TOKEN, ["2.034", "0.008000", "0.1"], ["5.000", "2.966", "2.958"]),
        ("SessionEnd", NO_TOKEN, ["0.900000", "0.1"], ["1.000", "1.000"]),
    ],
    ids=["a quit", "none left for the token", "none left for a backup", "a start", "no token typed"],
)
def test_with_a_typed_token_a_report_has_one_time_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    token: str,
    took: list[str],
    limits: list[str],
) -> None:
    """Claude Code gives a quit's report as little as 1.5 seconds. With a typed token there can be three
    requests, and they share the time one had: each gets what the refusals before it left, in the same order,
    and none is made when nothing is left. With no token typed each has the whole limit, as before. A stand-in
    curl says how long each took, so nothing is timed. Fails if a request starts a limit of its own."""
    data = tmp_path / "data"
    put_key(data)
    put_ok(data, OLD)
    curl, seen, answers = tmp_path / "tools" / "curl", tmp_path / "seen", tmp_path / "answers"
    curl.parent.mkdir()
    answers.write_text("".join(f"401 {t}\n" for t in took))
    curl.write_text(
        "#!/bin/sh\n"
        "bearer=$(sed 's/.*Bearer //; s/\"$//')\n"
        "while [ $# -gt 0 ]; do case $1 in --max-time) max=$2 ;; -o) out=$2 ;; esac; shift; done\n"
        f"echo \"$max $bearer\" >>'{seen}'\n"
        f"printf '%s' '{UNKNOWN}' >\"$out\"\n"
        f"sed -n \"$(($(wc -l <'{seen}')))p\" '{answers}' | tr -d '\\n'\n"
    )
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{curl.parent}:{os.environ['PATH']}")
    r = run_session(None, token, SESSION_1, event, url="http://127.0.0.1:9", data=data, owner=ME)
    assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), r
    order = [KEY, OLD, token]
    assert seen.read_text().splitlines() == [f"{t} {b}" for t, b in zip(limits, order, strict=False)]


@pytest.mark.usefixtures("impl")
def test_hooks_set_up_by_hand_read_no_key_file(tmp_path: Path) -> None:
    """Hooks written by hand have no plugin data folder: the token is theirs, and a key file a plugin left in
    the user's cache folder is not read, even when the token is refused, and nothing waits. The same runs in
    the plugin, with that folder as its own, do present the key. Fails if the two are treated alike."""
    home = tmp_path / "home"
    put_key(home / ".cache" / "switchboard")
    stub = Stub([(401, REFUSED), (401, REFUSED)])
    try:
        r = run_listen(
            None, TOKEN, SESSION_1, url=stub.url, home=home, event="SessionStart", source="startup"
        )
        run_session(None, TOKEN, SESSION_1, "SessionEnd", url=stub.url, home=home, owner=ME)
    finally:
        stub.close()
    assert r.returncode == 2 and "Check the plugin settings" in r.stderr, r
    assert bearers(stub) == [TOKEN, TOKEN]
    stub = Stub([(200, "a message"), (200, "{}")])
    try:
        run_listen(
            None, TOKEN, SESSION_1, url=stub.url, data=home / ".cache" / "switchboard",
            event="SessionStart", source="startup",
        )  # fmt: skip
        run_session(
            None, TOKEN, SESSION_1, "SessionEnd", url=stub.url, data=home / ".cache" / "switchboard", owner=ME
        )
    finally:
        stub.close()
    assert bearers(stub) == [KEY, KEY]
