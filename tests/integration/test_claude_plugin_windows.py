"""Claude Code's plugin on native Windows (#440, DESIGN.md §49.5).

One ``hooks.json`` serves Linux, macOS and Windows. Claude Code runs a hook command in ``sh`` on
Linux and macOS, in Git Bash on Windows when Git for Windows is installed, and in PowerShell when it
isn't, so each command is written to mean the same in all three: ``cd`` to the plugin's ``bin``
folder, run ``./listen`` (or ``./session``), and exit with its code. There ``sh`` and Git Bash find the
shell script, which on Windows hands over to ``windows/listen.ps1``; PowerShell finds ``listen.cmd``,
which starts that script with the execution policy lifted for the one run.

These tests run what can run anywhere: the command strings in ``sh`` with a stand-in for each script,
the shell scripts' hand-over with stand-ins for ``uname`` and ``powershell.exe``, the PowerShell
scripts under ``pwsh`` where it is installed (``test_agent_plugins.py`` runs the same scenarios against
both implementations), and static checks on the files Windows reads. What only Windows can show
(Windows PowerShell 5.1, Git Bash, ``cmd.exe``, a real ``claude.exe``) was run natively for #440 and is
in its pull request.

The helper that makes the listener key (#499, DESIGN.md §49.11) is the exception to the hook shells: Claude
Code runs a ``headersHelper`` with ``cmd.exe`` on Windows (seen in 2.1.308, with Git Bash installed too), so
``.mcp.json`` has one command that ``sh`` and ``cmd.exe`` read alike, and ``headers.cmd`` starts
``windows/headers.ps1``. Its run under ``pwsh`` is in ``test_claude_plugin_signin.py``; here are the checks
on what only Windows does with it (the access list that stands in for mode 0600, the walk to Claude Code's
pid), which were run on Windows itself."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from test_agent_plugins import (  # noqa: F401  (impl is a fixture)
    CLAUDE_PLUGIN,
    HELPER_COMMAND,
    HELPER_COMMAND_2,
    HELPER_COMMAND_3,
    LISTEN_COMMAND,
    LISTEN_COMMAND_2,
    LISTEN_COMMAND_3,
    ROOT,
    SESSION_1,
    SESSION_COMMAND,
    SESSION_COMMAND_2,
    SESSION_COMMAND_3,
    Stub,
    claude_hooks,
    impl,
    run_listen,
    run_session,
)

BIN = CLAUDE_PLUGIN / "bin"
# By its full path: cmd searches the working directory before PATH (#1217).
POWERSHELL_LINE = (
    r"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
    " -NoProfile -NonInteractive -ExecutionPolicy Bypass -File"
)
TOKEN = "sbat_" + "x" * 43


def command_in(root: Path, command: str) -> list[str]:
    """What Claude Code hands the shell for a hook command: the plugin's root filled in (on Windows with
    forward slashes), the shell started the way it does, so the command is parsed as the shell parses it."""
    return ["sh", "-c", command.replace("${CLAUDE_PLUGIN_ROOT}", root.as_posix())]


def test_every_command_hook_is_one_of_the_two_commands_all_three_shells_understand() -> None:
    """A hook command runs in sh, Git Bash or PowerShell depending on the machine, and a command that one
    of them can't parse fails every session there (PowerShell can't start a quoted path, sh can't parse
    its call operator). So the plugin has two command strings, both of which mean the same in all three:
    ``cd`` into ``bin``, run ``./listen`` or ``./session``, exit with its code. The second and third
    switchboard slots (#1082, #1121) run the same with the slot as the script's one argument, ``./listen 2``
    or ``./listen 3``, which all three parse alike (a plain word). Fails if a command hook is added that is
    none of the six, or any string is changed."""
    assert SESSION_COMMAND == 'cd "${CLAUDE_PLUGIN_ROOT}/bin"; ./session; exit $LASTEXITCODE'
    assert LISTEN_COMMAND == 'cd "${CLAUDE_PLUGIN_ROOT}/bin"; ./listen; exit $LASTEXITCODE'
    assert SESSION_COMMAND_2 == 'cd "${CLAUDE_PLUGIN_ROOT}/bin"; ./session 2; exit $LASTEXITCODE'
    assert LISTEN_COMMAND_2 == 'cd "${CLAUDE_PLUGIN_ROOT}/bin"; ./listen 2; exit $LASTEXITCODE'
    assert SESSION_COMMAND_3 == 'cd "${CLAUDE_PLUGIN_ROOT}/bin"; ./session 3; exit $LASTEXITCODE'
    assert LISTEN_COMMAND_3 == 'cd "${CLAUDE_PLUGIN_ROOT}/bin"; ./listen 3; exit $LASTEXITCODE'
    found = [
        (event, h["command"])
        for event, groups in claude_hooks(None).items()
        for g in groups
        for h in g["hooks"]
        if h["type"] == "command"
    ]
    assert sorted(found) == sorted(
        [
            ("SessionStart", SESSION_COMMAND),
            ("SessionStart", LISTEN_COMMAND),
            ("Stop", LISTEN_COMMAND),
            ("SessionEnd", SESSION_COMMAND),
            ("UserPromptSubmit", LISTEN_COMMAND),
            ("SessionEnd", LISTEN_COMMAND),
            ("SessionStart", SESSION_COMMAND_2),
            ("SessionStart", LISTEN_COMMAND_2),
            ("Stop", LISTEN_COMMAND_2),
            ("SessionEnd", SESSION_COMMAND_2),
            ("UserPromptSubmit", LISTEN_COMMAND_2),
            ("SessionEnd", LISTEN_COMMAND_2),
            ("SessionStart", SESSION_COMMAND_3),
            ("SessionStart", LISTEN_COMMAND_3),
            ("Stop", LISTEN_COMMAND_3),
            ("SessionEnd", SESSION_COMMAND_3),
            ("UserPromptSubmit", LISTEN_COMMAND_3),
            ("SessionEnd", LISTEN_COMMAND_3),
        ]
    )


@pytest.mark.parametrize(
    "name,command,args",
    [
        ("listen", LISTEN_COMMAND, ""),
        ("session", SESSION_COMMAND, ""),
        ("listen", LISTEN_COMMAND_2, "2"),
        ("session", SESSION_COMMAND_2, "2"),
        ("listen", LISTEN_COMMAND_3, "3"),
        ("session", SESSION_COMMAND_3, "3"),
    ],
)
@pytest.mark.parametrize("code", [0, 1, 2])
def test_the_command_hands_the_script_its_input_and_returns_its_exit_code(
    tmp_path: Path, name: str, command: str, args: str, code: int
) -> None:
    """Claude Code wakes an idle session only on exit code 2 of the listener (``asyncRewake``), and reads
    the hook's input from its stdin. PowerShell reports the exit code of ``-Command`` as 1 whenever the
    last native command failed, which is why each command ends with ``exit $LASTEXITCODE`` (in sh that
    is ``exit`` with the last status). Run in sh from another folder, with a plugin root that has
    spaces and an apostrophe in its name: the script gets the input and Claude Code's environment, runs
    in ``bin``, and its code (0, 1 and 2) is the hook's. Fails if the command loses the code, the input
    or the plugin's folder, or (for the other slots, #1082, #1121) the slot argument."""
    root = tmp_path / "Jo's plugin dir"
    (root / "bin").mkdir(parents=True)
    script = root / "bin" / name
    script.write_text(
        '#!/bin/sh\npwd > "$STUB_OUT.cwd"\nprintf \'%s\' "$*" > "$STUB_OUT.args"\n'
        'cat > "$STUB_OUT.stdin"\nexit "$STUB_CODE"\n'
    )
    script.chmod(0o755)
    elsewhere = tmp_path / "project"
    elsewhere.mkdir()
    env = {"PATH": os.environ["PATH"], "STUB_OUT": str(tmp_path / "out"), "STUB_CODE": str(code)}
    r = subprocess.run(
        command_in(root, command),
        input='{"session_id": "x"}',
        cwd=elsewhere,
        env=env,
        capture_output=True,
        text=True,
    )
    assert (r.returncode, r.stdout, r.stderr) == (code, "", ""), r
    assert (tmp_path / "out.stdin").read_text() == '{"session_id": "x"}'
    assert (tmp_path / "out.args").read_text() == args
    assert Path((tmp_path / "out.cwd").read_text().strip()).resolve() == (root / "bin").resolve()


def stub_windows_tools(tmp_path: Path, uname: str) -> dict[str, str]:
    """Stand-ins on PATH for what a Windows machine adds: ``uname`` saying which system this is, and
    ``powershell.exe`` recording its arguments and stdin and exiting 2. The environment for a script."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "uname").write_text(f"#!/bin/sh\necho {uname}\n")
    (stubs / "powershell.exe").write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do printf \'%s\\n\' "$a"; done > "$STUB_OUT.argv"\n'
        'cat > "$STUB_OUT.stdin"\n'
        "exit 2\n"
    )
    for f in stubs.iterdir():
        f.chmod(0o755)
    return {
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "STUB_OUT": str(tmp_path / "out"),
        "CLAUDE_PLUGIN_OPTION_TOKEN": TOKEN,
    }


def plugin_copy(tmp_path: Path) -> Path:
    """The plugin's ``bin`` folder as a plugin cache would hold it, in a folder with a space in its name."""
    root = tmp_path / "plugin dir"
    shutil.copytree(BIN, root / "bin")
    return root


@pytest.mark.parametrize("slot", ["", "2"])
@pytest.mark.parametrize("name", ["listen", "session"])
def test_git_bashs_script_hands_over_to_powershell_on_windows_and_only_there(
    tmp_path: Path, name: str, slot: str
) -> None:
    """Git for Windows' sh can't do the listener's job: its ``kill -0`` doesn't see a Windows pid, so the
    shell script ends at once and the session is never woken (seen on a native Windows Claude Code), and
    the session script is no faster there. So on Git Bash, MSYS or Cygwin (``uname -s``) the script runs
    ``windows/<name>.ps1`` in Windows PowerShell with the execution policy lifted for that run, passing
    on its stdin and its exit code, and no argument is anything but the script's path. Elsewhere it
    doesn't touch PowerShell, and where the PowerShell script isn't beside it (hooks set up by hand) it
    runs as the shell script it is. The second slot's ``2`` (#1082) is handed on as the one argument after the
    script's path, and the first slot's has none. Fails if Linux or macOS starts PowerShell, Windows doesn't,
    the slot is lost, or the token reaches a command line."""
    root = plugin_copy(tmp_path)
    payload = json.dumps({"session_id": SESSION_1, "hook_event_name": "Stop"})
    command = command_in(
        root,
        {("listen", ""): LISTEN_COMMAND, ("session", ""): SESSION_COMMAND}.get(
            (name, slot), LISTEN_COMMAND_2 if name == "listen" else SESSION_COMMAND_2
        ),
    )

    env = stub_windows_tools(tmp_path, "MINGW64_NT-10.0-26100")
    r = subprocess.run(command, input=payload, env=env, capture_output=True, text=True)
    assert (r.returncode, r.stdout, r.stderr) == (2, "", ""), r  # PowerShell's code is the hook's
    argv = (tmp_path / "out.argv").read_text().splitlines()
    assert argv == [
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        f"./windows/{name}.ps1",
        *([slot] if slot else []),
    ]
    assert (tmp_path / "out.stdin").read_text() == payload  # the hook's input is still unread
    assert TOKEN not in " ".join(argv)

    for kind in ("Linux", "Darwin"):
        again = tmp_path / kind
        again.mkdir()
        env = stub_windows_tools(again, kind)
        env.pop("CLAUDE_PLUGIN_OPTION_TOKEN")  # no settings: the shell script ends quietly
        r = subprocess.run(command, input=payload, env=env, capture_output=True, text=True)
        assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), (kind, r)
        assert not (again / "out.argv").exists(), kind

    by_hand = tmp_path / "by hand"
    by_hand.mkdir()
    (root / "bin" / "windows" / f"{name}.ps1").unlink()
    env = stub_windows_tools(by_hand, "MSYS_NT-10.0")
    env.pop("CLAUDE_PLUGIN_OPTION_TOKEN")
    r = subprocess.run(command, input=payload, env=env, capture_output=True, text=True)
    assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), r
    assert not (by_hand / "out.argv").exists()


