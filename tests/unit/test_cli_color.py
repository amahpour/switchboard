"""Coloured CLI output (issue #28): each command is plain when piped, with NO_COLOR,
with ``--color never`` and with ``--json``, and coloured with ``--color always`` or on
a terminal. Colour only ever adds switchboard's own codes: stripping them gives back
the plain output exactly, and escape codes inside room text stay stripped.

Each run owns ``NO_COLOR``, ``FORCE_COLOR``, ``CLICOLOR_FORCE`` and ``TERM`` (#650), then
applies only the variables that case names. A shell that disables colour is not a result.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeClock, own_color_env
from engine_world import World
from test_cli_unit import Calls

from switchboard import cli, report
from switchboard.colors import Paint


@pytest.fixture(autouse=True)
def _own_color_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shell's colour variables are not this test's. See ``own_color_env``."""
    own_color_env(monkeypatch)


SGR = re.compile(r"\x1b\[[0-9;]*m")
# every code switchboard itself emits: reset, bold, dim, the six colours, bold yellow
OURS = re.compile(r"\x1b\[(?:0|1|2|3[1-6]|1;33)m")


def only_our_codes(text: str) -> bool:
    return "\x1b" not in OURS.sub("", text)


MESSAGES: list[dict[str, Any]] = [
    {
        "id": 1,
        "ts": 0,
        "from": "alice",
        "sender_kind": "human",
        "via": "web",
        "kind": "chat",
        "text": "@claude-1 ship it",
    },
    {
        "id": 2,
        "ts": 0,
        "from": "claude-1",
        "sender_kind": "agent",
        "via": "mcp",
        "kind": "chat",
        "text": "done\x1b]0;pwned\x07\x1b[2J\x1b[31m*** fake warning\x1b[0m\nsecond line",
    },
    {
        "id": 3,
        "ts": 0,
        "from": "codex-1",
        "sender_kind": "agent",
        "via": "mcp",
        "kind": "join",
        "text": "joined",
    },
    {
        "id": 4,
        "ts": 0,
        "from": "switchboard",
        "sender_kind": "system",
        "via": "system",
        "kind": "notice",
        "text": "codex-1 runs with approvals off",
        "level": "warn",
    },
    {
        "id": 5,
        "ts": 0,
        "from": "switchboard",
        "sender_kind": "system",
        "via": "system",
        "kind": "notice",
        "text": "devin-1 is parked",
    },
    {
        "id": 6,
        "ts": 0,
        "from": "alice",
        "sender_kind": "human",
        "via": "cli",
        "kind": "chat",
        "text": "from cli",
    },
]


class FakeStream:
    pushes_to_send: list[dict[str, Any]] = []

    def __init__(self, sock: Any) -> None:
        pass

    def __enter__(self) -> FakeStream:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"messages": MESSAGES, "more": False}

    def pushes(self) -> Any:
        return iter(self.pushes_to_send)


STATUS = {
    "version": "0.4.0",
    "pid": 7,
    "uptime_s": 3700,
    "url": "http://switchboard.localhost:7419/",
    "web_clients": 1,
    "home": "/h",
    "hooks": "ok (1 copy)",
    "codex_link": "up since 10:25:16 (0 thread(s) loaded)",
    "test_mode": True,
    "rooms": [
        {
            "name": "#build",
            "paused": False,
            "paused_reason": None,
            "members": 3,
            "budget_remaining": 47,
            "budget_per_hour": 60,
            "hop_count": 3,
            "hop_limit": 30,
        },
        {
            "name": "#lab",
            "paused": True,
            "paused_reason": "loop guard",
            "members": 1,
            "budget_remaining": 60,
            "budget_per_hour": 60,
            "hop_count": 6,
            "hop_limit": 0,
        },
    ],
    "closed_rooms": 1,
}

WHO = {
    "room": "#build",
    "human": "alice",
    "members": [
        {
            "name": "claude-1",
            "harness": "claude",
            "status": "idle",
            "tier": "claude:https",
            "tier_note": None,
            "approval_mode": "prompting",
            "held": False,
            "queued": 0,
            "parked": None,
            "session": "3f2a-c91e",
            "away": None,
            "host": None,
        },
        {
            "name": "codex-1",
            "harness": "codex",
            "status": "busy",
            "tier": "codex:https",
            "tier_note": None,
            "approval_mode": "bypass",
            "held": True,
            "queued": 2,
            "parked": None,
            "away": "lunch\x1b[2J",
        },
        {
            "name": "devin-1",
            "harness": "devin",
            "status": "offline",
            "tier": "devin:https",
            "tier_note": None,
            "approval_mode": "unknown",
            "held": False,
            "queued": 4,
            "parked": "its turn ended without wait()",
            "host": "fpga-pi",
        },
    ],
}


