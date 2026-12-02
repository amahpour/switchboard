"""Claude Code's plugin with two switchboards (#1082, DESIGN.md §49.18).

The plugin has a second, optional slot: its own address, token, MCP entry (``switchboard-2``), listener key
and listener. These tests run the plugin's scripts as Claude Code runs them, against stand-in servers, once
for the ``sh`` scripts and once for their PowerShell twins (``impl``, under ``pwsh`` where it is installed).
The static shape of the manifest and hooks is in ``test_agent_plugins.py``. What only a real Claude Code can
show (what it does with a hook aimed at an entry that failed to connect, that browser sign-in is kept for
each entry) is listed in the pull request as live checks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from test_agent_plugins import (  # noqa: F401  (impl is a fixture)
    CLAUDE_PLUGIN,
    CURRENT_IMPL,
    HELPER_COMMAND_2,
    REFUSED,
    SECOND_PLUGIN,
    SESSION_1,
    Stub,
    impl,
    script_run,
)
from test_agents_http_wake import until
from test_claude_plugin_signin import HASH_RE, HEADER, KEY, ME, run_headers

TOKEN_1 = "sbat_" + "1" * 43
TOKEN_2 = "sbat_" + "2" * 43
KEY_2 = "sbl_" + "fedcba9876543210" * 4


def host_of(stub: Stub) -> str:
    return stub.url.removeprefix("http://")


def tag1(stub: Stub) -> str:
    """The line before a wake from the first slot, spelled out: its address for the person, its tools for the
    agent, which knows its switchboards only as two sets of tools (#1082)."""
    return (
        f"[first switchboard {host_of(stub)}: answer with the switchboard tools "
        "(mcp__plugin_switchboard_switchboard__say and the rest)]"
    )


def tag2(stub: Stub) -> str:
    """The same for the second slot: the switchboard-2 tools."""
    return (
        f"[second switchboard {host_of(stub)}: answer with the switchboard-2 tools "
        "(mcp__plugin_switchboard-second_switchboard-2__say and the rest)]"
    )


def run_script(
    name: str,
    slot: int,
    *,
    first: tuple[str, str] | None = None,
    second: tuple[str, str] | None = None,
    event: str = "Stop",
    data: Path | None = None,
    session: str = SESSION_1,
    round_s: int = 10,
    source: str = "",
    timeout: int = 60,
    plugin: Path = CLAUDE_PLUGIN,
) -> subprocess.CompletedProcess[str]:
    """``bin/listen`` or ``bin/session`` for a slot, as Claude Code runs it: the hook's input on stdin, each
    configured slot's settings in ``CLAUDE_PLUGIN_OPTION_*`` (``first`` and ``second`` are an address and a
    token; ``None`` leaves that slot unset), and the slot as the script's one argument (``2``, nothing for the
    first)."""
    env = {"PATH": os.environ["PATH"], "CLAUDE_PID": str(ME), "SWITCHBOARD_LISTEN_S": str(round_s)}
    if first:
        env["CLAUDE_PLUGIN_OPTION_SERVER_URL"], env["CLAUDE_PLUGIN_OPTION_TOKEN"] = first
    if second:
        env["CLAUDE_PLUGIN_OPTION_SECOND_SERVER_URL"], env["CLAUDE_PLUGIN_OPTION_SECOND_TOKEN"] = second
    if data is not None:
        env["CLAUDE_PLUGIN_DATA"] = str(data)
        env["CURL_HOME"] = str(data)  # so a developer's own curl configuration never reaches the script
    hook = json.dumps({"session_id": session, "hook_event_name": event, "source": source, "cwd": "/x/y"})
    argv, throwaway = script_run(name, env, plugin)
    if slot == 2:
        argv = [*argv, "2"]
    try:
        return subprocess.run(
            argv, input=hook, env=env, capture_output=True, text=True, timeout=timeout, cwd=plugin
        )
    finally:
        if throwaway is not None:
            shutil.rmtree(throwaway, ignore_errors=True)


def listens(stub: Stub) -> bool:
    return any(path == "/mcp/listen" for _, path, _, _ in stub.requests)


def sent(stub: Stub, header: str) -> list[str]:
    """What the stand-in's requests carried in ``header``."""
    return [h.get(header, "") for _, _, h, _ in stub.requests]


@pytest.mark.usefixtures("impl")
def test_an_unset_second_slot_starts_nothing_and_says_nothing(tmp_path: Path) -> None:
    """A person with one switchboard has the second slot empty, and its hooks still run (they are in the one
    ``hooks.json``): the second slot's listener and session script must end at once, quietly, with no request
    anywhere and no file in the data folder. Fails if an unset slot makes a request, prints, wakes the session
    (exit 2) or leaves a file, which would make a plugin with one switchboard noisy."""
    one = Stub([(200, "a message that must not be heard")])
    try:
        for name, event in (("listen", "Stop"), ("listen", "SessionStart"), ("session", "SessionStart")):
            r = run_script(name, 2, first=(one.url, TOKEN_1), data=tmp_path, event=event, source="startup")
            assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), (name, event, r)
    finally:
        one.close()
    assert one.requests == [] and list(tmp_path.iterdir()) == []