def test_powershell_finds_the_cmd_file_for_the_command_and_nothing_else() -> None:
    """In PowerShell (the hook shell on a Windows without Git), ``./listen`` is resolved like a typed
    command: a ``.ps1`` beside it wins over ``.cmd``, and PowerShell's default policy on Windows refuses
    every ``.ps1``; a ``.bat``, ``.com`` or ``.exe`` would win over the ``.cmd`` too. So ``bin`` holds the
    shell scripts and the four ``.cmd`` files, and the PowerShell scripts are in ``bin/windows``. Fails
    if a file that would be found first lands in ``bin``."""
    assert sorted(p.name for p in BIN.iterdir()) == [
        "headers",
        "headers.cmd",
        "listen",
        "listen.cmd",
        "meeting-host",
        "meeting-host.cmd",
        "session",
        "session.cmd",
        "windows",
    ]
    assert sorted(p.name for p in (BIN / "windows").iterdir()) == [
        "headers.ps1",
        "listen.ps1",
        "meeting-host.ps1",
        "session.ps1",
    ]


@pytest.mark.parametrize("name", ["listen", "session"])
def test_the_cmd_file_starts_the_powershell_script_and_returns_its_code(name: str) -> None:
    """``listen.cmd`` and ``session.cmd`` are what PowerShell runs for ``./listen`` and ``./session``. Each
    starts the script of the same name in Windows PowerShell 5.1 (the one every Windows has), with the
    profile skipped and the execution policy lifted for that run only (Claude Code's own documentation
    does the same for its PowerShell hooks), and ends with the script's exit code, which is how an exit 2
    wakes the session. The arguments are the script's path, from the file's own folder, then ``%*``: what the
    hook passed, which is the other slots' ``2`` or ``3`` (#1082, #1121) and nothing for the first. CRLF line
    endings,
    which ``cmd.exe`` wants. Fails if the code is lost, a flag is dropped, the slot is lost, or the path
    depends on the folder Claude Code runs in."""
    raw = (BIN / f"{name}.cmd").read_bytes()
    assert raw.isascii() and b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b""), "ASCII, CRLF only"
    lines = raw.decode().splitlines()
    assert lines[0] == "@echo off"
    assert [ln for ln in lines if not ln.lower().startswith("rem ")][1:] == [
        "setlocal DisableDelayedExpansion",
        f'{POWERSHELL_LINE} "%~dp0windows\\{name}.ps1" %*',
        "exit /b %ERRORLEVEL%",
    ]


