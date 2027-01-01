"""The live tests' driver (tests/live/harness), without a live CLI (DESIGN.md §12.4).

The live tests drive real agent CLIs and run only when asked (``SWITCHBOARD_LIVE=...``). What they hand each
CLI is checked here on every run: the screens they read, the config they write, the flags they launch with
(never an approval switched off), the sweep that ends what a run leaves behind, and that a plain ``pytest``
skips every one of them.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

LIVE = Path(__file__).resolve().parents[1] / "live"
REPO = LIVE.parents[1]
sys.path.insert(0, str(LIVE))

from harness import (  # noqa: E402
    antigravity,
    claude,
    claude_signin,
    codex,
    cursor,
    devin,
    drift,
    grok,
    preflight,
    scenarios,
    screens,
    world,
)

# ------------------------------------------------------------------- screens
DEVIN_BANNER = " Free plan, use /upgrade to access better models · {} remaining (resets in 3d 7h)\n"


def test_a_quota_is_exhausted_only_at_zero_or_by_its_message() -> None:
    """Fails if 10%, 50% or 100% left reads as used up (the run would skip a working account), or if a
    usage-limit message is not recognised (the run would wait out every timeout)."""
    for pct in ("10%", "20%", "50%", "76%", "100%", "0.5%"):
        assert not screens.quota_exhausted(DEVIN_BANNER.format(pct)), pct
    assert screens.quota_left(DEVIN_BANNER.format("76%")) == 76.0
    assert screens.quota_exhausted(DEVIN_BANNER.format("0%"))
    assert screens.quota_exhausted("ActionRequiredError: You've hit your usage limit Get Cursor Pro")
    assert screens.quota_exhausted("usage limit reached for this week")
    assert screens.quota_left("Ask Devin to build features") is None


@pytest.mark.parametrize(
    ("harness", "prompt"),
    [
        ("claude", "This command requires approval\n Do you want to proceed?\n ❯ 1. Yes\n   4. No\n"),
        ("codex", "Would you like to run the following command?\n  1. Yes, proceed (y)\n"),
        ("devin", "Run `git log`?\n❭ 1 Yes  (Approve once)\n↵ confirm · esc cancel\n"),
        # recorded from Cursor Agent 2026.10.18 asking about switchboard's own tool, 2026-10-22 (#394)
        (
            "cursor",
            'switchboard-https: switchboard_join\n  {\n    "room": "#build"\n  }\n Run this MCP tool?\n'
            " → Run (once) (y)\n   Allowlist MCP Tool (tab)\n   Reject & propose changes (p)\n"
            "   Skip (esc or n)\n",
        ),
        # recorded from Grok Build 1.0.89 asking about a shell command in ask mode, 2026-11-22 (#851)
        (
            "grok",
            "  ┃  ›  run what was asked\n  ┃  │ touch approval-was-given\n"
            "  ┃  1 (○) Always allow: touch approval-was-given\n  ┃  3 (●) Yes, proceed\n"
            "  ┃  4 (○) No, reject (type to add feedback)\n",
        ),
    ],
)
def test_an_approval_prompt_is_recognised_so_the_driver_declines_it(harness: str, prompt: str) -> None:
    """Fails if a prompt goes unseen: the driver would type into it or wait on it, and a prompt is only ever
    declined with Esc."""
    assert screens.approval_open(harness, prompt)
    assert not screens.approval_open(harness, "● Posted pong to #build\n❯ \n  ⏸ manual mode on")


def test_grok_s_input_box_is_read_between_its_borders() -> None:
    """Grok Build's input is a box: the driver reads the text in it, so a prompt that wrapped onto two rows is
    still seen, and an empty box (``❯`` alone) is empty. Fails if a typed prompt is never seen as taken."""
    screen = (
        "  ❯ an earlier prompt, sent\n"
        "╭────────────╮\n│ ❯ Use the switchboard tools. Call join │\n│   with room #build │\n"
        "╰──── switchboard-standin ─╯\n  Enter:send\n"
    )
    assert screens.grok_input_text(screen) == "Use the switchboard tools. Call join with room #build"
    assert screens.grok_input_text("╭──╮\n│ ❯ │\n╰──╯\n") == ""
    assert screens.grok_input_text("no box at all") == ""


def test_grok_s_login_copy_is_kept_outside_the_folder_it_works_in_and_uploads_are_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#928's review (F8, F12): the live run gives Grok a temp HOME of its own and works in ``<home>/ws``, a
    subfolder of it; the copy of the person's login is ``<home>/.grok/auth.json``, outside ``ws``, so no
    tool call or workspace snapshot of Grok's can read it; and its config turns telemetry and trace uploads
    off. The harness itself writes no ``trusted_folders`` and passes no ``--trust``. Fails if the workspace
    is beside the home (as on dc5df42a: ``<run>/ws`` and ``<run>/grok-home``), if the login is under the
    workspace, or if a setting is missing."""
    real = tmp_path / "real-home"
    (real / ".grok").mkdir(parents=True)
    (real / ".grok" / "auth.json").write_text('{"synthetic": true}')
    monkeypatch.setattr(grok, "REAL_HOME", str(real))
    monkeypatch.delenv("SWITCHBOARD_GROK_BASE_URL", raising=False)
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    r = object.__new__(grok.GrokRun)
    r.base = tmp_path / "run"
    r.ws = r.workspace()
    r.ws.mkdir(parents=True)  # as ``Run.start`` makes it, before ``prepare``
    r.token = "sbat_synthetic"
    r.broker = type("B", (), {"url": "http://switchboard.localhost:1"})()
    r.prepare()
    home = Path(r.env()["HOME"]).resolve()
    ws = r.ws.resolve()
    auth = home / ".grok" / "auth.json"
    assert ws == home / "ws" and ws.is_relative_to(home)  # the workspace is under HOME
    assert (home.stat().st_mode & 0o777) == 0o700
    assert auth.read_text() == '{"synthetic": true}' and (auth.stat().st_mode & 0o777) == 0o600
    assert not auth.resolve().is_relative_to(ws)  # the login is not under the workspace
    assert not list(ws.rglob("auth.json")) and not (ws / ".grok").exists()
    assert not [f for f in home.rglob("*") if "trust" in f.name.lower()]  # no trusted_folders written
    assert not [a for a in r.argv(False) + r.argv(True) if "trust" in a.lower()]
    config = tomllib.loads((home / ".grok" / "config.toml").read_text())
    assert config["features"]["telemetry"] is False
    assert config["telemetry"]["trace_upload"] is False
    assert config["plugins"]["enabled"] == ["switchboard"]
    assert "trust" not in json.dumps(config).lower()
    r.standin = None
    r.scrub()
    assert not auth.exists()


# Grok Build 1.0.92's start-up question, as a live run saw it (the run's temp folder)
GROK_TRUST_SCREEN = """
  ~/ws

                                                       Do you trust the contents of this directory?
                                                          /tmp/sb-live-grok-hrvjdgzt/grok-home/ws

                                                 Grok Build may run or modify contents in this directory,
                                                                  posing security risks.

                                                              Yes, proceed                 y
                                                              No, quit                     n
"""
GROK_WS = "/tmp/sb-live-grok-hrvjdgzt/grok-home/ws"


def _grok_run_with_keys(screen: str) -> tuple[grok.GrokRun, list[str]]:
    r = object.__new__(grok.GrokRun)
    sent: list[str] = []
    r.session = "s"
    r.harness = "grok"
    r.stray_declined = 0
    r.ws = Path(GROK_WS)
    r.tmux = type("T", (), {"capture": lambda self, s: screen, "key": lambda self, s, k: sent.append(k)})()
    return r, sent