@pytest.mark.usefixtures("impl")
def test_each_slots_listener_waits_at_its_own_server_with_its_own_token(tmp_path: Path) -> None:
    """With both slots set the two listeners run side by side, each its own hook: the first waits at the
    first server with the first token and the second at the second server with the second token, for the same
    session, and neither token goes to the other server. A message from the second switchboard wakes the
    session (exit 2) with the switchboard's address first, so the agent can tell which one is calling, and
    then the message as the server sent it, with its room. The first listener, which heard nothing, is ended
    by the same turn's UserPromptSubmit hook, quietly: the session was woken once. Fails if a token reaches
    the wrong server, the wake doesn't name the switchboard, the message is changed, or a listener of one slot
    is ended by the other's."""
    note = "[switchboard] bob in #deploy: @claude-1 the build is green"
    a = Stub([None], release_reply=(409, ""))
    b = Stub([None], release_reply=(200, note))
    both = {"first": (a.url, TOKEN_1), "second": (b.url, TOKEN_2), "data": tmp_path}
    try:
        with ThreadPoolExecutor(3) as pool:
            one = pool.submit(run_script, "listen", 1, **both)
            two = pool.submit(run_script, "listen", 2, **both)
            until(lambda: listens(a) and listens(b), timeout=30)
            assert sent(a, "Authorization") == [f"Bearer {TOKEN_1}"]
            assert sent(b, "Authorization") == [f"Bearer {TOKEN_2}"]
            assert sent(a, "X-Switchboard-Session") == sent(b, "X-Switchboard-Session") == [SESSION_1]
            b.release.set()  # the second switchboard has a message
            r = two.result(60)
            assert r.returncode == 2, r
            assert r.stderr.splitlines() == [tag2(b), note], r.stderr
            assert not one.done()  # the first slot's listener is still waiting, nothing came to it
            # the woken session's next turn: the prompt hook of each slot ends its listener, and says nothing
            quiet = run_script("listen", 2, event="UserPromptSubmit", **{k: v for k, v in both.items()})
            assert (quiet.returncode, quiet.stderr) == (0, ""), quiet
            assert not one.done()  # the second slot's hook leaves the first's listener alone
            ended = run_script("listen", 1, event="UserPromptSubmit", **both)
            assert (ended.returncode, ended.stderr) == (0, ""), ended
            r = one.result(60)
            assert (r.returncode, r.stderr) == (0, ""), r
    finally:
        a.close()
        b.close()