# what holds a typed token or a listener key in the PowerShell scripts, whose names ignore case: any name that
# starts with "token", and these whole names ($keyfile and $okName hold no key)
CREDENTIAL = re.compile(
    r"\$\{?(token|(typed|used|bearer|key|recorded|ok|newest)(?![A-Za-z0-9_]))", re.IGNORECASE
)


def code_lines(path: Path) -> list[str]:
    """A script's lines without its comments."""
    out = []
    for line in path.read_text().splitlines():
        line = re.sub(r"(^|\s)#.*$", "", line).rstrip()
        if line:
            out.append(line)
    return out


@pytest.mark.parametrize("name", ["listen", "session", "headers"])
def test_the_powershell_scripts_run_on_windows_powershell_5_1(name: str) -> None:
    """Windows PowerShell 5.1 ships with Windows, so the scripts must run there: no syntax that only
    PowerShell 7 has (``&&``, ``||``, ``??``, ``?.``), and only ASCII, because 5.1 reads a file without a
    byte-order mark in the machine's ANSI code page and would garble the rest. (They ran under 5.1
    itself for #440; this keeps a later edit from breaking that unnoticed.) Fails on a PowerShell 7-only
    operator or a character outside ASCII."""
    path = BIN / "windows" / f"{name}.ps1"
    text = path.read_text()
    assert text.isascii(), [ch for ch in text if not ch.isascii()]
    for seven_only in ("&&", "||", "??", "?.", "?["):
        assert seven_only not in "\n".join(code_lines(path)), seven_only
    assert "Set-StrictMode" not in text and "$ErrorActionPreference = 'Stop'" in text
    # whatever goes wrong, never an exit code that would read as a wake (the helper prints {} first)
    assert re.search(r"^trap \{.*exit 0 \}$", text, re.M) or (
        name == "headers"
        and "trap { None }" in text
        and re.search(r"^function None \{.*exit 0 \}$", text, re.M)
    )


