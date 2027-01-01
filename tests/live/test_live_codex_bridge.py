"""Live Codex through the local bridge (DESIGN.md §49.19, #1186). Opt-in: ``SWITCHBOARD_LIVE=codex``.

A quiet turn ends at once, a room message then starts a turn through ``codex queue``, and a typed message is answered
while the bridge waits. One real ``codex`` on a temp CODEX_HOME, as ``test_live_codex.py``; the bridge is this
checkout's, run by the Python of the test.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from harness import scenarios
from harness.codex import CodexRun, plugin_dir, toml_str
from harness.world import skip_reason

pytestmark = pytest.mark.live

_why = skip_reason("codex", "codex")
if _why:
    pytest.skip(_why, allow_module_level=True)


class BridgeRun(CodexRun):
    def prepare(self) -> None:
        super().prepare()
        cfg = self.codex_home / "config.toml"
        text = cfg.read_text()
        start = text.index("[mcp_servers.switchboard]")
        end = text.index("\n\n", start)
        entry = "\n".join(
            [
                "[mcp_servers.switchboard]",
                f"command = {toml_str(sys.executable)}",
                f"args = [{toml_str(str(plugin_dir() / 'bin' / 'two-servers.py'))}]",
                'env_vars = ["SWITCHBOARD_URL", "SWITCHBOARD_AGENT_TOKEN", "CODEX_HOME"]',
                "tool_timeout_sec = 86400",
            ]
        )
        cfg.write_text(text[:start] + entry + text[end:])

    def env(self) -> dict[str, str]:
        return {**super().env(), "SWITCHBOARD_URL": self.broker.url}

    def turns(self) -> list[dict[str, Any]]:
        out = []
        for f in sorted((self.codex_home / "sessions").rglob("*.jsonl")):
            for line in f.read_text(errors="replace").splitlines():
                row = json.loads(line)
                pay = row.get("payload") or {}
                kind = pay.get("type")
                if row.get("type") == "event_msg" and kind in ("task_started", "task_complete", "turn_aborted"):
                    out.append({"at": row["timestamp"], "type": kind, "text": ""})
                elif row.get("type") == "response_item" and kind == "message" and pay.get("role") == "user":
                    text = " ".join(c.get("text") or "" for c in pay.get("content") or [])
                    out.append({"at": row["timestamp"], "type": "user_message", "text": text[:400]})
        return out

    def ended(self) -> bool:
        t = [x["type"] for x in self.turns() if x["type"] != "user_message"]
        return bool(t) and t[-1] in ("task_complete", "turn_aborted")


def show(run: BridgeRun) -> None:
    for t in run.turns():
        print(t["at"][11:23], t["type"], t["text"][:160].replace("\n", " "))


@pytest.fixture(scope="module")
def run() -> Iterator[BridgeRun]:
    r = BridgeRun("codex-1")
    try:
        r.start()
        yield r
    finally:
        show(r)
        r.stop()
    assert r.results["drift_fail"] == [], f"the user's own Codex config changed: {r.results['drift_fail']}"
    assert r.results["leftover_processes"] == [], "processes of the run outlived it"
    assert not (r.codex_home / "auth.json").exists(), "the copy of the login was not deleted"


def test_1_join_and_the_turn_ends(run: BridgeRun) -> None:
    scenarios.join_and_say(run)
    run.wait(run.ended, 20, "the turn to end while the bridge waits")


def test_2_a_mention_wakes_it_with_the_fixed_line(run: BridgeRun) -> None:
    run.wait_settled()
    word = f"pong-{scenarios.nonce()}"
    asked = run.mention(scenarios.say_text(word))
    answer = run.reply(word, after=asked)
    lines = [t["text"] for t in run.turns() if t["type"] == "user_message"]
    assert any(t.startswith("[switchboard] New messages came") for t in lines), lines
    assert not any(word in t for t in lines), "a room's words were queued as the person's"
    scenarios.record(run, "queue_wake", seconds=scenarios.latency(run, asked, answer))
    run.wait(run.ended, 30, "the woken turn to end")


def test_3_a_typed_message_is_answered_while_it_waits(run: BridgeRun) -> None:
    run.wait_settled()
    n = len(run.turns())
    run.type("Reply with the single word: banana")
    run.wait(lambda: len(run.turns()) > n and run.ended(), 60, "the typed message's turn to run and end")
    word = f"again-{scenarios.nonce()}"
    asked = run.mention(scenarios.say_text(word))
    run.reply(word, after=asked)


def test_4_long_idle(run: BridgeRun) -> None:
    idle = float(os.environ.get("SB_IDLE_S") or 0)
    if not idle:
        pytest.skip("SB_IDLE_S not set")
    run.wait(run.ended, 30, "idle")
    time.sleep(idle)
    word = f"late-{scenarios.nonce()}"
    asked = run.mention(scenarios.say_text(word))
    answer = run.reply(word, after=asked)
    scenarios.record(run, "idle_then_woken", idle=idle, seconds=scenarios.latency(run, asked, answer))