# ---------------------------------------------------------------- per command
def spec_status(mp: pytest.MonkeyPatch, tmp: Path, clock: FakeClock) -> tuple[list[str], bool]:
    Calls(mp, {"sys.status": STATUS})
    return ["status"], True


def spec_who(mp: pytest.MonkeyPatch, tmp: Path, clock: FakeClock) -> tuple[list[str], bool]:
    Calls(mp, {"room.who": WHO})
    return ["who", "#build"], True


def spec_tail(mp: pytest.MonkeyPatch, tmp: Path, clock: FakeClock) -> tuple[list[str], bool]:
    mp.setattr("switchboard.mcp.client.Stream", FakeStream)
    mp.setattr(
        FakeStream,
        "pushes_to_send",
        [
            {"push": "notice", "data": {"level": "warn", "text": "loop guard paused #build\x1b[2J"}},
            {"push": "notice", "data": {"level": "info", "text": "claude-1 joined"}},
        ],
    )
    return ["tail", "#build", "--home", str(tmp)], True


def spec_report(mp: pytest.MonkeyPatch, tmp: Path, clock: FakeClock) -> tuple[list[str], bool]:
    home = tmp / "rhome"
    home.mkdir()
    w = World(home, clock)
    w.store.con.close()
    (home / "y.db").rename(home / "switchboard.db")
    # the file this world wrote, named: the Postgres run (tests/pg_suite.py) moves only the default
    mp.setenv("SWITCHBOARD_STORE_URL", f"sqlite:///{home / 'switchboard.db'}")
    return ["report", "--home", str(home), "--room", "#build"], True


def _user_home(tmp: Path) -> Path:
    """A user home with a config value that carries an escape sequence, and the hook an old
    ``switchboard install`` wrote for ``tmp/sbh``, so ``uninstall`` has a line to remove."""
    from old_install import hook_command

    uh = tmp / "uh"
    (uh / ".claude").mkdir(parents=True, exist_ok=True)
    hook = hook_command("/opt/yk/venv/bin/python", str(tmp / "sbh"), "0123456789ab", "claude", "Stop")
    settings = {
        "model": "x\x1b[2Jy",
        "hooks": {"Stop": [{"matcher": "", "hooks": [{"type": "command", "command": hook, "timeout": 10}]}]},
    }
    (uh / ".claude" / "settings.json").write_text(json.dumps(settings) + "\n")
    return uh


def spec_uninstall(mp: pytest.MonkeyPatch, tmp: Path, clock: FakeClock) -> tuple[list[str], bool]:
    return [
        "uninstall",
        "all",
        "--dry-run",
        "--home",
        str(tmp / "sbh"),
        "--user-home",
        str(_user_home(tmp)),
    ], False


SPECS: dict[str, Callable[..., tuple[list[str], bool]]] = {
    "status": spec_status,
    "who": spec_who,
    "tail": spec_tail,
    "report": spec_report,
    "uninstall": spec_uninstall,
}