@pytest.mark.parametrize("name", ["listen", "session"])
def test_the_powershell_scripts_keep_the_token_off_every_command_line(name: str) -> None:
    """As the shell scripts keep it on curl's stdin: the token goes to the server in a request header
    built inside the script, and is never an argument of any process, where others on the machine could
    read it. So the script starts no process and runs no text as code, uses no other HTTP tool, and
    mentions a credential only to read it, check it, choose it and put it in the header. A redirect is not
    followed (curl doesn't follow one either), which would send it wherever the server points. Fails if
    the script can start a process, or a credential appears anywhere else."""
    lines = code_lines(BIN / "windows" / f"{name}.ps1")
    code = "\n".join(lines)
    for forbidden in (
        "Start-Process",
        "ArgumentList",
        "Invoke-Expression",
        "iex ",
        "Invoke-Command",
        "Invoke-WebRequest",
        "Invoke-RestMethod",
        "curl",
        "cmd /c",
        "[Diagnostics.Process]::Start",
    ):
        assert forbidden not in code, forbidden
    assert not any(ln.lstrip().startswith("&") for ln in lines), "no call operator"
    mentions = [ln.strip() for ln in lines if CREDENTIAL.search(ln)]
    allowed = {  # a typed token or a listener key (#499, #1278): read, checked, chosen, put in the header
        "$token = First $env:CLAUDE_PLUGIN_OPTION_TOKEN $env:SWITCHBOARD_AGENT_TOKEN",
        # the other slots'
        "$token = First $env:CLAUDE_PLUGIN_OPTION_SECOND_TOKEN $env:SWITCHBOARD_AGENT_TOKEN_2",
        "$token = First $env:CLAUDE_PLUGIN_OPTION_THIRD_TOKEN $env:SWITCHBOARD_AGENT_TOKEN_3",
        "$typed = $token",
        "if (-not $typed -or $env:CLAUDE_PLUGIN_DATA) {",
        # the listener
        "if ($typed) { $fileWait = [Math]::Min($grace, 10) }",
        "if ($typed) { break }",
        "if (-not $typed) { $fix = 'Sign in to switchboard again from Claude Code "
        "(/mcp, then Authenticate).' }",
        'if (-not $typed) { $fix = "Sign in to the $word switchboard again from Claude Code '
        '(/mcp, then switchboard-$n, then Authenticate)." }',
        "function Round($again, [string]$bearer) {",
        "foreach ($h in @(@('Authorization', \"Bearer $bearer\"), @('X-Switchboard-Session', $sid), "
        "@('X-Switchboard-Wait', \"$round\"),",
        "$used = First $key $typed",
        "$answer = Round $again $used",
        "if ($second.Status -cnotin '401', '403') { $answer = $second; $key = $recorded; $used = $recorded }",
        "if ($typed -and $answer.Status -cin '401', '403') {",
        "$used = $typed",
        "$pending = $unknown -and $used -ceq $typed -and $status -ceq '409' -and $word -ceq 'nothing'",
        "if ($keyfile -and $used -cne $typed) { RecordKey $used }",
        "if (-not $typed -and $said.Contains('\"unknown_key\"')) {",
        "if (-not $typed -and $said.Contains('\"wrong_session\"')) { LogLine $status $said; exit 0 }",
        # the listener's keys: read, compared, the accepted one kept in the user's own file
        "$key = ''",
        "while (-not ($key = ReadKey)) {",
        "function RecordKey([string]$key) {",
        "if ((ReadKey $okfile) -ceq $key) { return }",
        '$bytes = [Text.Encoding]::ASCII.GetBytes($key + "`n")',
        "if ($at) { if ($at -cne $url) { return } } elseif ((ReadKey) -cne $key) { return }",
        "if ($keyfile) { $newest = ReadKey; if ($newest) { $key = $newest } }",
        "$recorded = ''",
        "if ($keyfile) { $recorded = ReadKey $okfile }",
        "if ($key) {",
        "if (($unknown -or ($typed -and $answer.Status -cin '401', '403')) "
        "-and $recorded -and $recorded -cne $key) {",
        "$second = Round $again $recorded",
        "if (($recorded -or $event -ceq 'SessionStart') -and "
        "($now - $refusedSince).TotalSeconds -lt $grace) {",
        "if (-not $recorded) { exit 0 }",
        # the session report
        "$ok = ''",
        "if ($dir -and $env:CLAUDE_PID -cmatch '^[0-9]{1,9}\\z') "
        '{ $key = ReadKey (Join-Path $dir "$keyname$env:CLAUDE_PID") }',
        "$ok = ReadKey (Join-Path $dir $okName)",
        "if ($ok -ceq $key) { $ok = '' }",
        "if ($ok -and (([int]$res.StatusCode -eq 401 -and "
        "$res.Content.ReadAsStringAsync().Result.Contains('\"unknown_key\"')) -or",
        "$res = Post $ok",
        "$token = First $key $typed",
        "if (-not $token) { exit 0 }",
        "function Post([string]$bearer) {",
        "if ($typed) { $budget.CancelAfter($limit * 1000) }",
        "[void]$req.Headers.TryAddWithoutValidation('Authorization', \"Bearer $bearer\")",
        "$res = Post $token",
        "($typed -and [int]$res.StatusCode -in 401, 403))) {",
        "if ($key -and $typed -and [int]$res.StatusCode -in 401, 403) { $res = Post $typed }",
    }
    for ln in mentions:
        assert ln in allowed, ln
    assert any('"Bearer $bearer"' in ln for ln in mentions)
    assert [ln for ln in lines if "Bearer " in ln] == [ln for ln in lines if '"Bearer $bearer"' in ln]
    assert "$handler.AllowAutoRedirect = $false" in code