def test_grok_s_start_up_trust_question_is_answered_only_for_the_run_s_own_folder() -> None:
    """#928, with the maintainer's yes of 2026-11-22: at start-up the driver presses ``y`` on Grok's trust
    question when the folder it names is the run's own scratch folder, and the screen is not yet ready. The
    same question about any other folder (the person's home, a parent, a longer path), or with rows that
    don't read as Grok's, fails the run with nothing pressed. Fails if the run answers for another folder,
    answers a malformed question, or never answers its own (the 1.0.92 run stopped there)."""
    assert screens.grok_dialog(GROK_TRUST_SCREEN, {GROK_WS}) == "y"
    assert screens.grok_dialog("❯ \nShift+Tab:mode", {GROK_WS}) is None
    for other in ("/tmp/sb-live-grok-hrvjdgzt/grok-home", "/home/someone", GROK_WS + "/sub"):
        assert screens.grok_dialog(GROK_TRUST_SCREEN.replace(GROK_WS, other), {GROK_WS}) == "FAIL"
    no_yes_row = GROK_TRUST_SCREEN.replace("Yes, proceed                 y", "Yes, proceed")
    assert screens.grok_dialog(no_yes_row, {GROK_WS}) == "FAIL"

    r, sent = _grok_run_with_keys(GROK_TRUST_SCREEN)
    assert r.ready_step(GROK_TRUST_SCREEN) is False and sent == ["y"]
    elsewhere = GROK_TRUST_SCREEN.replace(GROK_WS, "/home/someone")
    r, sent = _grok_run_with_keys(elsewhere)
    with pytest.raises(AssertionError, match="never answers this one"):
        r.ready_step(elsewhere)
    assert sent == []


QUESTION = "Do you trust the contents of this directory?"
YES_ROW = "Yes, proceed                 y"
NO_ROW = "No, quit                     n"


def test_grok_s_trust_answer_reads_the_recorded_dialog_and_skips_the_header() -> None:
    """F12: the recorded 1.0.92 screen is answered ``y``. Its top line ``~/ws`` is Grok's header, above the
    question, and is not read as a path inside the dialog. Fails if the header counts, or if the dialog's
    own rows (question, folder, warning, the two choices) stop reading as one dialog."""
    assert screens.grok_dialog(GROK_TRUST_SCREEN, {GROK_WS}) == "y"
    assert GROK_TRUST_SCREEN.lstrip().startswith("~/ws")
    selected = GROK_TRUST_SCREEN.replace(YES_ROW, "❯ " + YES_ROW)
    assert screens.grok_dialog(selected, {GROK_WS}) == "y"


def test_grok_s_trust_answer_ignores_the_workspace_on_a_row_outside_the_dialog() -> None:
    """F12: the workspace's path on an unrelated row (the header, a line of output) while the dialog names
    another folder is ``FAIL``. aa90d3fc's parser took any line equal to the workspace, anywhere on the
    pane, and answered ``y`` for the other folder."""
    for where in ("header", "below"):
        screen = GROK_TRUST_SCREEN.replace(GROK_WS, "/home/someone")
        screen = f"{GROK_WS}\n{screen}" if where == "header" else f"{screen}\n{GROK_WS}\n"
        assert screens.grok_dialog(screen, {GROK_WS}) == "FAIL", where


def test_grok_s_trust_answer_fails_on_two_trust_questions() -> None:
    """F12: two lines asking the trust question (two dialogs, or one drawn over another) is ``FAIL``, even
    when both name the run's folder. aa90d3fc's parser answered ``y``."""
    dialog = f"{QUESTION}\n{GROK_WS}\n"
    screen = GROK_TRUST_SCREEN.replace(QUESTION, f"{QUESTION}\n{GROK_WS}\n\n{QUESTION}", 1)
    assert screen.count(QUESTION) == 2 and dialog in screen
    assert screens.grok_dialog(screen, {GROK_WS}) == "FAIL"


def test_grok_s_trust_answer_fails_on_a_path_between_the_folder_and_the_choices() -> None:
    """F12: between the folder and the choices only the warning text may stand; a line that looks like a
    path (``/`` or ``~``) there means the dialog names more than the one folder, and is ``FAIL``.
    aa90d3fc's parser answered ``y``."""
    for path in ("/home/someone", "~/elsewhere"):
        screen = GROK_TRUST_SCREEN.replace("posing security risks.", f"posing security risks.\n{path}")
        assert screens.grok_dialog(screen, {GROK_WS}) == "FAIL", path


def test_grok_s_trust_answer_fails_when_the_choices_are_out_of_order_or_missing() -> None:
    """F12: the two rows after the warning must be exactly "Yes, proceed  y" then "No, quit  n". Swapped,
    with the "No" row gone, or with another row between them is ``FAIL``. aa90d3fc's parser answered ``y``
    to each, since it only looked for a "Yes" row anywhere."""
    swapped = GROK_TRUST_SCREEN.replace(YES_ROW, "@@").replace(NO_ROW, YES_ROW).replace("@@", NO_ROW)
    no_quit = GROK_TRUST_SCREEN.replace(NO_ROW, "")
    between = GROK_TRUST_SCREEN.replace(YES_ROW, f"{YES_ROW}\nYes, always    a")
    for name, screen in (("swapped", swapped), ("no quit row", no_quit), ("a row between", between)):
        assert screens.grok_dialog(screen, {GROK_WS}) == "FAIL", name


def test_grok_is_told_to_run_the_scratch_script_as_given_from_its_folder() -> None:
    """The first real-login run: Grok searched the disk for ``hold.sh`` before running it, a command no rule
    allows, so the turn ended at a declined prompt. Its join prompt keeps the shared one and adds that the
    script is in its folder, to run exactly as asked. Fails if Grok's prompt loses either."""
    from harness import run as harness_run

    r = object.__new__(grok.GrokRun)
    r.name = "grok-1"
    prompt = r.join_prompt()
    assert prompt.startswith(harness_run.Run.join_prompt(r))
    assert "current folder" in prompt and "exactly that command" in prompt


def test_grok_s_trust_question_after_start_up_fails_the_run_and_is_never_answered() -> None:
    """F12: a trust question once the run is under way fails it with a clear message, and no key is sent for
    it (not even the Ctrl+C that declines a tool's prompt), even for the run's own folder. Fails if the run
    answers or declines it."""
    r, sent = _grok_run_with_keys(GROK_TRUST_SCREEN)
    with pytest.raises(AssertionError, match="never answers this one"):
        r.decline_stray_prompt()
    assert sent == []


def test_claudes_start_up_dialogs_get_only_the_answers_this_run_owns() -> None:
    """The folder-trust dialog (Down from "No, exit" first, then Enter) and the Chrome offer (Esc) are
    answered; a bypass-mode warning never is. Fails if Enter is pressed on "No, exit"."""
    no_selected = " ❯ No, exit\n   Yes, I trust this folder\n Enter to confirm"
    yes_selected = "   No, exit\n ❯ Yes, I trust this folder\n Enter to confirm"
    assert screens.claude_dialog(no_selected) == "Down"
    assert screens.claude_dialog(yes_selected) == "Enter"
    assert screens.claude_dialog("Try Claude in Chrome") == "Escape"
    assert screens.claude_dialog("1. No\n2. Yes, I accept") == "FAIL"
    assert screens.claude_dialog("● joined") is None
    assert not screens.claude_ready(no_selected)
    assert screens.claude_ready("  ⏸ manual mode on · ? for shortcuts")


