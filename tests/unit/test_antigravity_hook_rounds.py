"""Antigravity's hook waits at Stop in rounds (DESIGN.md §49.20), and parks again only after a round that ran
out: the broker says so (``X-Switchboard-Park``), by the listener's own rule. A round a newer Stop or another
hook ended early ends the wait, however late in the round it came, so an older hook never parks over a newer
one (#1125's review). A broker older than that says nothing, and then the wait ends after one round: no time
held tells a round that ran out from a newer Stop's takeover just before its end. A stand-in ``send`` and
clock: no broker, no waiting."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

PATH = Path(__file__).resolve().parents[2] / "plugins" / "antigravity" / "lib" / "hook.py"
spec = importlib.util.spec_from_file_location("antigravity_hook_rounds_under_test", PATH)
assert spec is not None and spec.loader is not None
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

CONTINUE = {"decision": "continue", "reason": "[switchboard] a message"}
BODY = {"harness": "antigravity", "event": "Stop", "session_id": "s"}


class Clock:
    """The hook's ``time``: a clock that moves only when a round is answered."""

    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def park(
    monkeypatch: pytest.MonkeyPatch, answers: list[tuple[float, str | None, Any]]
) -> tuple[Any, list[int]]:
    """Run the hook's wait against answers of (seconds the round was held, what the broker said of its end,
    the reply). Returns what the wait returned and the ``wait_s`` of each round it posted."""
    clock = Clock()
    waits: list[int] = []

    def send(
        server: Any, body: dict[str, Any], timeout: float, retry_stop: bool = False, info: Any = None
    ) -> Any:
        held, said, reply = answers[len(waits)]
        waits.append(body["wait_s"])
        clock.t += held
        if info is not None:
            info["park"] = said
        return reply

    monkeypatch.setattr(hook, "time", clock)
    monkeypatch.setattr(hook, "send", send)
    monkeypatch.delenv(hook.ROUND_ENV, raising=False)
    return hook.park(hook.Server(hook.SERVER, "https://sb.example.com", "sbat_x"), BODY), waits


def test_a_round_a_newer_stop_ended_just_before_its_end_ends_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer Stop of the session took the park 894 s into a 900 s round (the broker holds 895): the answer
    is empty, as a timeout's, and came as late. The broker says the park was ended, so the hook stops. Fails
    if the hook judges by the time alone, parks again and takes the park back from the newer Stop."""
    got, waits = park(monkeypatch, [(894, "ended", {}), (1, None, CONTINUE)])
    assert got == {} and waits == [900]


def test_a_round_the_broker_says_ran_out_parks_again_and_a_message_ends_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if a round that ran out ends the wait, or the next round asks for more than 900 s."""
    got, waits = park(monkeypatch, [(895, "again", {}), (30, None, CONTINUE)])
    assert got == CONTINUE and waits == [900, 900]


def test_a_word_the_hook_does_not_know_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails open if anything but ``again`` from the broker starts another round."""
    got, waits = park(monkeypatch, [(895, "maybe", {}), (1, None, CONTINUE)])
    assert got == {} and waits == [900]


@pytest.mark.parametrize("held", [894.0, 895.0])
def test_an_older_broker_that_says_nothing_ends_the_wait_after_one_round(
    monkeypatch: pytest.MonkeyPatch, held: float
) -> None:
    """A broker older than the header answers an empty round with no word, the same whether the round ran out
    (895 s) or a newer Stop took the park at 894 s. The hook can't tell them apart, so it must not park over
    the newer Stop: the wait ends. Fails if the hook judges by the time held (#1125's review, F2 reopened)."""
    got, waits = park(monkeypatch, [(held, None, {}), (1, None, CONTINUE)])
    assert got == {} and waits == [900]


def test_the_rounds_end_at_the_hook_s_own_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rounds that all run out stop within ``WAIT_S`` (3630 s): four of 900 s and a last one of what is left,
    then nothing. Fails if a round asks for more time than the hook has left, or the wait goes on."""
    answers = [(895.0, "again", {})] * 4 + [(45.0, "again", {})]
    got, waits = park(monkeypatch, answers)
    assert got is None and waits == [900, 900, 900, 900, 50]


@pytest.mark.parametrize("status", [503, 520, 521, 522, 523, 524])
def test_a_gateway_error_is_retried_and_the_wake_still_arrives(
    monkeypatch: pytest.MonkeyPatch, status: int, tmp_path: Path
) -> None:
    """A gateway's 520 to 524 (Cloudflare's origin errors, made by the gateway, not the broker; one is how
    a hosted switchboard's edge cuts a long wait, #1216) are tried again like 503, and the wake that follows
    is delivered with no sign-in notice. Fails if the status ends the wait."""
    import io
    import urllib.error

    clock = Clock()
    calls: list[int] = []

    class Opener:
        def open(self, req: Any, timeout: float = 0) -> Any:
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.HTTPError(req.full_url, status, "edge", {}, io.BytesIO())  # type: ignore[arg-type]
            return _Reply(b'{"decision": "continue", "reason": "wake"}')

    class _Reply:
        status = 200
        headers: dict[str, str] = {"X-Switchboard-Park": "ended"}

        def __init__(self, raw: bytes) -> None:
            self.raw = raw

        def __enter__(self) -> _Reply:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

        def read(self, n: int = -1) -> bytes:
            return self.raw

    monkeypatch.setattr(hook, "time", clock)
    monkeypatch.setattr(hook, "opener", lambda: Opener())
    # the address and the token are the plugin's own values in agy's config.json, two folders above the
    # plugin's
    plugin = tmp_path / "config" / "plugins" / "switchboard"
    plugin.mkdir(parents=True)
    values = {
        "SWITCHBOARD_URL": "https://switchboard.example.com",
        "SWITCHBOARD_AGENT_TOKEN": "sbat_" + "x" * 43,
    }
    server = {"switchboard_switchboard": {"variables": values}}
    (tmp_path / "config" / "config.json").write_text(
        json.dumps({"plugins": {"switchboard": {"enabled": True, "mcp": server}}})
    )
    monkeypatch.setenv("PLUGIN_ROOT", str(plugin))
    monkeypatch.delenv(hook.ROUND_ENV, raising=False)
    [server] = hook.servers()
    got = hook.park(server, BODY)
    assert got == {"decision": "continue", "reason": "wake"}
    assert len(calls) == 2