def test_the_powershell_session_script_gives_all_its_requests_one_time_limit() -> None:
    """With a typed token, session.ps1 can make three requests in a quit that has time for one or two (#1278).
    They share one cancellation, started before the first. Fails if a request has only a limit of its own. The
    shell script's budget is run in ``test_with_a_typed_token_a_report_has_one_time_limit``."""
    lines = [ln.strip() for ln in code_lines(BIN / "windows" / "session.ps1")]
    started = lines.index("if ($typed) { $budget.CancelAfter($limit * 1000) }")
    assert started < lines.index("$res = Post $token")
    assert [ln for ln in lines if "SendAsync" in ln] == ["$client.SendAsync($req, $budget.Token).Result"]


def test_the_scripts_are_checked_out_with_the_line_endings_they_need() -> None:
    """Git for Windows checks files out with CRLF endings unless told otherwise (``core.autocrlf=true``
    is its installer's default), and a shell script with CRLF endings fails in Git Bash. A plugin is
    installed by a ``git`` checkout on the user's machine, so ``.gitattributes`` pins the plugins'
    ``bin`` scripts to LF and the ``.cmd`` files to CRLF. Fails if either loses its rule."""
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    files = [
        "plugins/claude/bin/listen",
        "plugins/claude/bin/session",
        "plugins/claude/bin/headers",
        "plugins/claude/bin/windows/listen.ps1",
        "plugins/claude/bin/windows/headers.ps1",
        "plugins/cursor/bin/hook",
        "plugins/devin/bin/hook",
        "plugins/claude/bin/listen.cmd",
        "plugins/claude/bin/session.cmd",
        "plugins/claude/bin/headers.cmd",
    ]
    out = subprocess.run(
        ["git", "-C", str(ROOT), "check-attr", "eol", "--", *files],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    eol = {ln.split(":")[0]: ln.rsplit(" ", 1)[1] for ln in out.splitlines()}
    assert {f: eol[f] for f in files} == {**{f: "lf" for f in files[:7]}, **{f: "crlf" for f in files[7:]}}


# ------------------------------------------------ the helper that makes the listener key (#499, §49.11)
def test_the_helpers_command_is_read_the_same_by_sh_and_cmd_exe() -> None:
    """Claude Code runs a ``headersHelper`` with ``sh -c`` on Linux and macOS and with ``cmd.exe /d /s /c`` on
    Windows, even where Git Bash is installed (seen in 2.1.308), so the one command in ``.mcp.json`` has to
    mean the same to both: the script's path in double quotes and the data folder in double quotes, with the
    two placeholders Claude Code fills in (with forward slashes on Windows) and nothing else. ``;`` is not a
    separator in ``cmd.exe``, ``./`` is a switch there, ``$LASTEXITCODE`` is not a variable, and a single
    quote is no quote. (The PowerShell hooks' trick, ``cd ...; ./x; exit $LASTEXITCODE``, made the helper
    fail in 45 ms on Windows and #500 shipped it.) Fails if anything but that shape is in the command."""
    plain = HELPER_COMMAND.replace("${CLAUDE_PLUGIN_ROOT}", "ROOT").replace("${CLAUDE_PLUGIN_DATA}", "DATA")
    assert re.fullmatch(r'"ROOT/bin/headers" "DATA"', plain), HELPER_COMMAND
    # the extra entries' (#1082, #1121) add the slot as a bare word, which both read as one more argument
    assert HELPER_COMMAND_2 == HELPER_COMMAND + " 2" and HELPER_COMMAND_3 == HELPER_COMMAND + " 3"
    servers = json.loads((CLAUDE_PLUGIN / ".mcp.json").read_text())["mcpServers"]
    assert servers["switchboard"]["headersHelper"] == HELPER_COMMAND
    assert servers["switchboard-2"]["headersHelper"] == HELPER_COMMAND_2
    assert servers["switchboard-3"]["headersHelper"] == HELPER_COMMAND_3


def test_headers_cmd_starts_the_powershell_helper_with_the_data_folder() -> None:
    """``cmd.exe`` finds ``headers.cmd`` for the path with no extension (and not the shell script beside it),
    and the file starts ``windows/headers.ps1`` in Windows PowerShell 5.1 with the profile skipped and the
    execution policy lifted for that one run, passing the data folder, the helper's one argument, in quotes
    (the folder is Claude Code's, and may have spaces). The script is found from the file's own folder, and
    the file's code is the script's. CRLF line endings, ASCII, as ``cmd.exe`` wants. Fails if the argument is
    dropped or unquoted, the slot of an extra entry is lost, or the path depends on the folder Claude Code
    runs in."""
    raw = (BIN / "headers.cmd").read_bytes()
    assert raw.isascii() and b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b""), "ASCII, CRLF only"
    lines = [ln for ln in raw.decode().splitlines() if not ln.lower().startswith("rem ")]
    assert lines == [
        "@echo off",
        "setlocal DisableDelayedExpansion",
        # the first slot's entry passes the folder alone, the others' add the slot (#1082, #1121)
        'if "%~2"=="" (',
        f'  {POWERSHELL_LINE} "%~dp0windows\\headers.ps1" "%~1"',
        ") else (",
        f'  {POWERSHELL_LINE} "%~dp0windows\\headers.ps1" "%~1" "%~2"',
        ")",
        "exit /b %ERRORLEVEL%",
    ]