@pytest.mark.usefixtures("impl")
def test_the_first_message_from_either_switchboard_wakes_the_session_once(tmp_path: Path) -> None:
    """Whichever switchboard has a message first wakes the session, and a message wakes it once: the message
    comes out of exactly one listener, the one for the switchboard it came from, even when both have one
    ready. Fails if a message is printed by the other slot's listener too (a double wake), or the first
    slot's wake has no switchboard named."""
    a = Stub([None], release_reply=(200, "[switchboard] alice in #ops: @claude-1 page me"))
    b = Stub([None], release_reply=(200, "[switchboard] bob in #deploy: @claude-1 ship it"))
    both = {"first": (a.url, TOKEN_1), "second": (b.url, TOKEN_2), "data": tmp_path}
    try:
        with ThreadPoolExecutor(2) as pool:
            one = pool.submit(run_script, "listen", 1, **both)
            two = pool.submit(run_script, "listen", 2, **both)
            until(lambda: listens(a) and listens(b), timeout=30)
            a.release.set()
            b.release.set()
            woke = [one.result(60), two.result(60)]
    finally:
        a.close()
        b.close()
    assert [w.returncode for w in woke] == [2, 2]
    assert woke[0].stderr.splitlines() == [
        tag1(a),
        "[switchboard] alice in #ops: @claude-1 page me",
    ]
    assert woke[1].stderr.splitlines() == [
        tag2(b),
        "[switchboard] bob in #deploy: @claude-1 ship it",
    ]
    assert "ship it" not in woke[0].stderr and "page me" not in woke[1].stderr


@pytest.mark.usefixtures("impl")
def test_with_one_switchboard_a_wake_is_the_message_alone(tmp_path: Path) -> None:
    """The second slot adds nothing for a person who doesn't use it: with no second address a wake is the
    server's message and nothing else, as before. Fails if the first slot's wake is prefixed when there is
    one switchboard only."""
    a = Stub([(200, "[switchboard] bob in #deploy: @claude-1 ship it")])
    try:
        r = run_script("listen", 1, first=(a.url, TOKEN_1), data=tmp_path)
    finally:
        a.close()
    assert (r.returncode, r.stderr) == (2, "[switchboard] bob in #deploy: @claude-1 ship it"), r


@pytest.mark.usefixtures("impl")
def test_a_refused_token_on_one_slot_wakes_the_session_once_and_names_that_slot(tmp_path: Path) -> None:
    """When one switchboard refuses its slot's token the listener of that slot stops and wakes the session
    once with the status, which switchboard and what to fix, as it does for one slot; it writes its own log
    (``listen2.log``) and its own once-only marker, so the other slot's listener neither is silenced by it nor
    silences it. Fails if the log or marker is shared, the wake doesn't name the second switchboard or the
    second token, or the same refusal wakes the session at every Stop."""
    a = Stub([(409, "")])
    b = Stub([(401, REFUSED), (401, REFUSED)])
    both = {"first": (a.url, TOKEN_1), "second": (b.url, TOKEN_2), "data": tmp_path}
    try:
        r = run_script("listen", 2, **both)
        assert r.returncode == 2, r
        assert r.stderr.startswith(f"{tag2(b)} The listener for this session stopped"), r.stderr
        assert "401" in r.stderr and "(unauthorized)" in r.stderr and "second agent token" in r.stderr
        assert "listen2.log" in r.stderr and not (tmp_path / "listen.log").exists()
        [line] = (tmp_path / "listen2.log").read_text().splitlines()
        assert f"session={SESSION_1}" in line and "status=401" in line
        again = run_script("listen", 2, **both)
        assert (again.returncode, again.stderr) == (0, ""), again  # the same reason again: logged, not woken
        first = run_script("listen", 1, **both)  # the first slot's server is fine, and its marker is its own
        assert (first.returncode, first.stderr) == (0, ""), first
        assert TOKEN_2 not in (tmp_path / "listen2.log").read_text() + r.stderr
    finally:
        a.close()
        b.close()