def test_what_the_screens_say_about_agents_and_waits() -> None:
    assert screens.claude_agent_finished('● Agent "Run echo and hold script" finished · 4s')
    assert not screens.claude_agent_finished("● Agent(Run echo and hold script)\n  Backgrounded agent")
    assert screens.codex_ready("  GPT-6-Luna low\n› Ask Codex to do anything")
    assert not screens.codex_ready("Do you trust the contents of this directory?\n› 1. Yes")
    assert screens.codex_tokens("Token usage: total=16,642 input=16,000") == 16642
    running = (
        " ⏺ mcp__switchboard_https__wait(timeout_s=100)\n⠸⠀ Running tools · 25s (esc twice to interrupt)"
    )
    assert screens.devin_waiting(running)
    assert not screens.devin_waiting(
        " ⏺ Called say from switchboard_https\n joined\n❭ Ask Devin to build features"
    )
    assert screens.devin_ready("❭ Ask Devin to build features, fix bugs")
    assert screens.claude_resume_id(
        "Resume this session with:\nclaude --resume 45c684f8-3007-426d-9dd9-5d40a3d9f2a3"
    )


def test_what_is_in_claudes_input_box_tells_a_sent_prompt_from_an_unsent_one() -> None:
    """After Enter the prompt has to be gone from the box (it is echoed above it). Fails if the driver
    reads the echo as an unsent prompt, or an unsent one as sent: the prompt would be lost or typed twice."""
    bar = "─" * 60
    unsent = (
        f"● earlier\n{bar}\n❯ Use the switchboard tools. Call join\n  with room\n{bar}\n  ⏸ manual mode on"
    )
    sent = f"❯ Use the switchboard tools. Call join\n● joined\n{bar}\n❯ \n{bar}\n  ⏸ manual mode on"
    assert "Use the switchboard tools. Call join" in screens.claude_input_text(unsent)
    assert "Use the switchboard tools" not in screens.claude_input_text(sent)
    assert screens.claude_input_text("no box here") == ""


def test_the_live_input_line_is_the_last_one_not_the_echo_of_a_sent_prompt() -> None:
    """Codex, Devin and Cursor echo a sent prompt in their history with the same marker as the input line.
    Fails if the echo is read as an unsent prompt (Enter would be pressed on an empty box, which in Devin
    interjects) or an unsent one as sent (the prompt would be lost)."""
    sent = (
        "› Use the switchboard tools. Call join\n• Called switchboard.join\n"
        "› Ask Codex to do anything\n  GPT-6-Luna low"
    )
    unsent = "• earlier\n› You are back. Reply with one word\n  GPT-6-Luna low\n  ? for shortcuts"
    assert screens.prompt_line(sent, "›") == "Ask Codex to do anything"
    assert screens.prompt_line(unsent, "›").startswith("You are back")
    assert (
        screens.prompt_line("❭ /exit\n ⏺ done\n❭ Guide Devin while it works", "❭")
        == "Guide Devin while it works"
    )
    assert screens.prompt_line("nothing", "→") == ""


def test_the_preflight_flags_another_mcp_server_under_the_cli() -> None:
    """Fails if a stdio MCP server of the user's, started under the CLI, goes unseen (the run would not be
    isolated from the user's config), or if the plugin's own scripts or the CLI's helper are flagged."""
    ps = "\n".join(
        [
            "100 1 tmux",
            "101 100 claude --model haiku --plugin-dir /x/plugins/claude",
            "102 101 /bin/sh /x/plugins/claude/bin/listen",
            "106 102 curl -s --max-time 930 -K - -X POST -H X-Switchboard-Session: s http://switchboard.localhost:9/mcp/listen",
            "107 101 curl -sf -K - -X POST -H Content-Type: application/json --data-binary {} http://sb.example.com/mcp/session",
            "108 101 python3 /x/plugins/cursor/bin/hook pre",
            "103 101 npx -y @acme/some-mcp-server",
            "104 103 node /Users/someone/.npm/_npx/abc/node_modules/.bin/some-mcp-server",
            "105 101 node /tmp/h/.npm/_npx/9/node_modules/.bin/typescript-language-server",
            "200 1 uvx unrelated-mcp",
        ]
    )
    procs = preflight.parse(ps)
    assert sorted(x.split(":")[0] for x in preflight.problems(101, procs=procs)) == ["103", "104", "105"]
    assert sorted(x.split(":")[0] for x in preflight.problems(101, ("typescript",), procs=procs)) == [
        "103",
        "104",
    ]
    assert preflight.problems(102, procs=procs) == []


def test_cursors_own_worker_server_is_its_helper_and_a_look_alike_is_not() -> None:
    """Cursor Agent 2026.11.19 starts its own worker on a resume after a long idle: its bundled node running
    its own index.js. Fails if that is flagged as another MCP server (the resume test then fails, as it did
    live after #885's long park), or if a look-alike is let through: another install's index.js (another
    version, or the same version in another folder), a script elsewhere named the same, a command that only
    ends in the worker's shape, or the worker with arguments added."""
    v = "/tmp/h/.local/share/cursor-agent/versions"
    ver = "2026.11.19-f005e9d"
    ps = "\n".join(
        [
            "100 1 tmux",
            f"101 100 {v}/2026.11.19-f005e9d/node {v}/2026.11.19-f005e9d/index.js",
            f"102 101 {v}/2026.11.19-f005e9d/node {v}/2026.11.19-f005e9d/index.js worker-server",
            f"103 101 {v}/2026.11.19-f005e9d/node {v}/2026.10.18-0000000/index.js worker-server",
            "104 101 node /tmp/evil/index.js worker-server",
            f"105 101 {v}/2026.11.19-f005e9d/node {v}/2026.11.19-f005e9d/index.js worker-server --mcp x",
            "106 101 node /tmp/h/.npm/_npx/9/node_modules/.bin/typescript-language-server",
            f"107 101 {v}/{ver}/node /tmp/cursor-agent/versions/{ver}/index.js worker-server",
            f"108 101 node /tmp/server.js {v}/{ver}/node {v}/{ver}/index.js worker-server",
        ]
    )
    procs = preflight.parse(ps)
    flagged = sorted(x.split(":")[0] for x in preflight.problems(101, cursor.CursorRun.helpers, procs=procs))
    assert flagged == ["103", "104", "105", "107", "108"]
    assert preflight.is_helper(procs[2][2], cursor.CursorRun.helpers)
    assert not preflight.is_helper(procs[4][2], cursor.CursorRun.helpers)


def test_cursor_quota_and_login_failures_are_named() -> None:
    """Fails if a Cursor account that can't make a call is not told apart from one that failed otherwise."""
    assert (
        cursor.unavailable("ActionRequiredError: You've hit your usage limit")
        == "the account has hit its usage limit"
    )
    assert "not logged in" in (cursor.unavailable("Error: Not logged in") or "")
    assert cursor.unavailable("ok") is None


def test_cursor_login_failure_on_macos_says_the_keychain_is_why() -> None:
    """On macOS Cursor's login is in the Keychain, which the run's temp home can't see, so a logged-in
    Cursor still reads as not logged in (#530). The skip says so and says to use Linux, and elsewhere it
    keeps pointing at ``agent login``. Fails if the macOS line is the plain one (a person logs in again and
    sees the same skip) or if the Keychain note leaks into the Linux line."""
    mac = cursor.unavailable("Error: Not logged in", platform="darwin") or ""
    assert "Keychain" in mac and "Linux" in mac and "agent login" not in mac
    linux = cursor.unavailable("Error: Not logged in", platform="linux") or ""
    assert "agent login" in linux and "Keychain" not in linux
    assert cursor.unavailable("ActionRequiredError: You've hit your usage limit", platform="darwin") == (
        "the account has hit its usage limit"
    )