def helper_lines() -> list[str]:
    return code_lines(BIN / "windows" / "headers.ps1")


def test_the_powershell_helper_makes_the_keys_file_private_before_the_key_is_in_it() -> None:
    """The POSIX helper's ``umask 077`` and ``chmod 600`` have no meaning on Windows, whose files are guarded
    by an access list. So the helper makes the temporary file, empty; replaces its access list with the
    user's alone, protected from the folder's (no rule inherited); reads the list back and fails if it is not
    exactly that (a rule for anyone else, or an inherited one); and only then writes the key into it and
    renames it to its name. Checked in the source, since only Windows has the lists (the run on Windows is
    in the pull request): fails if the key is written before the list is set, if the list is not protected,
    if any account but the user's is granted, or if the helper stops checking what it set."""
    code = "\n".join(helper_lines())
    create = code.index("[IO.File]::WriteAllBytes($tmp, [byte[]]@())")
    private = code.index("MakePrivate $tmp")
    write = code.index("[IO.File]::WriteAllBytes($tmp, [Text.Encoding]::ASCII.GetBytes($key")
    rename = code.index("Move-Item -LiteralPath $tmp")
    assert create < private < write < rename
    assert "$rules.SetAccessRuleProtection($true, $false)" in code  # no inherited rule, and none kept
    assert "[Security.Principal.WindowsIdentity]::GetCurrent().User" in code
    assert code.count("New-Object Security.AccessControl.FileSystemAccessRule") == 1
    assert "FileSystemAccessRule $me, $full, $allow" in code
    assert "[Security.AccessControl.FileSystemRights]::FullControl" in code
    assert "[Security.AccessControl.AccessControlType]::Allow" in code
    for other in ("Everyone", "BUILTIN", "Authenticated", "S-1-", "NTAccount", "icacls", "cacls"):
        assert other not in code, other
    # what it checks after setting: protected, and every rule is the user's
    assert "if (-not $now.AreAccessRulesProtected) { throw 'inherited rules' }" in code
    assert "$now.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])" in code
    assert "if ($rule.IdentityReference.Value -cne $me.Value) { throw 'another account has access' }" in code
    # off Windows (the tests run it under pwsh) the file mode stands in for the list
    assert "& chmod 600 $path" in code