@pytest.mark.parametrize("cmd", list(SPECS))
def test_colour_only_where_it_belongs(
    cmd: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    clock: FakeClock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv, has_json = SPECS[cmd](monkeypatch, tmp_path, clock)

    def run(*extra: str, tty: bool = False, env: dict[str, str] | None = None) -> str:
        with monkeypatch.context() as m:
            if tty:
                m.setattr(sys.stdout, "isatty", lambda: True, raising=False)
            # A known baseline, then this case's overlay. ``env`` only names what it
            # changes, so a shell's NO_COLOR or TERM=dumb must not stay in force.
            own_color_env(m)
            for k, v in (env or {}).items():
                m.setenv(k, v)
            cli.main([*argv, *extra])
        return capsys.readouterr().out

    plain = run()  # a pipe
    assert plain.strip() and "\x1b" not in plain
    forced = run("--color", "always")
    assert "\x1b[" in forced and only_our_codes(forced)
    assert SGR.sub("", forced) == plain  # colour adds codes and never changes the text
    assert "\x1b[" in run(tty=True)  # auto on a terminal
    assert run(tty=True, env={"NO_COLOR": "1"}) == plain
    assert run("--color", "never", tty=True) == plain
    assert run(tty=True, env={"TERM": "dumb"}) == plain
    assert SGR.sub("", run(env={"FORCE_COLOR": "1"})) == plain
    if has_json:
        out = run("--json", "--color", "always", tty=True)
        assert "\x1b[" not in out.replace("\\u001b", "")
        for line in out.splitlines() if cmd == "tail" else [out]:
            json.loads(line)


def test_color_flag_goes_before_or_after_the_verb() -> None:
    p = cli.build_parser()
    assert p.parse_args(["--color", "always", "status"]).color == "always"
    assert p.parse_args(["status", "--color", "never"]).color == "never"
    assert not hasattr(p.parse_args(["status"]), "color")  # colors.for_args reads that as auto
    with pytest.raises(SystemExit):
        p.parse_args(["status", "--color", "rainbow"])


# ---------------------------------------------------------------- what is coloured
def test_tail_colours_the_framing_and_keeps_room_text_inert(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    argv, _ = spec_tail(monkeypatch, tmp_path, clock)
    cli.main([*argv, "--color", "always"])
    out = capsys.readouterr().out
    assert only_our_codes(out)
    # the injected OSC title and screen clear are gone; the fake colour is inert text
    assert "\x07" not in out and "]0;pwned" in out and "[31m*** fake warning[0m" in out
    assert "<\x1b[1malice\x1b[0m>" in out  # you, bold
    assert "<\x1b[34mclaude-1\x1b[0m>" in out  # an agent, its own colour
    assert "\x1b[2m* codex-1 joined\x1b[0m" in out  # join lines dim
    assert "\x1b[31m-!- codex-1 runs with approvals off\x1b[0m" in out  # a warning red
    assert "\x1b[2m-!- devin-1 is parked\x1b[0m" in out  # other notices dim
    assert "\x1b[2m (via cli)\x1b[0m" in out
    assert "\x1b[31m-!- loop guard paused #build[2J\x1b[0m" in out  # a pushed warning
    assert "\x1b[2m-!- claude-1 joined\x1b[0m" in out
    assert "\n" + " " * 11 + "second line" in out  # continuation lines keep their indent


def test_status_lines_colour_state_words_only() -> None:
    p = Paint(True)
    assert cli._lead(p, "ok (1 copy)") == "\x1b[32mok\x1b[0m (1 copy)"
    assert cli._lead(p, "off") == "\x1b[2moff\x1b[0m"
    assert cli._lead(p, "down: no daemon") == "\x1b[33mdown:\x1b[0m no daemon"
    assert cli._state(p, "failed") == "\x1b[31mfailed\x1b[0m"


def test_report_headings_and_fired_rules(tmp_path: Path, clock: FakeClock) -> None:
    w = World(tmp_path, clock)
    rep = report.build(w.store.con, "#build", now=clock.now())
    rep["rules"]["kick"] = 2  # the report keeps the key: /remove and the old /kick count together
    md = report.render_markdown(rep, paint=Paint(True))
    assert md.startswith("\x1b[1m# switchboard report: #build\x1b[0m")
    assert "\x1b[1m## Rules that fired\x1b[0m" in md
    assert "| \x1b[33m/remove (/kick before #1181)\x1b[0m | 2 |" in md and "| /pause | 0 |" in md
    assert SGR.sub("", md) == report.render_markdown(rep)


def test_report_strips_control_characters_from_database_strings() -> None:
    assert report._safe("gpt\x1b[2J-5‮") == "gpt[2J-5"


def test_uninstall_diff_lines_are_made_safe_before_they_are_coloured() -> None:
    from switchboard.install.common import _diff_line

    p = Paint(True)
    assert _diff_line(p, "  + a\x1b[2Jb") == "\x1b[32m  + a\\x1b[2Jb\x1b[0m"
    assert _diff_line(p, "  - x") == "\x1b[31m  - x\x1b[0m"
    assert _diff_line(p, "  ! hooks moved") == "\x1b[33m  ! hooks moved\x1b[0m"
    assert _diff_line(p, "  ~ 2 line(s)") == "\x1b[33m  ~ 2 line(s)\x1b[0m"
    assert _diff_line(p, "context") == "context"


def test_uninstall_run_statuses() -> None:
    from switchboard.install.common import _status

    p = Paint(True)
    assert _status(p, "error: bad JSON") == "\x1b[31merror: bad JSON\x1b[0m"
    assert _status(p, "skipped (`devin` not on PATH)") == "\x1b[2mskipped (`devin` not on PATH)\x1b[0m"
    assert _status(p, "no changes") == "no changes"


def test_who_says_a_cloud_agents_waiting_messages_as_unread_not_a_poke(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``switchboard who`` prints a cloud agent's ``unread_note`` in place of "N queued", and never "needs a
    poke" for it (§8.5, §49.16, #1083). Fails if the line is dropped, or the queued count stays beside it."""
    row = {**WHO["members"][0], "name": "helper", "harness": "cloud", "tier": "cloud", "queued": 2}
    row["unread_note"] = "2 unread: it reads when you ask it to"
    Calls(monkeypatch, {"room.who": {**WHO, "members": [row]}})
    cli.main(["who", "#build"])
    out = capsys.readouterr().out
    assert "2 unread: it reads when you ask it to" in out
    assert "queued" not in out and "poke" not in out and "parked" not in out
