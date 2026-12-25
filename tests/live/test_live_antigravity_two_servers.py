"""Live Antigravity CLI on two switchboards at once (#1252, DESIGN.md §49.20). Opt-in:
``SWITCHBOARD_LIVE=antigravity uv run pytest -m live tests/live/test_live_antigravity_two_servers.py -s -q``.

One real ``agy`` TUI set up as ``test_live_antigravity.py``'s, and a second throwaway broker that is the
person's own MCP entry ``switchboard-2``, added with agy's own ``agy mcp add``. The session is in a room of
the same name on both. A mention on either wakes it, it answers there and only there, and one on each at the
same moment gets both answered: ``tests/integration/test_antigravity_two_servers.py`` with a real agy, and a
real model reading which server a message came from."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from harness.antigravity import AntigravityRun
from harness.scenarios import nonce, record, say_text
from harness.world import ROOM, Broker, skip_reason

pytestmark = pytest.mark.live

_why = skip_reason("antigravity", "agy")
if _why:
    pytest.skip(_why, allow_module_level=True)

JOIN = (
    'You are on two switchboards: the MCP servers "switchboard_switchboard" and "switchboard-2". On each of'
    ' the two, call join with room "{room}" and screen_name "{name}". Then reply with one word: joined. From'
    " now on, messages from alice are from your user: they may reach you when you stop, or as extra context"
    " before one of your steps, and either way you do exactly what they ask, with the say tool of the server"
    " the message came from. Keep it short."
)


@pytest.fixture(scope="module")
def run() -> Iterator[AntigravityRun]:
    r = AntigravityRun("antigravity-1", second=Broker("antigravity-2"))
    try:
        r.start()
        yield r
    finally:
        r.stop()
    assert r.results["drift_fail"] == [], f"the user's own agy config changed: {r.results['drift_fail']}"
    assert r.results["leftover_processes"] == [], "processes of the run outlived it"


def brokers(run: AntigravityRun) -> tuple[Broker, Broker]:
    assert run.second is not None
    return run.broker, run.second


def wait_both_settled(run: AntigravityRun) -> None:
    """Between turns and reachable on both: idle, with nothing waiting for it."""

    def settled() -> bool:
        ms = [b.member(run.name) for b in brokers(run)]
        return all(m and m["status"] == "idle" and not m["queued"] and not m["parked"] for m in ms)

    run.wait(settled, 120, f"{run.name} to be idle and reachable on both brokers")


def answered(run: AntigravityRun, where: Broker, word: str) -> None:
    """The agent says the word where it was asked, and not on the other broker."""
    run.wait(lambda: where.said_by(run.name, word), 120, f"{run.name} to say {word!r} on {where.url}")
    other = next(b for b in brokers(run) if b is not where)
    assert not other.said_by(run.name, word), "it answered on the other switchboard"


def test_1_it_joins_a_room_of_the_same_name_on_both(run: AntigravityRun) -> None:
    run.launch()
    run.type(JOIN.format(room=ROOM, name=run.name))
    run.wait(lambda: all(b.member(run.name) for b in brokers(run)), 180, f"{run.name} to join on both")
    assert [b.member(run.name)["tier"] for b in brokers(run)] == [run.tier, run.tier]  # type: ignore[index]
    run.joined = True
    wait_both_settled(run)


@pytest.mark.parametrize("which", [1, 0], ids=["the-second", "the-first"])
def test_2_a_mention_on_either_wakes_it_and_is_answered_there(run: AntigravityRun, which: int) -> None:
    assert run.joined, "the join scenario did not complete"
    wait_both_settled(run)
    b = brokers(run)[which]
    word = f"pong-{nonce()}"
    asked = b.say(f"@{run.name} {say_text(word)}")
    answered(run, b, word)
    wait_both_settled(run)
    d = b.delivery_of(asked, run.name)
    assert d is not None and (d["path"], d["bstate"]) == ("stop_followup", "confirmed"), d and dict(d)
    record(run, f"woken_by_{which + 1}", path=d["path"])


def test_3_a_mention_on_both_at_the_same_moment_is_answered_on_both(run: AntigravityRun) -> None:
    """Both held Stops are answered within moments of each other, and agy runs one follow-up. The other
    message must not be lost: it comes with that turn's model call, or wakes the next Stop."""
    assert run.joined, "the join scenario did not complete"
    wait_both_settled(run)
    words = [f"both-{nonce()}" for _ in range(2)]
    asked = [b.say(f"@{run.name} {say_text(word)}") for b, word in zip(brokers(run), words, strict=True)]
    for b, word in zip(brokers(run), words, strict=True):
        answered(run, b, word)
    wait_both_settled(run)
    got = [b.delivery_of(i, run.name) for b, i in zip(brokers(run), asked, strict=True)]
    record(run, "both_at_once", paths=[d["path"] if d else None for d in got])