def test_the_powershell_helper_keeps_the_key_off_every_command_line() -> None:
    """As the listener's and the session script's token: the key is never an argument of any process, where
    others on the machine could read it. The helper starts no process on Windows; off Windows (the tests,
    under pwsh) it starts ``ps`` with a pid and ``chmod`` with a file name, neither with the key. It uses no
    network (the key goes to the server only in the scripts' requests), runs no text as code, and mentions
    the key only to make it, hash it, check its length and write it to the file; what it prints is the hash.
    Fails if any other process can start, or the key appears anywhere else."""
    lines = helper_lines()
    code = "\n".join(lines)
    for forbidden in (
        "Start-Process",
        "ArgumentList",
        "Invoke-Expression",
        "iex ",
        "Invoke-Command",
        "Invoke-WebRequest",
        "Invoke-RestMethod",
        "curl",
        "cmd /c",
        "[Diagnostics.Process]::Start",
        "Net.",
        "Http",
        "WebClient",
        "Out-File",
    ):
        assert forbidden not in code, forbidden
    calls = [ln.strip() for ln in lines if re.search(r"(^|[=(;{]\s*)&\s", ln.strip())]
    assert calls == ["$got = & ps -o ppid= -p $id 2>$null", "& chmod 600 $path"], calls
    mentions = [ln.strip() for ln in lines if re.search(r"\$key\b", ln)]
    assert mentions == [
        "$key = 'sbl_' + (($bytes | ForEach-Object { $_.ToString('x2') }) -join '')",
        "if ($key.Length -ne 68) { None }",
        "$hash = (($sha.ComputeHash([Text.Encoding]::ASCII.GetBytes($key)) | ForEach-Object "
        "{ $_.ToString('x2') }) -join '')",
        '[IO.File]::WriteAllBytes($tmp, [Text.Encoding]::ASCII.GetBytes($key + "`n"))',
    ], mentions
    # the plugin's own version goes first, when its manifest has one (#789)
    assert "Show ('{' + $lead + '\"X-Switchboard-Listener\": \"' + $hash + '\"}')" in code
    assert "[Security.Cryptography.RandomNumberGenerator]::Create()" in code  # the system's generator