# ------------------------------------------------------------------- config
def test_claudes_settings_hold_the_plugins_options_and_no_unattended_authority() -> None:
    """The ``--settings`` file gives the ``--plugin-dir`` plugin its address and token, allows switchboard's
    tools and the scratch scripts, denies cross-session messaging; the launch is permission mode manual with
    user settings off. Fails if a bypass switch or a broad allow rule creeps in."""
    s = claude.settings_json("http://switchboard.localhost:1", "sbat_x")
    assert s["pluginConfigs"] == {
        "switchboard@inline": {"options": {"server_url": "http://switchboard.localhost:1", "token": "sbat_x"}}
    }
    assert set(s["permissions"]["allow"]) == {
        claude.TOOLS, "Bash(sh *hold.sh *)", "Bash(bash *hold.sh *)", "Bash(echo *)",
    }  # fmt: skip
    assert {"SendMessage", "ListAgents"} <= set(s["permissions"]["deny"])
    argv = claude.argv(Path("/p"), Path("/s.json"), resume=False)
    assert argv[argv.index("--permission-mode") + 1] == "manual"
    assert argv[argv.index("--setting-sources") + 1] == "project,local"
    assert argv[argv.index("--model") + 1] == "haiku"
    assert "--continue" in claude.argv(Path("/p"), Path("/s.json"), resume=True)
    assert not [a for a in argv if "dangerously" in a or "bypass" in a.lower()]


def test_a_sign_in_run_types_no_token_and_copies_only_the_login() -> None:
    """A run that signs in through the browser (#488) gives the plugin its address and no token, with the
    same permission rules, and starts Claude Code with a throwaway config directory holding the account's
    login and none of the real file's other secrets (its servers' tokens, its plugins' settings). A first
    run answers its two start-up screens with Enter and nothing else. Fails if a token option creeps in,
    another secret is copied, or the onboarding keys press anything else."""
    s = claude.settings_json("http://localhost:1", None)
    assert s["pluginConfigs"] == {"switchboard@inline": {"options": {"server_url": "http://localhost:1"}}}
    assert s["permissions"] == claude.settings_json("http://localhost:1", "sbat_x")["permissions"]
    creds = {
        "claudeAiOauth": {"accessToken": "a"},
        "mcpOAuth": {"other": "secret"},
        "pluginSecrets": {"p": "s"},
    }
    assert claude_signin.login_only(creds) == {"claudeAiOauth": {"accessToken": "a"}}
    assert screens.claude_onboarding(" Choose the text style that looks best with your terminal") == "Enter"
    assert (
        screens.claude_onboarding(
            " Security notes:\n 1. Claude can make mistakes.\n Press Enter to continue…"
        )
        == "Enter"
    )
    assert screens.claude_onboarding("Yes, I trust this folder") is None
    assert screens.claude_onboarding("Press Enter to continue") is None  # not the security notes
    assert screens.claude_onboarding("Yes, I accept") is None  # a bypass-mode warning is never answered here


def test_codex_runs_with_approvals_on_request_and_its_hooks_trusted_at_their_hash() -> None:
    """Fails if Codex is launched with approvals off or a wider sandbox, or if a hook of the plugin is left
    untrusted (Codex would skip it and every wake would fail silently)."""
    hooks = [
        {"key": "switchboard@switchboard:hooks/hooks.json:stop:0:0", "currentHash": "sha256:aa"},
        {"key": "switchboard@switchboard:hooks/hooks.json:post_tool_use:0:0", "currentHash": "sha256:bb"},
    ]
    toml = codex.config_toml(
        "http://switchboard.localhost:9", Path("/tmp/ws"), hooks, extra="[marketplaces.x]\n"
    )
    assert '[mcp_servers.switchboard]\nurl = "http://switchboard.localhost:9/mcp"' in toml
    assert 'bearer_token_env_var = "SWITCHBOARD_AGENT_TOKEN"' in toml and "tool_timeout_sec = 86400" in toml
    assert 'trusted_hash = "sha256:aa"' in toml and 'trusted_hash = "sha256:bb"' in toml
    assert '[projects."/tmp/ws"]\ntrust_level = "trusted"' in toml
    assert "apps = false" in toml and "remote_plugin = false" in toml
    assert "sbat_" not in toml, "the token is in the child's environment, never in a file"
    argv = codex.argv(Path("/tmp/ws"), None, resume=False)
    assert argv[argv.index("-a") + 1] == "on-request" and argv[argv.index("-s") + 1] == "workspace-write"
    assert not [a for a in argv if "dangerously" in a or "never" in a or "danger-full-access" in a]
    assert codex.argv(Path("/w"), "01a16105-984c-77f3-832d-84cb907730d0", True)[:3] == [
        "codex", "resume", "01a16105-984c-77f3-832d-84cb907730d0",
    ]  # fmt: skip
    assert codex.argv(Path("/w"), None, True)[1:3] == ["resume", "--last"]
    assert codex.resume_id(
        "To continue this session, run:\n  codex resume 01a16105-984c-77f3-832d-84cb907730d0"
    )


def test_codex_live_config_exercises_the_installed_local_header_helper() -> None:
    """The real CLI must claim a process key, not just pass a synthetic header in broker tests (#637)."""
    import shlex
    import tomllib

    configured = tomllib.loads(codex.config_toml("https://example.com", Path("/tmp/ws"), []))
    assert configured["mcp_servers"]["switchboard"]["http_headers_helper"] == (
        "sh " + shlex.quote(str(codex.plugin_dir() / "bin" / "headers"))
    )


def test_codex_composite_hook_hash_trusts_both_definition_and_content() -> None:
    """0.166.0 returns definition/content in currentHash. Writing that whole value as trusted_hash
    leaves every hook modified: the TUI stops at review before the first join (#635). Each half must
    reach its own state field, keeping distinct definitions and changed content distinct."""
    hooks = [
        {"key": "plugin:stop:0:0", "currentHash": "sha256:aa/sha256:cc"},
        {"key": "plugin:post_tool_use:0:0", "currentHash": "sha256:bb/sha256:cc"},
        {"key": "plugin:stop:1:0", "currentHash": "sha256:aa/sha256:dd"},
    ]
    cfg = tomllib.loads(codex.config_toml("http://switchboard.localhost:9", Path("/tmp/ws"), hooks))
    assert cfg["hooks"]["state"] == {
        "plugin:stop:0:0": {"trusted_hash": "sha256:aa", "trusted_content_hash": "sha256:cc"},
        "plugin:post_tool_use:0:0": {"trusted_hash": "sha256:bb", "trusted_content_hash": "sha256:cc"},
        "plugin:stop:1:0": {"trusted_hash": "sha256:aa", "trusted_content_hash": "sha256:dd"},
    }


def test_devins_project_config_is_the_plugins_with_its_path_and_nothing_imported() -> None:
    """Fails if a hook still points at the placeholder path, if another tool's config is imported, or if the
    allow list is wider than switchboard's own tools and the scratch script."""
    cfg = devin.project_config(REPO / "plugins" / "devin")
    commands = [h["command"] for groups in cfg["hooks"].values() for g in groups for h in g["hooks"]]
    assert commands and all(c.startswith(str(REPO / "plugins" / "devin" / "bin" / "hook")) for c in commands)
    assert "/ABSOLUTE/PATH/TO" not in json.dumps(cfg)
    assert not any(cfg["read_config_from"].values())
    assert set(cfg["permissions"]["allow"]) == {f"mcp__switchboard_https__{t}" for t in devin.TOOLS} | set(
        devin.ALLOW_EXTRA
    )
    entry = devin.mcp_config("http://switchboard.localhost:9", "sbat_x")["mcpServers"]["switchboard_https"]
    assert (
        entry["url"] == "http://switchboard.localhost:9/mcp"
        and entry["headers"]["Authorization"] == "Bearer sbat_x"
    )
    assert "--respect-workspace-trust" in devin.argv(False) and "--continue" in devin.argv(True)