@pytest.mark.usefixtures("impl")
def test_each_slot_presents_its_own_listener_key_when_no_token_is_typed(tmp_path: Path) -> None:
    """With both slots signed in through the browser each listener reads its own key file
    (``listener-key-<pid>`` and ``listener-key2-<pid>``) and presents it to its own server only: the second
    entry's helper made a key the first's never saw. Fails if one slot presents the other's key, which the
    other server would take as a key it doesn't know, or the file names collide."""
    (tmp_path / f"listener-key-{ME}").write_text(KEY + "\n")
    (tmp_path / f"listener-key2-{ME}").write_text(KEY_2 + "\n")
    a, b = Stub([(409, "")]), Stub([(409, "")])
    both = {"first": (a.url, ""), "second": (b.url, ""), "data": tmp_path}
    try:
        for slot in (1, 2):
            r = run_script("listen", slot, **both)
            assert (r.returncode, r.stderr) == (0, ""), r
    finally:
        a.close()
        b.close()
    assert sent(a, "Authorization") == [f"Bearer {KEY}"]
    assert sent(b, "Authorization") == [f"Bearer {KEY_2}"]


@pytest.mark.usefixtures("impl")
def test_a_slot_with_no_key_yet_waits_for_its_own_key_not_the_others(tmp_path: Path) -> None:
    """Only the first slot's key exists: the second slot's listener, at Stop, finds none and ends quietly with
    a line in its own log, without sending the first slot's key to the second server. Fails if it falls
    back to the other slot's key, which would hand one switchboard another's key."""
    (tmp_path / f"listener-key-{ME}").write_text(KEY + "\n")
    a, b = Stub([(409, "")]), Stub([(409, "")])
    try:
        r = run_script("listen", 2, first=(a.url, ""), second=(b.url, ""), data=tmp_path)
    finally:
        a.close()
        b.close()
    assert (r.returncode, r.stderr) == (0, ""), r
    assert a.requests == [] and b.requests == []
    assert "nokey" in (tmp_path / "listen2.log").read_text()


@pytest.mark.usefixtures("impl")
def test_each_slot_reports_session_start_and_end_to_its_own_server(tmp_path: Path) -> None:
    """``bin/session`` reports a session's start and end to the switchboard of its slot, with that slot's
    token, so the second switchboard also learns that the session is up and later gone. Fails if the second
    slot reports to the first server or with the first token."""
    a, b = Stub([(200, "{}")]), Stub([(200, "{}")])
    both = {"first": (a.url, TOKEN_1), "second": (b.url, TOKEN_2), "data": tmp_path}
    try:
        assert run_script("session", 1, event="SessionEnd", **both).returncode == 0
        assert run_script("session", 2, event="SessionEnd", **both).returncode == 0
    finally:
        a.close()
        b.close()
    assert [(m, p) for m, p, _, _ in a.requests] == [("POST", "/mcp/session")]
    assert [(m, p) for m, p, _, _ in b.requests] == [("POST", "/mcp/session")]
    assert sent(a, "Authorization") == [f"Bearer {TOKEN_1}"] and sent(b, "Authorization") == [
        f"Bearer {TOKEN_2}"
    ]
    for stub in (a, b):
        assert json.loads(stub.requests[0][3])["session_id"] == SESSION_1


def run_slot_headers(data: Path, slot: int) -> subprocess.CompletedProcess[str]:
    """The helper as the entry of a slot starts it: the second entry's command adds the slot (``sh``), or
    ``headers.ps1`` gets the slot as its second argument (``pwsh``, what ``headers.cmd`` passes)."""
    if CURRENT_IMPL[0] == "sh":
        return run_headers(data, command=HELPER_COMMAND_2) if slot == 2 else run_headers(data)
    env = {"PATH": os.environ["PATH"]}
    argv, throwaway = script_run("headers", env)
    try:
        return subprocess.run(
            [*argv, str(data), *(["2"] if slot == 2 else [])],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
        )
    finally:
        if throwaway is not None:
            shutil.rmtree(throwaway, ignore_errors=True)


