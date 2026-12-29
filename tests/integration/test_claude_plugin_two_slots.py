"""Claude Code's plugin with up to three switchboards (#1082, #1121, DESIGN.md §49.18).

The plugin has two more optional slots: each its own address (``SWITCHBOARD_URL_2`` and ``_3``, only ever an
environment variable), token, MCP entry (``switchboard-2``, ``switchboard-3``), listener key and listener.
These tests run the plugin's scripts as Claude Code runs them, against stand-in servers, once for the ``sh``
scripts and once for their PowerShell twins (``impl``, under ``pwsh`` where it is installed). The static shape
of the manifest and hooks is in ``test_agent_plugins.py``. What only a real Claude Code can show (what it does
with a hook aimed at an entry that failed to connect, that browser sign-in is kept for each entry) is listed
in the pull request as live checks."""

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
    HELPER_COMMAND,
    HELPER_COMMAND_2,
    HELPER_COMMAND_3,
    REFUSED,
    SESSION_1,
    Stub,
    impl,
    script_run,
)
from test_agents_http_wake import until
from test_claude_plugin_signin import (
    HASH_RE,
    HEADER,
    KEY,
    ME,
    NOTHING,
    OLD,
    UNKNOWN,
    ok_file,
    put_ok,
    run_headers,
)

TOKEN_1 = "sbat_" + "1" * 43
TOKEN_2 = "sbat_" + "2" * 43
TOKEN_3 = "sbat_" + "3" * 43
KEY_2 = "sbl_" + "fedcba9876543210" * 4
KEY_3 = "sbl_" + "abcdef0123456789" * 4  # not KEY: a slot-1/slot-3 swap must show
WORDS = {2: "second", 3: "third"}


def host_of(stub: Stub) -> str:
    return stub.url.removeprefix("http://")


def tag1(stub: Stub) -> str:
    """The line before a wake from the first slot, spelled out: its address for the person, its tools for the
    agent, which knows its switchboards only as sets of tools (#1082)."""
    return (
        f"[first switchboard {host_of(stub)}: answer with the switchboard tools "
        "(mcp__plugin_switchboard_switchboard__say and the rest)]"
    )


def tag_of(slot: int, stub: Stub) -> str:
    """The same for slot 2 or 3: that slot's own tools, the main plugin's server named ``switchboard-<n>``."""
    return (
        f"[{WORDS[slot]} switchboard {host_of(stub)}: answer with the switchboard-{slot} tools "
        f"(mcp__plugin_switchboard_switchboard-{slot}__say and the rest)]"
    )


def tag2(stub: Stub) -> str:
    return tag_of(2, stub)


def tag3(stub: Stub) -> str:
    return tag_of(3, stub)