def test_cursors_project_config_reads_the_address_and_token_from_the_environment() -> None:
    """Fails if the token or the address is written into a file, or a plugin variable is left unfilled."""
    plugin = REPO / "plugins" / "cursor"
    mcp = cursor.project_mcp(plugin)
    text = json.dumps(mcp)
    assert "${env:SWITCHBOARD_URL}/mcp" in text and "${env:SWITCHBOARD_AGENT_TOKEN}" in text
    hooks = json.dumps(cursor.project_hooks(plugin))
    assert "CURSOR_PLUGIN_ROOT" not in hooks and str(plugin) in hooks
    assert cursor.argv(False)[:3] == ["agent", "--model", "auto"]


def test_cursors_project_permissions_allow_switchboards_tools_and_the_scratch_script_only() -> None:
    """Approving the server (``agent mcp enable``) doesn't approve its tools: the first live run stopped at
    "Run this MCP tool?" on ``switchboard_join`` (#394). Fails if a tool is missing from the allow rules, if
    a broad rule creeps in (a wildcard server or tool, a bare ``Shell(sh)``, a read or write rule), or if
    the launch switches approvals off."""
    cli = cursor.project_cli()
    assert set(cli) == {"permissions"} and cli["permissions"]["deny"] == []
    allow = cli["permissions"]["allow"]
    assert [a for a in allow if a.startswith("Mcp(")] == [
        f"Mcp(switchboard-https:switchboard_{t})" for t in cursor.TOOLS
    ]
    assert len(cursor.TOOLS) == 13 and {"join", "say", "wait", "status", "board"} <= set(cursor.TOOLS)
    assert [a for a in allow if not a.startswith("Mcp(")] == ["Shell(sh hold.sh)"]
    assert not any("*" in a for a in allow), allow
    assert not {"--force", "--yolo", "--approve-mcps", "--sandbox"} & set(
        cursor.argv(False) + cursor.argv(True)
    )


def reaches(groups: list[dict], tool: str) -> bool:
    """Does any of these hook groups run for ``tool``? No matcher or an empty one matches every tool; any
    other is a regular expression searched in the tool's name."""
    return any(g.get("matcher") in (None, "", "*") or re.search(g["matcher"], tool) for g in groups)


@pytest.mark.parametrize(
    ("run", "post_hooks", "shell"),
    [
        (
            cursor.CursorRun,
            lambda: [
                g
                for ev in ("postToolUse", "postToolUseFailure")
                for g in cursor.project_hooks(REPO / "plugins" / "cursor")["hooks"][ev]
            ],
            "Shell",
        ),
        (
            devin.DevinRun,
            lambda: devin.project_config(REPO / "plugins" / "devin")["hooks"]["PostToolUse"],
            "exec",
        ),
    ],
    ids=["cursor", "devin"],
)
def test_the_mid_task_expectation_follows_what_the_tool_hooks_can_do(
    run: type, post_hooks: Callable[[], list[dict]], shell: str
) -> None:
    """A message for a busy session reaches it as hook context after a tool call, any tool's, when the
    plugin's post-tool hooks run after a shell command (#493, as Claude Code's and Codex's do, #422): then
    only ``hook_ctx`` is right. While they ran after switchboard's own tools only, a shell command ran none
    and the message came with the next switchboard call (``say``, ``read``, ``wait``, seen live, #394). Fails
    if the live test expects the looser set once the hooks cover other tools (it would pass a plugin that no
    longer delivers after a shell command), or the tighter one while they don't."""
    after_a_shell = reaches(post_hooks(), shell)
    expected = {"hook_ctx"} if after_a_shell else {"say", "read", "wait", "hook_ctx"}
    assert set(run.mid_paths) == expected, (after_a_shell, run.mid_paths)
    assert after_a_shell, "the plugin's hooks no longer run after a shell command (#493)"


def test_the_drift_check_names_the_files_that_changed() -> None:
    before = {".claude/settings.json": "a", ".claude.json": "x", ".codex/config.toml": None}
    after = {".claude/settings.json": "b", ".claude.json": "y", ".codex/config.toml": None}
    fail, info = drift.compare(before, after)
    assert fail == ["~/.claude/settings.json"] and info == ["~/.claude.json"]
    assert drift.compare(before, before) == ([], [])


def test_the_child_path_carries_the_cli_and_the_system_not_this_processes_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness import run

    monkeypatch.setattr(run, "REAL_PATH", f"{REPO}/.venv/bin:/opt/plugin/bin:/usr/bin:/bin")
    path = run.child_path("sh")
    assert path.endswith(run.SYSTEM_PATH) and "/opt/plugin/bin" not in path and ".venv" not in path