def hash_of(r: subprocess.CompletedProcess[str]) -> str:
    assert (r.returncode, r.stderr) == (0, ""), r
    headers = json.loads(r.stdout)
    assert HASH_RE.fullmatch(headers[HEADER]), r.stdout
    return str(headers[HEADER])


@pytest.mark.usefixtures("impl")
def test_the_helper_keeps_a_separate_key_for_each_slot(tmp_path: Path) -> None:
    """Both entries' helpers run in the same Claude Code and the same data folder. The second, told its slot,
    keeps its key in ``listener-key2-<pid>`` and prints that key's hash; the first's file and key are not
    touched by it, and the other way round, so each switchboard learns the hash of its own key only. Fails if
    the two share a file (the later connection would replace the other slot's key, and that slot's listener
    would present a key its server never learned), or a hash isn't of the file's key."""
    one = hash_of(run_slot_headers(tmp_path, 1))
    key_one = (tmp_path / f"listener-key-{ME}").read_text().strip()
    two = hash_of(run_slot_headers(tmp_path, 2))
    key_two = (tmp_path / f"listener-key2-{ME}").read_text().strip()
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"listener-key-{ME}", f"listener-key2-{ME}"]
    assert key_one != key_two and one != two
    assert hashlib.sha256(key_one.encode()).hexdigest() == one
    assert hashlib.sha256(key_two.encode()).hexdigest() == two
    assert (tmp_path / f"listener-key-{ME}").read_text().strip() == key_one  # the second left it alone
    again = hash_of(run_slot_headers(tmp_path, 1))  # the first slot reconnects
    assert again != one and (tmp_path / f"listener-key2-{ME}").read_text().strip() == key_two


@pytest.mark.usefixtures("impl")
def test_a_slots_helper_clears_only_its_own_slots_dead_keys(tmp_path: Path) -> None:
    """Each connection leaves a key file, and the helper removes the files of Claude Codes that have gone:
    each slot's helper only those of its own slot, so neither can delete a key the other slot's listener of a
    live session still reads. Fails if the second slot's helper removes a first-slot file or the reverse."""
    gone = subprocess.Popen(["sleep", "0"])
    gone.wait()
    for name in (f"listener-key-{gone.pid}", f"listener-key2-{gone.pid}"):
        (tmp_path / name).write_text(KEY + "\n")
    hash_of(run_slot_headers(tmp_path, 2))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [f"listener-key-{gone.pid}", f"listener-key2-{ME}"]
    )
    hash_of(run_slot_headers(tmp_path, 1))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([f"listener-key-{ME}", f"listener-key2-{ME}"])


def test_the_scripts_name_the_slots_files_apart_from_the_firsts() -> None:
    """The first slot's file names are what they were, and the second's differ in a ``2`` that the first's
    patterns cannot match: ``listener-key-*`` never matches ``listener-key2-<pid>``, so the first slot's
    clean-up cannot remove the second's keys, and a session id can never make the two slots' markers collide
    (``listening2-<id>`` and ``listening-<id>`` have different prefixes). Fails if a name of the second slot
    starts with a first slot's prefix."""
    firsts = ["listener-key-", "listening-", "stopped-", "ended-", "listen.log"]
    seconds = ["listener-key2-", "listening2-", "stopped2-", "ended2-", "listen2.log"]
    for one, two in zip(firsts, seconds, strict=True):
        assert not two.startswith(one) and not one.startswith(two)
    text = (CLAUDE_PLUGIN / "bin" / "listen").read_text()
    for needle in ("listening$n-$sid", "stopped$n-$sid", "ended$n-$sid", "listen$n.log", "listener-key2-"):
        assert needle in text, needle
    assert re.search(r"^case \$\{1:-\} in 2\) n=2 ;; \*\) n= ;; esac", text, re.M)