def run_script(
    name: str,
    slot: int,
    *,
    first: tuple[str, str] | None = None,
    second: tuple[str, str] | None = None,
    third: tuple[str, str] | None = None,
    event: str = "Stop",
    data: Path | None = None,
    session: str = SESSION_1,
    round_s: int = 10,
    source: str = "",
    timeout: int = 60,
    stale: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """``bin/listen`` or ``bin/session`` for a slot, as Claude Code runs it: the hook's input on stdin, each
    configured slot's settings (``first``, ``second`` and ``third`` are an address and a token; ``None``
    leaves that slot unset): the first's in ``CLAUDE_PLUGIN_OPTION_*``, the others' address in
    ``SWITCHBOARD_URL_<n>`` (Claude Code's settings ``env``, which every hook sees) and their token in
    ``CLAUDE_PLUGIN_OPTION_<SECOND|THIRD>_TOKEN``; the slot is the script's one argument (``2``, ``3``,
    nothing for the first). ``stale`` adds variables as they are."""
    env = {"PATH": os.environ["PATH"], "CLAUDE_PID": str(ME), "SWITCHBOARD_LISTEN_S": str(round_s)}
    if first:
        env["CLAUDE_PLUGIN_OPTION_SERVER_URL"], env["CLAUDE_PLUGIN_OPTION_TOKEN"] = first
    if second:
        env["SWITCHBOARD_URL_2"], env["CLAUDE_PLUGIN_OPTION_SECOND_TOKEN"] = second
    if third:
        env["SWITCHBOARD_URL_3"], env["CLAUDE_PLUGIN_OPTION_THIRD_TOKEN"] = third
    env.update(stale or {})
    if data is not None:
        env["CLAUDE_PLUGIN_DATA"] = str(data)
        env["CURL_HOME"] = str(data)  # so a developer's own curl configuration never reaches the script
    hook = json.dumps({"session_id": session, "hook_event_name": event, "source": source, "cwd": "/x/y"})
    argv, throwaway = script_run(name, env, CLAUDE_PLUGIN)
    if slot != 1:
        argv = [*argv, str(slot)]
    try:
        return subprocess.run(
            argv, input=hook, env=env, capture_output=True, text=True, timeout=timeout, cwd=CLAUDE_PLUGIN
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
def test_an_unset_slot_starts_nothing_and_says_nothing(tmp_path: Path) -> None:
    """A person with one switchboard has slots 2 and 3 empty, and their hooks still run (they are in the one
    ``hooks.json``): each extra slot's listener and session script must end at once, quietly, with no request
    anywhere and no file in the data folder, even when another slot is set. Fails if an unset slot makes a
    request, prints, wakes the session (exit 2) or leaves a file, which would make a plugin with one
    switchboard noisy."""
    one = Stub([(200, "a message that must not be heard")])
    two = Stub([(200, "a message that must not be heard either")])
    try:
        for slot, others in ((2, {}), (3, {}), (3, {"second": (two.url, TOKEN_2)})):
            for name, event in (("listen", "Stop"), ("listen", "SessionStart"), ("session", "SessionStart")):
                r = run_script(
                    name,
                    slot,
                    first=(one.url, TOKEN_1),
                    data=tmp_path,
                    event=event,
                    source="startup",
                    **others,
                )
                assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), (slot, name, event, r)
    finally:
        one.close()
        two.close()
    assert one.requests == [] and two.requests == [] and list(tmp_path.iterdir()) == []


@pytest.mark.usefixtures("impl")
def test_a_slots_address_is_only_its_environment_variable(tmp_path: Path) -> None:
    """A stale ``second_server_url`` option saved by the retired plugin (#1100) or a ``SWITCHBOARD_URL``
    that is the first's must not give slot 2 an address: the MCP entry resolves ``SWITCHBOARD_URL_2`` only, so
    a script that read another source would wait on one server while the entry uses another. With only such
    leftovers set, slot 2 and slot 3 start nothing; with the variable set, they wait at it. Fails if either
    script falls back to ``CLAUDE_PLUGIN_OPTION_SECOND_SERVER_URL`` or the first slot's address."""
    old = Stub([(200, "must not be heard")])
    new = Stub([(409, NOTHING)])
    leftovers = {"CLAUDE_PLUGIN_OPTION_SECOND_SERVER_URL": old.url, "SWITCHBOARD_URL": old.url}
    try:
        for slot in (2, 3):
            for name in ("listen", "session"):
                r = run_script(name, slot, data=tmp_path, stale=leftovers)
                assert (r.returncode, r.stderr) == (0, ""), (slot, name, r)
        assert old.requests == []
        r = run_script("listen", 2, second=(new.url, TOKEN_2), data=tmp_path, stale=leftovers)
        assert (r.returncode, r.stderr) == (0, ""), r
    finally:
        old.close()
        new.close()
    assert old.requests == [] and sent(new, "Authorization") == [f"Bearer {TOKEN_2}"]


def env_tokens(*stubs: Stub) -> dict[str, str]:
    """Each slot's address and token as environment variables: a hand-made setup, or Codex's."""
    names = ("", "_2", "_3")
    return {f"SWITCHBOARD_URL{n}": stub.url for n, stub in zip(names, stubs, strict=True)} | {
        f"SWITCHBOARD_AGENT_TOKEN{n}": token
        for n, token in zip(names, (TOKEN_1, TOKEN_2, TOKEN_3), strict=True)
    }


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize(("name", "event"), [("listen", "Stop"), ("session", "SessionEnd")])
def test_hooks_set_up_by_hand_take_each_slots_token_from_the_environment(
    tmp_path: Path, name: str, event: str
) -> None:
    """Without the plugin (USAGE.md, "The same by hand") there is no setting to type a token in and no
    ``CLAUDE_PLUGIN_DATA``: the scripts read ``SWITCHBOARD_AGENT_TOKEN<_n>``, each to its own server only.
    Fails if a slot has no such fallback or reads another's, or if ignoring the environment in the plugin
    also breaks the hooks a person set up by hand."""
    stubs = [Stub([(409, NOTHING)]) for _ in range(3)]
    try:
        for slot in (1, 2, 3):
            r = run_script(name, slot, event=event, stale={**env_tokens(*stubs), "CURL_HOME": str(tmp_path)})
            assert (r.returncode, r.stderr) == (0, ""), (slot, r)
    finally:
        for stub in stubs:
            stub.close()
    assert [sent(stub, "Authorization") for stub in stubs] == [
        [f"Bearer {token}"] for token in (TOKEN_1, TOKEN_2, TOKEN_3)
    ]


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize(("name", "event"), [("listen", "Stop"), ("session", "SessionEnd")])
def test_the_plugin_never_presents_a_token_from_the_environment(
    tmp_path: Path, name: str, event: str
) -> None:
    """Codex on the same machine keeps its own device's tokens in the same variables. The plugin, signed in
    through the browser, must present its listener key all the same: with Codex's token the server looks for
    the session on Codex's device, answers ``nothing``, and the listener ends without a word, so an idle
    session is never woken. Fails if a slot of the installed plugin (``CLAUDE_PLUGIN_DATA`` is set) sends an
    environment token."""
    keys = (KEY, KEY_2, KEY_3)
    for slot, key in zip((1, 2, 3), keys, strict=True):
        (tmp_path / key_file(slot)).write_text(key + "\n")
    stubs = [Stub([(409, NOTHING)]) for _ in range(3)]
    try:
        for slot in (1, 2, 3):
            r = run_script(name, slot, event=event, data=tmp_path, stale=env_tokens(*stubs))
            assert (r.returncode, r.stderr) == (0, ""), (slot, r)
    finally:
        for stub in stubs:
            stub.close()
    assert [sent(stub, "Authorization") for stub in stubs] == [[f"Bearer {key}"] for key in keys]


@pytest.mark.usefixtures("impl")
def test_the_plugin_with_no_key_sends_nothing_and_logs_it_whatever_the_environment_holds(
    tmp_path: Path,
) -> None:
    """Not signed in yet, with Codex's tokens in the environment: the listener has nothing of its own to
    present, so it asks no server and leaves the ``nokey`` line that says why. Fails if the environment's
    token stands in for the missing key, which hid that nobody had signed in."""
    stubs = [Stub([(409, NOTHING)]) for _ in range(3)]
    try:
        for slot in (1, 2, 3):
            r = run_script("listen", slot, data=tmp_path, stale=env_tokens(*stubs))
            assert (r.returncode, r.stderr) == (0, ""), (slot, r)
    finally:
        for stub in stubs:
            stub.close()
    assert [stub.requests for stub in stubs] == [[], [], []]
    for log in ("listen.log", "listen2.log", "listen3.log"):
        assert "nokey" in (tmp_path / log).read_text(), log


@pytest.mark.usefixtures("impl")
def test_each_slots_listener_waits_at_its_own_server_with_its_own_token(tmp_path: Path) -> None:
    """With all three slots set the listeners run side by side, each its own hook: each waits at its own
    server with its own token, for the same session, and no token goes to another server. A message from
    the third switchboard wakes the session (exit 2) with that switchboard's address and tools first, so the
    agent can tell which one is calling, then the message as the server sent it. The others, which heard
    nothing, are ended by the same turn's UserPromptSubmit hooks, quietly: the session was woken once. Fails
    if a token reaches the wrong server, the wake doesn't name the switchboard, the message is changed, or a
    listener of one slot is ended by another's."""
    note = "[switchboard] bob in #deploy: @claude-1 the build is green"
    a = Stub([None], release_reply=(409, NOTHING))
    b = Stub([None], release_reply=(409, NOTHING))
    c = Stub([None], release_reply=(200, note))
    every = {
        "first": (a.url, TOKEN_1),
        "second": (b.url, TOKEN_2),
        "third": (c.url, TOKEN_3),
        "data": tmp_path,
    }
    try:
        with ThreadPoolExecutor(4) as pool:
            one = pool.submit(run_script, "listen", 1, **every)
            two = pool.submit(run_script, "listen", 2, **every)
            three = pool.submit(run_script, "listen", 3, **every)
            until(lambda: listens(a) and listens(b) and listens(c), timeout=30)
            for stub, token in ((a, TOKEN_1), (b, TOKEN_2), (c, TOKEN_3)):
                assert sent(stub, "Authorization") == [f"Bearer {token}"]
                assert sent(stub, "X-Switchboard-Session") == [SESSION_1]
            c.release.set()  # the third switchboard has a message
            r = three.result(60)
            assert r.returncode == 2, r
            assert r.stderr.splitlines() == [tag3(c), note], r.stderr
            assert not one.done() and not two.done()  # nothing came to the others
            # the woken session's next turn: each slot's prompt hook ends its own listener, and says nothing
            for slot, fut in ((3, None), (2, two), (1, one)):
                quiet = run_script("listen", slot, event="UserPromptSubmit", **every)
                assert (quiet.returncode, quiet.stderr) == (0, ""), quiet
                if fut is not None:
                    r = fut.result(60)
                    assert (r.returncode, r.stderr) == (0, ""), r
                if slot == 3:
                    assert (
                        not one.done() and not two.done()
                    )  # slot 3's hook leaves the others' listeners alone
    finally:
        a.close()
        b.close()
        c.close()


@pytest.mark.usefixtures("impl")
def test_the_first_message_from_any_switchboard_wakes_the_session_once(tmp_path: Path) -> None:
    """Whichever switchboard has a message first wakes the session, and a message wakes it once: the message
    comes out of exactly one listener, the one for the switchboard it came from, even when all have one
    ready. Each wake names its switchboard. Fails if a message is printed by another slot's listener too (a
    double wake), or a wake has no switchboard named."""
    notes = (
        "alice in #ops: @claude-1 page me",
        "bob in #deploy: @claude-1 ship it",
        "eve in #sec: @claude-1 look",
    )
    stubs = [Stub([None], release_reply=(200, f"[switchboard] {n}")) for n in notes]
    every = {
        "first": (stubs[0].url, TOKEN_1),
        "second": (stubs[1].url, TOKEN_2),
        "third": (stubs[2].url, TOKEN_3),
        "data": tmp_path,
    }
    try:
        with ThreadPoolExecutor(3) as pool:
            futs = [pool.submit(run_script, "listen", slot, **every) for slot in (1, 2, 3)]
            until(lambda: all(listens(x) for x in stubs), timeout=30)
            for x in stubs:
                x.release.set()
            woke = [f.result(60) for f in futs]
    finally:
        for x in stubs:
            x.close()
    assert [w.returncode for w in woke] == [2, 2, 2]
    tags = [tag1(stubs[0]), tag2(stubs[1]), tag3(stubs[2])]
    for w, tag, note in zip(woke, tags, notes, strict=True):
        assert w.stderr.splitlines() == [tag, f"[switchboard] {note}"]
        assert all(other not in w.stderr for other in notes if other != note)


@pytest.mark.usefixtures("impl")
def test_with_one_switchboard_a_wake_is_the_message_alone(tmp_path: Path) -> None:
    """The extra slots add nothing for a person who doesn't use them: with no other address a wake is the
    server's message and nothing else, as before. Fails if the first slot's wake is prefixed when there is
    one switchboard only."""
    a = Stub([(200, "[switchboard] bob in #deploy: @claude-1 ship it")])
    try:
        r = run_script("listen", 1, first=(a.url, TOKEN_1), data=tmp_path)
    finally:
        a.close()
    assert (r.returncode, r.stderr) == (2, "[switchboard] bob in #deploy: @claude-1 ship it"), r


@pytest.mark.usefixtures("impl")
def test_the_first_slots_wake_names_its_switchboard_when_only_the_third_has_an_address(
    tmp_path: Path,
) -> None:
    """The first slot's ``[first switchboard ...]`` line appears when *any* other slot has an address, the
    third alone included. Fails if the first slot only looks at slot 2."""
    a = Stub([(200, "[switchboard] bob in #deploy: @claude-1 ship it")])
    try:
        r = run_script(
            "listen", 1, first=(a.url, TOKEN_1), third=("http://sb3.example.com", ""), data=tmp_path
        )
    finally:
        a.close()
    assert r.returncode == 2 and r.stderr.splitlines()[0] == tag1(a), r


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("slot", [2, 3])
def test_a_refused_token_on_one_slot_wakes_the_session_once_and_names_that_slot(
    tmp_path: Path, slot: int
) -> None:
    """When one switchboard refuses its slot's token the listener of that slot stops and wakes the session
    once with the status, which switchboard and what to fix, as it does for one slot; it writes its own log
    (``listen<n>.log``) and its own once-only marker, so no other slot's listener is silenced by it nor
    silences it. Fails if the log or marker is shared, the wake doesn't name the slot or its token, or the
    same refusal wakes the session at every Stop."""
    a = Stub([(409, NOTHING)])
    b = Stub([(401, REFUSED), (401, REFUSED)])
    token = TOKEN_2 if slot == 2 else TOKEN_3
    slots = {"second" if slot == 2 else "third": (b.url, token)}
    both = {"first": (a.url, TOKEN_1), "data": tmp_path, **slots}
    try:
        r = run_script("listen", slot, **both)
        assert r.returncode == 2, r
        assert r.stderr.startswith(f"{tag_of(slot, b)} The listener for this session stopped"), r.stderr
        assert "401" in r.stderr and "(unauthorized)" in r.stderr
        assert f"{WORDS[slot]} agent token" in r.stderr and f"SWITCHBOARD_URL_{slot}" in r.stderr
        assert f"listen{slot}.log" in r.stderr and not (tmp_path / "listen.log").exists()
        [line] = (tmp_path / f"listen{slot}.log").read_text().splitlines()
        assert f"session={SESSION_1}" in line and "status=401" in line
        again = run_script("listen", slot, **both)
        assert (again.returncode, again.stderr) == (0, ""), again  # the same reason again: logged, not woken
        first = run_script("listen", 1, **both)  # the first slot's server is fine, and its marker is its own
        assert (first.returncode, first.stderr) == (0, ""), first
        assert token not in (tmp_path / f"listen{slot}.log").read_text() + r.stderr
        assert not (tmp_path / f"stopped-{SESSION_1}").exists()
    finally:
        a.close()
        b.close()


@pytest.mark.usefixtures("impl")
def test_each_slot_presents_its_own_listener_key_when_no_token_is_typed(tmp_path: Path) -> None:
    """With all slots signed in through the browser each listener reads its own key file
    (``listener-key-<pid>``, ``listener-key2-<pid>``, ``listener-key3-<pid>``) and presents it to its own
    server only: each entry's helper made a key the others never saw. Fails if one slot presents another's
    key, which the other server would take as a key it doesn't know, or the file names collide."""
    (tmp_path / f"listener-key-{ME}").write_text(KEY + "\n")
    (tmp_path / f"listener-key2-{ME}").write_text(KEY_2 + "\n")
    (tmp_path / f"listener-key3-{ME}").write_text(KEY_3 + "\n")
    a, b, c = Stub([(409, NOTHING)]), Stub([(409, NOTHING)]), Stub([(409, NOTHING)])
    every = {"first": (a.url, ""), "second": (b.url, ""), "third": (c.url, ""), "data": tmp_path}
    try:
        for slot in (1, 2, 3):
            r = run_script("listen", slot, **every)
            assert (r.returncode, r.stderr) == (0, ""), r
    finally:
        a.close()
        b.close()
        c.close()
    assert sent(a, "Authorization") == [f"Bearer {KEY}"]
    assert sent(b, "Authorization") == [f"Bearer {KEY_2}"]
    assert sent(c, "Authorization") == [f"Bearer {KEY_3}"]


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("slot", [2, 3])
def test_a_slot_with_no_key_yet_waits_for_its_own_key_not_the_others(tmp_path: Path, slot: int) -> None:
    """Only the other slots' keys exist: this slot's listener, at Stop, finds none and ends quietly with a
    line in its own log, without sending another slot's key to its server. Fails if it falls back to another
    slot's key, which would hand one switchboard another's key."""
    for name, key in (("", KEY), ("2", KEY_2), ("3", KEY_3)):
        if name != str(slot):
            (tmp_path / f"listener-key{name}-{ME}").write_text(key + "\n")
    a, b = Stub([(409, NOTHING)]), Stub([(409, NOTHING)])
    mine = {"second" if slot == 2 else "third": (b.url, "")}
    try:
        r = run_script("listen", slot, first=(a.url, ""), data=tmp_path, **mine)
    finally:
        a.close()
        b.close()
    assert (r.returncode, r.stderr) == (0, ""), r
    assert a.requests == [] and b.requests == []
    assert "nokey" in (tmp_path / f"listen{slot}.log").read_text()


@pytest.mark.usefixtures("impl")
def test_each_slot_reports_session_start_and_end_to_its_own_server(tmp_path: Path) -> None:
    """``bin/session`` reports a session's start and end to the switchboard of its slot, with that slot's
    token, so every switchboard learns that the session is up and later gone. Fails if an extra slot reports
    to another server or with another token."""
    a, b, c = Stub([(200, "{}")]), Stub([(200, "{}")]), Stub([(200, "{}")])
    every = {
        "first": (a.url, TOKEN_1),
        "second": (b.url, TOKEN_2),
        "third": (c.url, TOKEN_3),
        "data": tmp_path,
    }
    try:
        for slot in (1, 2, 3):
            assert run_script("session", slot, event="SessionEnd", **every).returncode == 0
    finally:
        a.close()
        b.close()
        c.close()
    for stub, token in ((a, TOKEN_1), (b, TOKEN_2), (c, TOKEN_3)):
        assert [(m, p) for m, p, _, _ in stub.requests] == [("POST", "/mcp/session")]
        assert sent(stub, "Authorization") == [f"Bearer {token}"]
        assert json.loads(stub.requests[0][3])["session_id"] == SESSION_1


@pytest.mark.usefixtures("impl")
@pytest.mark.parametrize("slot", [1, 2, 3])
def test_each_slot_falls_back_to_its_own_recorded_key_and_tells_its_own_notice(
    tmp_path: Path, slot: int
) -> None:
    """Each slot has its own newest key and its own recorded key (``listener-keyok<n>-<pid>``). With the
    newest unknown, a slot's listener and its session report present that slot's recorded key, never another
    slot's, and when no key of its own works the notice names its own entry (``switchboard-<n>``) and its
    own log. Fails if a slot borrows another's recorded key, or tells another slot's way to reconnect."""
    suffix = "" if slot == 1 else str(slot)
    for name, newest, recorded in (("", KEY, OLD), ("2", KEY_2, KEY_3), ("3", KEY_3, KEY_2)):
        (tmp_path / f"listener-key{name}-{ME}").write_text(newest + "\n")
        put_ok(tmp_path, recorded, slot=name)
    mine = {1: OLD, 2: KEY_3, 3: KEY_2}[slot]
    others = {"first": ("http://127.0.0.1:9", ""), "second": ("http://127.0.0.1:9", "")}
    for script, event in (("listen", "Stop"), ("session", "SessionEnd")):
        stub = Stub([(401, UNKNOWN), (200, "woken")])
        which = {1: "first", 2: "second", 3: "third"}[slot]
        try:
            r = run_script(script, slot, **{**others, which: (stub.url, "")}, event=event, data=tmp_path)
        finally:
            stub.close()
        assert r.returncode == (2 if script == "listen" else 0), r
        newest = {1: KEY, 2: KEY_2, 3: KEY_3}[slot]
        assert sent(stub, "Authorization") == [f"Bearer {newest}", f"Bearer {mine}"], script
    stub = Stub([(401, UNKNOWN)] * 50)
    (tmp_path / f"stopped{suffix}-{SESSION_1}").unlink(missing_ok=True)
    try:
        r = run_script(
            "listen",
            slot,
            **{**others, which: (stub.url, "")},
            data=tmp_path,
            stale={"SWITCHBOARD_LISTEN_GRACE_S": "1"},
        )
    finally:
        stub.close()
    assert r.returncode == 2, r
    entry = "switchboard" if slot == 1 else f"switchboard-{slot}"
    assert f"(/mcp, choose {entry}, then Reconnect, or Authenticate if it asks)" in r.stderr, r.stderr
    assert f"listen{suffix}.log" in r.stderr
    assert sent(stub, "Authorization")[:2] == [f"Bearer {newest}", f"Bearer {mine}"]


@pytest.mark.usefixtures("impl")
def test_a_slots_helper_clears_only_its_own_slots_recorded_keys(tmp_path: Path) -> None:
    """The clean-up of gone Claude Codes' files removes a slot's ``listener-keyok<n>-<pid>`` of a process
    that has gone, with that slot's key, and touches no other slot's recorded key. Fails if a slot's helper
    removes another slot's recorded key (that slot's listener would lose its fallback), or leaves its own."""
    gone = subprocess.Popen(["sleep", "0"])
    gone.wait()
    for slot in (1, 2, 3):
        put_ok(tmp_path, OLD, owner=gone.pid, slot="" if slot == 1 else str(slot))
    hash_of(run_slot_headers(tmp_path, 3))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [f"listener-keyok-{gone.pid}", f"listener-keyok2-{gone.pid}", key_file(3)]
    )
    hash_of(run_slot_headers(tmp_path, 2))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [f"listener-keyok-{gone.pid}", key_file(2), key_file(3)]
    )
    hash_of(run_slot_headers(tmp_path, 1))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(key_file(s) for s in (1, 2, 3))
    assert not ok_file(tmp_path, gone.pid).exists()