def test_the_powershell_helper_finds_claude_codes_pid_from_its_ancestors_without_cim() -> None:
    """The file is named for the pid the hooks get as ``CLAUDE_PID``: Claude Code's own, which the helper's
    own ``CLAUDE_PID`` is not (it is whoever started Claude Code's). On Windows the helper's chain is
    ``claude.exe``, ``cmd.exe``, then the helper (seen in 2.1.308, where ``CLAUDE_PID`` of its hooks is that
    ``claude.exe``), so it takes the first ancestor that is not a shell. It asks Windows for a parent with
    one call into ``ntdll``, on a process handle opened for query only, and not through CIM, which took 2.5 s
    a question on the maintainer's machine, and Claude Code puts a time limit on a helper. It skips a
    parent that started after its child (a pid reused since) and fails closed when there is no parent to be
    found. Fails if the walk goes through CIM or WMI, opens more than it needs, or stops asking for a
    start time."""
    code = "\n".join(helper_lines())
    for slow in ("Get-CimInstance", "Get-WmiObject", "Win32_Process", "wmic", "ManagementObjectSearcher"):
        assert slow not in code, slow
    assert "NtQueryInformationProcess" in code and "OpenProcess(0x1000, false, pid)" in code
    assert "$shells = 'cmd', 'powershell', 'pwsh', 'bash', 'sh', 'dash', 'zsh', 'conhost'" in code
    assert "if ($shells -notcontains $found.ProcessName.ToLowerInvariant()) { return $parent }" in code
    assert "if ($born -and $mine -and $born -gt $mine) { return 0 }" in code
    assert "if ($claude -le 1) { None }" in code


# ------------------------------------------------ the PowerShell script and the sh script, side by side
@pytest.mark.usefixtures("impl")
def test_a_wake_message_arrives_whole_whatever_it_says() -> None:
    """The message that wakes a session is other people's text, and has anything in it: accents, dashes,
    emoji. The listener passes the server's bytes to Claude Code as they came (UTF-8), not through the
    machine's code page, which on Windows is not UTF-8 and would turn them to gibberish. Fails if the
    text changes on its way to stderr."""
    text = "[switchboard] café — ☃ \U0001f680 über"
    stub = Stub([(200, text)])
    try:
        r = run_listen(None, TOKEN, SESSION_1, url=stub.url)
    finally:
        stub.close()
    assert (r.returncode, r.stderr) == (2, text), r


@pytest.mark.usefixtures("impl")
def test_a_redirect_is_not_followed_so_the_token_stays_with_the_server_named(tmp_path: Path) -> None:
    """A server (or a proxy in front of it) that answers with a redirect would, if the listener followed it,
    have the token sent to wherever it points. curl doesn't follow one unless told to, and the PowerShell
    script is told not to. The listener treats a redirect as any answer nobody expects: it stops, and wakes
    the session once to say so. Fails if the second server is ever asked."""
    elsewhere = Stub([(200, "never sent")])
    first = Stub([(302, "", {"Location": elsewhere.url + "/mcp/listen"})])
    try:
        r = run_listen(None, TOKEN, SESSION_1, url=first.url, data=tmp_path)
    finally:
        first.close()
        elsewhere.close()
    assert elsewhere.requests == [], elsewhere.requests
    assert r.returncode == 2 and "302" in r.stderr and TOKEN not in r.stderr, r


@pytest.mark.usefixtures("impl")
def test_the_session_script_sends_the_token_in_a_header_and_prints_the_servers_context() -> None:
    """``bin/session`` posts a small JSON object (the event, the session, the plain-word fields), the
    token only in the Authorization header, and prints the server's answer for Claude Code when there is
    one at SessionStart (``{}`` is nothing); it prints nothing at SessionEnd. Fails if the token travels
    anywhere else, a field that isn't a plain word is sent on, or the context is changed on the way."""
    context = json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": "caf\u00e9 \u2014 back",
            }
        },
        ensure_ascii=False,
    )
    stub = Stub([(200, context), (200, "{}"), (200, "{}")])
    try:
        start = run_session(
            None,
            TOKEN,
            SESSION_1,
            "SessionStart",
            url=stub.url,
            source="resume",
            permission_mode="de fault; rm",
        )
        quiet = run_session(None, TOKEN, SESSION_1, "SessionStart", url=stub.url, source="clear")
        end = run_session(None, TOKEN, SESSION_1, "SessionEnd", url=stub.url, reason="prompt_input_exit")
    finally:
        stub.close()
    assert (start.returncode, start.stdout.strip(), start.stderr) == (0, context, "")
    assert (quiet.returncode, quiet.stdout, quiet.stderr) == (0, "", "")
    assert (end.returncode, end.stdout, end.stderr) == (0, "", "")
    [one, two, three] = stub.requests
    assert (one[0], one[1]) == ("POST", "/mcp/session")
    assert one[2].get("Authorization") == f"Bearer {TOKEN}"
    assert json.loads(one[3]) == {
        "event": "SessionStart",
        "session_id": SESSION_1,
        "source": "resume",
        "reason": "",
        "permission_mode": "",  # not a plain word: left out, not escaped
    }
    assert (
        json.loads(three[3])["event"] == "SessionEnd"
        and json.loads(three[3])["reason"] == "prompt_input_exit"
    )
    assert all(TOKEN not in req[3].decode() and TOKEN not in req[1] for req in (one, two, three))