def second_alone(**kw: object) -> subprocess.CompletedProcess[str]:
    """``switchboard-second``'s own script, run as Claude Code runs it: from that plugin's directory, with the
    slot as its argument and only the second slot's settings, because the first plugin's are not set in it."""
    return run_script("listen", 2, plugin=SECOND_PLUGIN, **kw)  # type: ignore[arg-type]


@pytest.mark.usefixtures("impl")
def test_the_second_plugin_alone_labels_its_wake_and_talks_to_its_own_server_only(tmp_path: Path) -> None:
    """``plugins/claude-second`` as it ships: its scripts, its own data folder, only the second slot's
    settings and no first address at all. Its wake is the server's message after the line naming the second
    switchboard and its tools, and a refused token's notice starts with that line too; its requests go to the
    second server only, with slot 2's token and the session. Fails if the label is only given when the first
    slot's address is also set (the wake then reads as a plain ``[switchboard]``, and the agent answers with
    the first plugin's tools: the live bug of #1082, which the tests of the main plugin with both slots set
    in one process cannot see)."""
    note = "[switchboard] bob in #deploy: @claude-1 the build is green"
    b = Stub([(200, note)])
    refused = Stub([(401, REFUSED)])
    try:
        r = second_alone(second=(b.url, TOKEN_2), data=tmp_path)
        assert r.returncode == 2, r
        assert r.stderr.splitlines() == [tag2(b), note], r.stderr
        assert sent(b, "Authorization") == [f"Bearer {TOKEN_2}"]
        assert sent(b, "X-Switchboard-Session") == [SESSION_1]
        assert [(m, path) for m, path, _, _ in b.requests] == [("POST", "/mcp/listen")]
        other = tmp_path / "refused"
        r = second_alone(second=(refused.url, TOKEN_2), data=other)
        assert r.returncode == 2, r
        assert r.stderr.startswith(f"{tag2(refused)} The listener for this session stopped"), r.stderr
        assert "second agent token" in r.stderr and "listen2.log" in r.stderr
    finally:
        b.close()
        refused.close()
    # only the second slot's park file: no first-slot name, no log, no stopped marker after a wake
    assert [p.name for p in tmp_path.iterdir() if p.name != "refused"] == [f"listening2-{SESSION_1}"]


@pytest.mark.usefixtures("impl")
def test_the_second_plugins_session_script_reports_to_its_server_with_its_token(tmp_path: Path) -> None:
    """``switchboard-second``'s ``bin/session``, alone: the start and end of a session go to the second
    server with the second token (setting ``second_server_url`` and ``second_token`` only). Fails if the
    script of the second plugin reads the first slot's settings, which are not set there, and reports
    nowhere."""
    b = Stub([(200, "{}")])
    try:
        r = run_script(
            "session", 2, plugin=SECOND_PLUGIN, second=(b.url, TOKEN_2), data=tmp_path, event="SessionEnd"
        )
        assert (r.returncode, r.stderr) == (0, ""), r
    finally:
        b.close()
    assert [(m, p) for m, p, _, _ in b.requests] == [("POST", "/mcp/session")]
    assert sent(b, "Authorization") == [f"Bearer {TOKEN_2}"]
    assert json.loads(b.requests[0][3])["session_id"] == SESSION_1


@pytest.mark.usefixtures("impl")
def test_the_main_plugin_alone_wakes_with_the_message_alone(tmp_path: Path) -> None:
    """``plugins/claude`` as it ships: from its own directory, only the first slot's settings, its own data
    folder. A wake is the server's message and nothing before it, and only the first server is asked, with
    the first token. Fails if the main plugin labels a wake (the person with one switchboard sees a new line
    in every wake), or reads anything of the second slot."""
    note = "[switchboard] bob in #deploy: @claude-1 ship it"
    a = Stub([(200, note)])
    try:
        r = run_script("listen", 1, first=(a.url, TOKEN_1), data=tmp_path)
    finally:
        a.close()
    assert (r.returncode, r.stderr) == (2, note), r
    assert sent(a, "Authorization") == [f"Bearer {TOKEN_1}"]
    assert [(m, path) for m, path, _, _ in a.requests] == [("POST", "/mcp/listen")]