def test_tmux_is_found_where_it_is_installed_and_the_child_path_stays_allowlisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tmux lives in ``/opt/homebrew/bin`` on a Mac, which the children's PATH (the CLI's directory and the
    system's) does not carry, so ``Tmux.bin`` used to fall back to a bare ``tmux`` that the clean environment
    could not run, and teardown crashed (#529). It is looked up in the PATH pytest started with. Fails if
    ``bin`` is not the absolute path found there, or if finding it widened the children's PATH."""
    from harness import run, tmuxdrv

    brew = tmp_path / "opt" / "homebrew" / "bin"
    brew.mkdir(parents=True)
    fake = brew / "tmux"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    nothing = tmp_path / "empty"
    nothing.mkdir()
    monkeypatch.setattr(run, "REAL_PATH", f"{brew}:{nothing}")
    monkeypatch.setattr(run, "SYSTEM_PATH", str(nothing))  # a box whose system directories have no tmux
    r = run.Run("t")
    try:
        assert r.tmux.bin == str(fake)
        assert str(brew) not in r.path and str(brew) not in r.tmux.env["PATH"]
    finally:
        r.broker.cleanup()
    assert tmuxdrv.Tmux("x", str(nothing)).bin == "tmux"  # nowhere to look: the old fallback, unchanged


def test_stop_stops_the_broker_and_sweeps_when_tmux_cannot_be_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tmux that can't be run (``FileNotFoundError`` on a Mac, #529) used to raise out of ``stop`` before
    the broker was stopped or the sweep ran, so every such run leaked its broker. Fails if the broker is not
    stopped, the sweep does not run, the results are not recorded, or the original error is swallowed."""
    from harness import run

    calls: list[str] = []

    class BrokenTmux:
        def capture(self, *a: Any, **k: Any) -> str:
            return "screen"

        def kill_server(self) -> None:
            calls.append("tmux")
            raise FileNotFoundError(2, "No such file or directory", "tmux")

    class FakeBroker:
        base = Path("/nowhere")

        def stop(self) -> None:
            calls.append("broker")

        def cleanup(self) -> None:
            calls.append("cleanup")

    r = run.Run("t")
    r.broker.cleanup()
    r.broker, r.tmux = FakeBroker(), BrokenTmux()  # type: ignore[assignment]
    monkeypatch.setattr(r, "sweep", lambda: calls.append("sweep") or ["leftover"])
    monkeypatch.setattr(run.drift, "compare", lambda before, after: ([], []))
    monkeypatch.setattr(run.drift, "snapshot", dict)
    with pytest.raises(FileNotFoundError):
        r.stop()
    assert calls == ["tmux", "broker", "sweep", "cleanup"]
    assert r.results["leftover_processes"] == ["leftover"]
    assert r.results["teardown_error"].startswith("FileNotFoundError")


def test_a_clis_environment_reaches_it_through_a_script_and_never_a_command_line(tmp_path: Path) -> None:
    """The agent token is in the child's environment, not in any argv: tmux is given ``env -i /bin/sh
    <script>``, and the script (0700) holds the exports. Fails if the token is in the command tmux is
    given, if the script is readable by others, or if the CLI doesn't get exactly that environment."""
    from harness import tmuxdrv

    token = "sbat_" + "x" * 43
    env = {"PATH": "/usr/bin:/bin", "SWITCHBOARD_AGENT_TOKEN": token, "ODD": 'it\'s a "value" with $dollars'}
    command = tmuxdrv.launch_command(
        tmp_path / "launch-a1.sh", env, ["sh", "-c", 'echo "$SWITCHBOARD_AGENT_TOKEN|$ODD|$HOME|$USER"']
    )
    assert token not in command and command.startswith("env -i /bin/sh ")
    assert (tmp_path / "launch-a1.sh").stat().st_mode & 0o777 == 0o700
    r = subprocess.run(
        ["sh", "-c", command], env={"HOME": "/leak", "USER": "leak", "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, timeout=20,
    )  # fmt: skip
    assert r.stdout.strip() == f'{token}|it\'s a "value" with $dollars||', r


def test_the_scratch_script_waits_for_the_go_flag_and_gives_up(tmp_path: Path) -> None:
    """``hold.sh`` marks that it started, waits for ``<name>.go`` and ends at once when it exists. Fails if
    it doesn't touch ``<name>.started`` (the test would never see the call in flight) or ignores the flag."""
    from harness.run import HOLD_SH

    (tmp_path / "hold.sh").write_text(HOLD_SH)
    (tmp_path / "t.go").touch()
    r = subprocess.run(["sh", "hold.sh", "t"], cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert (
        r.stdout.strip() == "released t"
        and (tmp_path / "t.started").exists()
        and (tmp_path / "t.done").exists()
    )
    assert "150" in HOLD_SH, "a held call must end by itself so a failed run leaves nothing waiting"


def test_scenarios_name_what_they_check() -> None:
    """Every scenario function has a docstring that says what it checks and which bug it catches."""
    for name in (
        "join_and_say",
        "idle_wake",
        "mid_task",
        "subagent",
        "quit_offline",
        "resume",
        "revoked_token",
    ):
        assert (getattr(scenarios, name).__doc__ or "").strip(), name


# ----------------------------------------------------------------- the sweep
class FakeTime:
    """The sweep's clock: ``sleep`` moves ``monotonic``, so a grace period passes at once and exactly."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def a_run_that_sweeps(
    monkeypatch: pytest.MonkeyPatch, base: str, tables: list[dict[int, str]]
) -> tuple[Any, list[tuple[int, int]]]:
    """A ``Run`` in a temp directory ``base`` whose process table is ``tables``, one for each look (the last
    one repeats), on a fake clock, and a ``kill`` that records instead of killing."""
    from harness import run

    looks = list(tables)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(run, "list_processes", lambda: dict(looks.pop(0) if len(looks) > 1 else looks[0]))
    monkeypatch.setattr(run, "time", FakeTime())
    monkeypatch.setattr(run.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    r = object.__new__(run.Run)
    r.base = Path(base)
    return r, killed


def test_the_ps_table_is_read_into_pids_and_whole_command_lines() -> None:
    """``parse_ps`` takes a padded pid and the rest of the line, inner spacing and all, as the command, and
    skips what is not a process line (a header, a blank line, text). Fails if a padded pid isn't read (the
    sweep would find nothing and report a clean teardown), or if a command is cut at its first space (the
    run's temp directory is usually in a later argument)."""
    from harness import run

    table = "    1 /sbin/init splash\n 4242 node  /x/server.js --port 1\n\nPID COMMAND\nnot a process\n"
    assert run.parse_ps(table) == {1: "/sbin/init splash", 4242: "node  /x/server.js --port 1"}


def test_the_process_list_is_asked_of_ps_and_never_of_proc(monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS has no ``/proc``: the list must come from ``ps -axo pid=,command=``, which prints the same two
    columns there and on Linux. Fails if the list is read some other way, or ``ps`` is asked for another
    shape (a header or a third column would not parse)."""
    from harness import run

    asked: list[list[str]] = []

    def fake_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="    7 sleep 60 /x\n", stderr="")

    monkeypatch.setattr(run.subprocess, "run", fake_run)
    assert run.list_processes() == {7: "sleep 60 /x"}
    assert asked == [["ps", "-axo", "pid=,command="]]


def test_a_ps_that_fails_is_an_error_and_not_an_empty_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """A table that could not be read must not pass for 'nothing is left': the sweep would end a teardown as
    clean with a process still alive. Fails if a ``ps`` that exits non-zero gives back an empty table."""
    from harness import run

    monkeypatch.setattr(run, "PS_COMMAND", [sys.executable, "-c", "import sys; sys.exit(3)"])
    with pytest.raises(subprocess.CalledProcessError):
        run.list_processes()


def test_the_real_ps_lists_a_child_by_the_directory_on_its_command_line(tmp_path: Path) -> None:
    """The stubbed tests can't say whether this machine's ``ps`` prints what ``parse_ps`` reads, so this one
    runs it: a child that has a temp directory as an argument is in the table under its own pid, with that
    argument, and so is this process. Fails if the table is empty or has another shape. The child is
    started (``Popen`` returns once it has exec'd) before the table is read, so nothing waits for it."""
    from conftest import child_env
    from harness import run

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)", str(tmp_path)],
        env=child_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        table = run.list_processes()
    finally:
        child.kill()
        child.wait()
    assert str(tmp_path) in table[child.pid]
    assert os.getpid() in table


def a_run_with_ps_output(
    monkeypatch: pytest.MonkeyPatch, base: str, stdout: str, returncode: int = 0, stderr: str = ""
) -> tuple[Any, list[list[str]]]:
    """A ``Run`` in a temp directory ``base`` whose ``ps`` prints ``stdout`` (and exits ``returncode``), and
    the argument lists ``ps`` was asked with."""
    from harness import run

    asked: list[list[str]] = []

    def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        asked.append(argv)
        if kw.get("check") and returncode:
            raise subprocess.CalledProcessError(returncode, argv, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(run.subprocess, "run", fake_run)
    r = object.__new__(run.Run)
    r.base = Path(base)
    return r, asked


def test_the_failure_dump_lists_the_runs_processes_and_not_others(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dump of a failed live test names what of the run is still alive: the processes whose command line
    holds the run's temp directory, and no others. It asks ``ps`` in the form macOS and Linux both accept (the
    one the sweep uses). Fails if the dump asks for ``etimes`` (a Linux-only keyword, so on macOS ``ps``
    fails and the section is empty), or lists a process of another run."""
    from harness import run

    table = (
        "  101 node /tmp/run-a/listener.js --port 1\n"
        "  102 /usr/bin/tmux -S /tmp/run-b/tmux.sock\n"
        "  103 claude --plugin-dir /tmp/run-a/plugin\n"
    )
    r, asked = a_run_with_ps_output(monkeypatch, "/tmp/run-a", table)
    text = r._processes_text()
    assert asked == [run.PS_COMMAND]
    assert "101 node /tmp/run-a/listener.js --port 1" in text
    assert "103 claude --plugin-dir /tmp/run-a/plugin" in text
    assert "run-b" not in text


def test_the_failure_dump_cuts_a_long_command_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process line in the dump is cut to 150 characters, so one huge command line doesn't bury the rest.
    Fails if the cut is dropped."""
    r, _ = a_run_with_ps_output(monkeypatch, "/tmp/run-a", f"  7 node /tmp/run-a/{'x' * 400}\n")
    assert len(r._processes_text()) == 150


def test_a_failing_ps_is_an_error_line_in_the_failure_dump(monkeypatch: pytest.MonkeyPatch) -> None:
    """When ``ps`` itself fails, the dump says so, with its status and what it printed on stderr, instead
    of an empty section that reads as 'nothing was alive'. Fails if a ``ps`` that exits non-zero gives back
    an empty string."""
    r, _ = a_run_with_ps_output(monkeypatch, "/tmp/run-a", "", returncode=1, stderr="ps: unknown option -- e")
    text = r._processes_text()
    assert text.startswith("<processes unavailable:")
    assert "status 1" in text
    assert "unknown option" in text


def test_a_run_with_nothing_alive_says_so_in_the_failure_dump(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``ps`` that works and finds none of the run's processes is told apart from one that failed: the
    section says nothing is alive. Fails if that section is empty, which reads like the failing case."""
    r, _ = a_run_with_ps_output(monkeypatch, "/tmp/run-a", "  102 /usr/bin/tmux -S /tmp/run-b/tmux.sock\n")
    assert "none" in r._processes_text()


def test_the_sweep_kills_what_holds_the_run_directory_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every process whose command line holds the run's temp directory is reported and killed (a daemon the
    CLI started, a tmux server); one that doesn't is left alone, even if it is another run's; and this
    process is never touched, though its own command line may hold the directory. Fails if a leftover is
    missed (it would outlive the test), another run's process is killed, or the test process is."""
    base = str(tmp_path / "sb-live-abc")
    table = {
        1: "/sbin/init splash",
        os.getpid(): f"python -m pytest {base}",
        101: f"codex app-server --listen unix://{base}/home/codex.sock",
        102: f"codex app-server --listen unix://{tmp_path}/sb-live-other/home/codex.sock",
        103: f"tmux -L sb-live-codex-1 new-session -c {base}/ws",
    }
    r, killed = a_run_that_sweeps(monkeypatch, base, [table])
    assert r.sweep(grace=0) == [table[101], table[103]]
    assert killed == [(101, signal.SIGKILL), (103, signal.SIGKILL)]


def test_the_sweep_lets_a_process_that_is_ending_finish_and_does_not_wait_for_more(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """After their tmux server and broker are gone, processes get a moment to end by themselves. Fails if a
    process that ends within the grace period is killed and reported (a clean shutdown would show up as a
    leftover), or if the sweep goes on waiting once nothing is left."""
    from harness import run

    base = str(tmp_path / "sb-live-abc")
    slow = {101: f"codex app-server {base}"}
    r, killed = a_run_that_sweeps(monkeypatch, base, [slow, slow, {}])
    assert r.sweep(grace=8.0) == [] and killed == []
    assert run.time.now == pytest.approx(0.4), "it waited out more than the two looks it needed"


def test_the_sweep_kills_a_process_that_outlasts_the_grace_period(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A process that is still there when the grace period is over is killed and reported, and the sweep
    ends. Fails if the sweep gives up early (a leftover is missed) or never gives up (the teardown hangs)."""
    from harness import run

    base = str(tmp_path / "sb-live-abc")
    stuck = {101: f"codex app-server {base}"}
    r, killed = a_run_that_sweeps(monkeypatch, base, [stuck])
    assert r.sweep(grace=1.0) == [stuck[101]] and killed == [(101, signal.SIGKILL)]
    assert run.time.now >= 1.0


# --------------------------------------------------------------- the opt-in
def test_a_harness_runs_only_when_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """The opt-in is the harness's name (or ``all``) in ``SWITCHBOARD_LIVE``, and the CLIs and tmux must be
    there. Fails if a harness runs without being named, or if a missing CLI is not named in the reason. The
    PATH lookup is faked: a CI runner may have no tmux."""
    monkeypatch.setattr(
        world.shutil, "which", lambda name, path=None: None if name == "no-such-cli" else "/bin/x"
    )
    monkeypatch.delenv("SWITCHBOARD_LIVE", raising=False)
    assert "SWITCHBOARD_LIVE=claude" in (world.skip_reason("claude", "sh") or "")
    monkeypatch.setenv("SWITCHBOARD_LIVE", "codex, devin")
    assert world.skip_reason("codex", "sh") is None and world.skip_reason("claude", "sh")
    monkeypatch.setenv("SWITCHBOARD_LIVE", "all")
    assert world.skip_reason("cursor", "sh") is None
    assert "no-such-cli" in (world.skip_reason("cursor", "no-such-cli") or "")


def test_a_plain_pytest_skips_every_live_module() -> None:
    """With no ``SWITCHBOARD_LIVE`` the seventeen live modules (fourteen harness runs, Talk with the real
    speech model, and the meeting self-test and its hosted variant, which start containers and join a real
    call) are collected and skipped, each with the line that says how to run it, and nothing is run. (The
    hosted variant imports the self-test, whose skip it shares, so that line shows twice.) Fails if a live
    module starts a broker, a container or a CLI on import, or if one is added without the opt-in."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SWITCHBOARD", "CLAUDE", "CODEX"))}
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/live", "-q", "-rs", "-p", "no:cacheprovider", "-m", "live"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    out = r.stdout + r.stderr
    assert r.returncode in (0, 5), out  # 5: no test was collected, every module skipped itself
    assert "17 skipped" in out and "passed" not in out and "failed" not in out, out
    for h in ("claude", "codex", "devin", "cursor", "opencode", "grok", "antigravity", "talk", "meeting"):
        assert f"SWITCHBOARD_LIVE={h}" in out, out
    assert sorted(p.name for p in (LIVE).glob("test_live_*.py")) == [
        "test_live_antigravity.py",
        "test_live_antigravity_two_servers.py",
        "test_live_claude.py",
        "test_live_claude_host.py",
        "test_live_claude_long_wait.py",
        "test_live_claude_mine.py",
        "test_live_claude_signin.py",
        "test_live_codex.py",
        "test_live_codex_bridge.py",
        "test_live_cursor.py",
        "test_live_devin.py",
        "test_live_grok.py",
        "test_live_opencode.py",
        "test_live_restart.py",
        "test_live_talk.py",
    ]


# ------------------------------------------------------- Antigravity CLI (#1246): written from the issue's
# measurements; no screen of agy's own dialogs was recorded, so these are what the driver is held to
AGY_WS = "/tmp/sb-live-antigravity-abc123/ws"
AGY_TRUST_SCREEN = f"""Accessing workspace:

{AGY_WS}

Do you trust the contents of this project?

Antigravity CLI requires permission to read, edit, and execute files here.

> Yes, I trust this folder
  No, exit

  ↑/↓ Navigate · enter Confirm
                                                                 Gemini Helium · low
"""


def test_agy_s_start_up_trust_question_is_answered_only_for_the_run_s_own_folder() -> None:
    """The driver presses Enter on agy's trust question (its screen as recorded, 1.6.4) for the run's own
    scratch folder, and nothing else: no question is None; another folder, no folder, two questions, another
    highlighted answer or another layout is FAIL (the run fails and answers nothing)."""
    assert screens.antigravity_dialog(AGY_TRUST_SCREEN, {AGY_WS}) == "Enter"
    assert screens.antigravity_dialog("> \n? for shortcuts", {AGY_WS}) is None
    for other in ("/tmp/sb-live-antigravity-abc123", "/home/someone", AGY_WS + "/sub", "~", ""):
        assert screens.antigravity_dialog(AGY_TRUST_SCREEN.replace(AGY_WS, other), {AGY_WS}) == "FAIL", other
    assert screens.antigravity_dialog(AGY_TRUST_SCREEN * 2, {AGY_WS}) == "FAIL"
    no_first = AGY_TRUST_SCREEN.replace("> Yes, I", "  Yes, I").replace("  No, exit", "> No, exit")
    assert screens.antigravity_dialog(no_first, {AGY_WS}) == "FAIL"
    more = AGY_TRUST_SCREEN.replace("files here.", "files here.\nAlso trust /home/someone")
    assert screens.antigravity_dialog(more, {AGY_WS}) == "FAIL"


def test_agy_s_input_box_and_tool_prompt_are_read_from_the_screen() -> None:
    """The text typed in agy is what follows ``>`` between the last two rules; its tool prompt is ``Allow
    calling this tool?`` or the numbered ``Yes, allow`` list, which the driver declines with Esc. Fails if a
    prompt on the screen is missed (typed text would answer it) or an idle screen reads as one."""
    rule = "─" * 40
    assert (
        screens.antigravity_input_text(f"output\n{rule}\n> hello there\n{rule}\n  ? for shortcuts")
        == "hello there"
    )
    assert screens.antigravity_input_text(f"{rule}\n>\n{rule}\n") == ""
    assert screens.antigravity_input_text("no box") == ""
    assert screens.approval_open("antigravity", "Allow calling this tool?\n1. Yes, allow\n2. No")
    assert screens.approval_open("antigravity", "  1. Yes, allow once\n  2. Yes, allow always\n")
    assert not screens.approval_open("antigravity", f"{rule}\n>\n{rule}\n  ? for shortcuts")
    assert not screens.approval_open("antigravity", f"{rule}\n>\n{rule}\n  esc to cancel")


def test_agy_s_home_holds_the_plugin_values_and_links_the_sign_in_instead_of_copying_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live run gives agy a temp HOME of its own, with the person's sign-in linked (a link to the real
    file, removed by the run's scrub and never the file) and the first-run screens' file copied; ``agy plugin
    install`` runs on this checkout's plugin in that home; config.json (mode 0600) holds the address and the
    token as the plugin's values, and settings.json the allow rules and ``request-review``. The command has
    ``--model`` and, for a resume, ``--continue``, and nothing that skips an approval or a trust question.
    Fails if the sign-in is copied, the token lands anywhere else, or an approval is switched off."""
    real = tmp_path / "real-home"
    for rel in antigravity.LINKED:
        (real / rel).parent.mkdir(parents=True, exist_ok=True)
        (real / rel).write_text("synthetic sign-in")
    onboarding = real / antigravity.COPIED[0]
    onboarding.parent.mkdir(parents=True, exist_ok=True)
    onboarding.write_text("{}")
    monkeypatch.setattr(antigravity, "REAL_HOME", str(real))
    monkeypatch.delenv("SWITCHBOARD_LIVE_AGY_MODEL", raising=False)
    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        antigravity.subprocess, "run", lambda argv, env, **kw: calls.append((argv, env)) or None
    )
    r = object.__new__(antigravity.AntigravityRun)
    r.base = tmp_path / "run"
    r.path = "/usr/bin"
    r.ws = r.base / "ws"
    r.ws.mkdir(parents=True)
    r.token = "sbat_synthetic"
    r.broker = type("B", (), {"url": "http://switchboard.localhost:1"})()
    r.prepare()
    home = Path(r.env()["HOME"])
    assert home == r.base / "agy-home" and (home.stat().st_mode & 0o777) == 0o700
    assert r.env()["SSH_CONNECTION"] == "127.0.0.1 1 127.0.0.1 22"
    for rel in antigravity.LINKED:
        assert (home / rel).is_symlink() and (home / rel).resolve() == (real / rel).resolve()
    assert (home / antigravity.COPIED[0]).read_text() == "{}" and not (
        home / antigravity.COPIED[0]
    ).is_symlink()
    [(argv, env)] = calls
    assert argv == ["agy", "plugin", "install", str(REPO / "plugins" / "antigravity")] and env["HOME"] == str(
        home
    )
    config = home / ".gemini" / "config" / "config.json"
    assert (config.stat().st_mode & 0o777) == 0o600
    server = json.loads(config.read_text())["plugins"]["switchboard"]["mcp"]["switchboard_switchboard"]
    assert server["variables"] == {
        "SWITCHBOARD_AGENT_TOKEN": "sbat_synthetic",
        "SWITCHBOARD_URL": "http://switchboard.localhost:1",
    }
    assert json.loads(config.read_text())["plugins"]["switchboard"]["enabled"] is True
    assert "sbat_synthetic" not in "".join(
        f.read_text() for f in home.rglob("*") if f.is_file() and not f.is_symlink() and f != config
    )
    settings = json.loads((home / ".gemini" / "antigravity-cli" / "settings.json").read_text())
    assert settings == {
        "permissions": {"allow": ["mcp(switchboard_switchboard/*)", "command(sh hold.sh *)"]},
        "toolPermission": "request-review",
    }
    assert r.argv(False) == ["agy", "--model", "gemini-helium-low"]
    assert r.argv(True) == ["agy", "--model", "gemini-helium-low", "--continue"]
    monkeypatch.setenv("SWITCHBOARD_LIVE_AGY_MODEL", "gemini-other")
    assert r.argv(False)[1:] == ["--model", "gemini-other"]
    assert not [a for a in r.argv(False) + r.argv(True) if re.search(r"trust|approve|dangerous|yolo", a)]
    r.scrub()
    assert not any((home / rel).exists() or (home / rel).is_symlink() for rel in antigravity.LINKED)
    assert all((real / rel).read_text() == "synthetic sign-in" for rel in antigravity.LINKED)


def test_a_second_broker_is_added_to_agy_as_its_person_would_and_only_its_tools_are_allowed_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two-server run (#1252) adds the other broker with agy's own ``agy mcp add``, in the temp home, with
    that broker's own token, and its tools are the one thing allowed besides. Fails if the run writes the
    entry itself (it would then test our idea of agy's file), or allows anything wider."""
    monkeypatch.setattr(antigravity, "REAL_HOME", str(tmp_path / "real-home"))
    calls: list[tuple[list[str], str]] = []
    monkeypatch.setattr(
        antigravity.subprocess, "run", lambda argv, env, **kw: calls.append((argv, env["HOME"])) or None
    )
    r = object.__new__(antigravity.AntigravityRun)
    r.base, r.path, r.token, r.device = tmp_path / "run", "/usr/bin", "sbat_first", "laptop"
    r.ws = r.base / "ws"
    r.ws.mkdir(parents=True)
    r.broker = type("B", (), {"url": "http://switchboard.localhost:1"})()
    other = {"url": "http://switchboard.localhost:2", "make_token": lambda self, device: (1, "sbat_second")}
    r.second = type("B", (), other)()
    r.prepare()
    home = r.base / "agy-home"
    assert [h for _, h in calls] == [str(home)] * 2
    assert calls[1][0] == [
        "agy", "mcp", "add", "--header", "Authorization: Bearer sbat_second",
        "switchboard-2", "http://switchboard.localhost:2/mcp",
    ]  # fmt: skip
    assert not (home / ".gemini" / "config" / "mcp_config.json").exists()  # agy's to write
    settings = json.loads((home / ".gemini" / "antigravity-cli" / "settings.json").read_text())
    assert settings["permissions"] == {"allow": [*antigravity.ALLOW, "mcp(switchboard-2/*)"]}


def test_agy_s_run_never_changes_the_real_config_and_says_if_the_sign_in_moved() -> None:
    """The drift check names agy's config and settings as files the run must not change, and its sign-in files
    as ones it only reports (agy refreshes them through the links). Fails if a file of agy's is not
    watched."""
    assert {".gemini/config/config.json", ".gemini/antigravity-cli/settings.json"} <= set(drift.FAIL)
    assert set(antigravity.LINKED) <= set(drift.INFO)