def run_slot_headers(
    data: Path, slot: int, connecting: str | None = None
) -> subprocess.CompletedProcess[str]:
    """The helper as the entry of a slot starts it: the extra entries' command adds the slot (``sh``), or
    ``headers.ps1`` gets the slot as its second argument (``pwsh``, what ``headers.cmd`` passes)."""
    if CURRENT_IMPL[0] == "sh":
        command = {1: HELPER_COMMAND, 2: HELPER_COMMAND_2, 3: HELPER_COMMAND_3}[slot]
        return run_headers(data, command=command, connecting=connecting)
    env = {"PATH": os.environ["PATH"]}
    if connecting is not None:
        env["CLAUDE_CODE_MCP_SERVER_URL"] = connecting
    argv, throwaway = script_run("headers", env)
    try:
        return subprocess.run(
            [*argv, str(data), *([str(slot)] if slot != 1 else [])],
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


def key_file(slot: int) -> str:
    return f"listener-key{'' if slot == 1 else slot}-{ME}"


@pytest.mark.usefixtures("impl")
def test_the_helper_keeps_a_separate_key_for_each_slot(tmp_path: Path) -> None:
    """All three entries' helpers run in the same Claude Code and the same data folder. Each, told its slot,
    keeps its key in ``listener-key<n>-<pid>`` and prints that key's hash; no other slot's file or key is
    touched by it, so each switchboard learns the hash of its own key only. Fails if two share a file (the
    later connection would replace the other slot's key, and that slot's listener would present a key its
    server never learned), or a hash isn't of the file's key."""
    hashes = {slot: hash_of(run_slot_headers(tmp_path, slot)) for slot in (1, 2, 3)}
    keys = {slot: (tmp_path / key_file(slot)).read_text().strip() for slot in (1, 2, 3)}
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(key_file(s) for s in (1, 2, 3))
    assert len(set(keys.values())) == 3 and len(set(hashes.values())) == 3
    for slot in (1, 2, 3):
        assert hashlib.sha256(keys[slot].encode()).hexdigest() == hashes[slot]
    again = hash_of(run_slot_headers(tmp_path, 1))  # the first slot reconnects
    assert again != hashes[1]
    assert (tmp_path / key_file(2)).read_text().strip() == keys[2]
    assert (tmp_path / key_file(3)).read_text().strip() == keys[3]


@pytest.mark.usefixtures("impl")
def test_each_slots_helper_says_which_server_its_own_key_is_for(tmp_path: Path) -> None:
    """Three entries, three switchboards: each one's helper writes the address it was run for beside its own
    key, so a call can be hosted with the key of the switchboard its room is on (§54). Fails if two slots
    share the file, or one slot's connection changes another's."""
    for slot in (1, 2, 3):
        hash_of(run_slot_headers(tmp_path, slot, f"https://{slot}.example.com/mcp?via=plugin"))
    hash_of(run_slot_headers(tmp_path, 2, "https://moved.example.com/mcp?via=plugin"))
    said = {p.name: p.read_text().strip() for p in tmp_path.glob("listener-server*")}
    assert said == {
        f"listener-server-{ME}": "https://1.example.com",
        f"listener-server2-{ME}": "https://moved.example.com",
        f"listener-server3-{ME}": "https://3.example.com",
    }


@pytest.mark.usefixtures("impl")
def test_a_slots_helper_clears_only_its_own_slots_dead_keys(tmp_path: Path) -> None:
    """Each connection leaves a key file, and the helper removes the files of Claude Codes that have gone:
    each slot's helper only those of its own slot, so none can delete a key another slot's listener of a live
    session still reads. Fails if one slot's helper removes another slot's file."""
    gone = subprocess.Popen(["sleep", "0"])
    gone.wait()
    names = {slot: f"listener-key{'' if slot == 1 else slot}-{gone.pid}" for slot in (1, 2, 3)}
    for name in names.values():
        (tmp_path / name).write_text(KEY + "\n")
    hash_of(run_slot_headers(tmp_path, 3))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([names[1], names[2], key_file(3)])
    hash_of(run_slot_headers(tmp_path, 2))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([names[1], key_file(2), key_file(3)])
    hash_of(run_slot_headers(tmp_path, 1))
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(key_file(s) for s in (1, 2, 3))


def test_the_scripts_name_the_slots_files_apart_from_each_other() -> None:
    """The first slot's file names are what they were, and each other slot's differ in a digit that no other
    slot's patterns can match: ``listener-key-*`` never matches ``listener-key2-<pid>``, so a slot's clean-up
    cannot remove another's keys, and a session id can never make two slots' markers collide
    (``listening2-<id>`` and ``listening-<id>`` have different prefixes). Fails if a name of one slot starts
    with another slot's prefix."""
    names = {
        1: ["listener-key-", "listener-server-", "listening-", "stopped-", "ended-", "listen.log"],
        2: ["listener-key2-", "listener-server2-", "listening2-", "stopped2-", "ended2-", "listen2.log"],
        3: ["listener-key3-", "listener-server3-", "listening3-", "stopped3-", "ended3-", "listen3.log"],
    }
    for a, b in ((1, 2), (1, 3), (2, 3)):
        for one, two in zip(names[a], names[b], strict=True):
            assert not two.startswith(one) and not one.startswith(two)
    text = (CLAUDE_PLUGIN / "bin" / "listen").read_text()
    for needle in (
        "listening$n-$sid",
        "stopped$n-$sid",
        "ended$n-$sid",
        "listen$n.log",
        "listener-key$n-",
        "listener-keyok$n-",
    ):
        assert needle in text, needle
    assert re.search(r"^case \$\{1:-\} in 2\) n=2 ;; 3\) n=3 ;; \*\) n= ;; esac", text, re.M)


def test_both_implementations_label_an_extra_slots_wake_and_look_at_both_other_addresses() -> None:
    """The label is given when any other slot's address is set *or* the script is an extra slot's, in the
    ``sh`` and the PowerShell listener (where ``pwsh`` isn't installed this is the check that runs). Fails if
    either implementation drops the extra-slot clause (a slot's wake would then read as a plain
    ``[switchboard]`` when the first has no address in its environment, #1100, #1082) or looks at only one of
    the other addresses."""
    sh = (CLAUDE_PLUGIN / "bin" / "listen").read_text()
    ps = (CLAUDE_PLUGIN / "bin" / "windows" / "listen.ps1").read_text()
    assert 'if [ -n "$n" ] || [ -n "${SWITCHBOARD_URL_2:-}" ] || [ -n "${SWITCHBOARD_URL_3:-}" ]; then' in sh
    assert "if ($other -or $n) { $label =" in ps
    assert "$other = First $env:SWITCHBOARD_URL_2 $env:SWITCHBOARD_URL_3" in ps
    for text in (sh, ps):
        assert "CLAUDE_PLUGIN_OPTION_SECOND_SERVER_URL" not in text.replace("# ", "")  # no longer read