@pytest.mark.usefixtures("impl")
def test_the_two_plugins_side_by_side_share_no_state(tmp_path: Path) -> None:
    """Both plugins installed, each run as it ships: its own scripts, its own settings (the main plugin has
    only the first slot's, the second only the second's) and its own ``CLAUDE_PLUGIN_DATA``. A message at the
    second switchboard wakes the session with the second's label while the first plugin's listener keeps
    waiting at its own server; ending the first plugin's listener (its UserPromptSubmit) does not touch the
    second's state and the reverse; every file of each is in its own folder. Fails if either plugin's
    listener, marker or log depends on the other's, or the wake of one is labelled like the other's."""
    one_dir, two_dir = tmp_path / "main", tmp_path / "second"
    a = Stub([None], release_reply=(409, ""))
    b = Stub([None], release_reply=(200, "[switchboard] bob in #deploy: @claude-1 hi"))
    try:
        with ThreadPoolExecutor(2) as pool:
            one = pool.submit(run_script, "listen", 1, first=(a.url, TOKEN_1), data=one_dir)
            two = pool.submit(second_alone, second=(b.url, TOKEN_2), data=two_dir)
            until(lambda: listens(a) and listens(b), timeout=30)
            assert sent(a, "Authorization") == [f"Bearer {TOKEN_1}"]
            assert sent(b, "Authorization") == [f"Bearer {TOKEN_2}"]
            assert (one_dir / f"listening-{SESSION_1}").exists() and not (
                one_dir / f"listening2-{SESSION_1}"
            ).exists()
            assert (two_dir / f"listening2-{SESSION_1}").exists() and not (
                two_dir / f"listening-{SESSION_1}"
            ).exists()
            # the first plugin's prompt hook ends its own listener and leaves the second's state alone
            ended = run_script("listen", 1, first=(a.url, TOKEN_1), data=one_dir, event="UserPromptSubmit")
            assert (ended.returncode, ended.stderr) == (0, ""), ended
            assert not (one_dir / f"listening-{SESSION_1}").exists()
            assert (two_dir / f"listening2-{SESSION_1}").exists() and not two.done()
            b.release.set()  # a message at the second switchboard wakes the session, labelled
            woke = two.result(60)
            r = one.result(60)
    finally:
        a.close()
        b.close()
    assert (r.returncode, r.stderr) == (0, ""), r  # the first plugin's listener ended quietly
    assert woke.returncode == 2, woke
    assert woke.stderr.splitlines() == [tag2(b), "[switchboard] bob in #deploy: @claude-1 hi"]
    # nothing of the second plugin in the first's folder
    assert [p.name for p in one_dir.iterdir()] == []


def test_both_implementations_label_a_second_plugin_wake_without_the_first_address() -> None:
    """The label is given when the other slot's address is set *or* the script is the second slot's, in the
    ``sh`` and the PowerShell listener of both plugins (where ``pwsh`` isn't installed this is the check that
    runs). Fails if either implementation drops the second-slot clause: the second plugin, which never has
    the first's address, would then wake the session with a plain ``[switchboard]`` (#1100, #1082)."""
    for plugin in (CLAUDE_PLUGIN, SECOND_PLUGIN):
        sh = (plugin / "bin" / "listen").read_text()
        ps = (plugin / "bin" / "windows" / "listen.ps1").read_text()
        assert 'if [ -n "$other" ] || [ -n "$n" ]; then' in sh, plugin
        assert "if ($other -or $n) { $label =" in ps, plugin
