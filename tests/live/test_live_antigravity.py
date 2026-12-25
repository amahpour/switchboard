"""Live Antigravity CLI over HTTPS (DESIGN.md §12.4, §49.20). Opt-in: ``SWITCHBOARD_LIVE=antigravity uv run
pytest -m live tests/live/test_live_antigravity.py -s -q``.

One real ``agy`` TUI in a private tmux server, with this checkout's ``plugins/antigravity`` installed in a
temp $HOME (``harness/antigravity.py``), signed in with the person's own login (linked, never copied), against
a throwaway broker in a temp home. ``SWITCHBOARD_LIVE_AGY_MODEL`` picks the model (``gemini-helium-low`` by
default). The scenarios are ``harness/scenarios.py``'s, in order, and one of agy's own: while the session
waits in its Stop hook, a prompt its person types runs with no Esc, because the hook steps aside. Quitting agy
does not show it offline (agy reports no end of a session), so that scenario is its own too: idle and not
listening. The real ``~/.gemini`` must not change."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from harness import scenarios
from harness.antigravity import AntigravityRun
from harness.scenarios import nonce, record, say_text
from harness.world import skip_reason

pytestmark = pytest.mark.live

_why = skip_reason("antigravity", "agy")
if _why:
    pytest.skip(_why, allow_module_level=True)


@pytest.fixture(scope="module")
def run() -> Iterator[AntigravityRun]:
    r = AntigravityRun("antigravity-1")
    try:
        r.start()
        yield r
    finally:
        r.stop()
    assert r.results["drift_fail"] == [], f"the user's own agy config changed: {r.results['drift_fail']}"
    assert r.results["leftover_processes"] == [], "processes of the run outlived it"


def test_1_join_and_say(run: AntigravityRun) -> None:
    scenarios.join_and_say(run)


def test_2_woken_while_idle_by_a_mention(run: AntigravityRun) -> None:
    scenarios.idle_wake(run)


def test_3_busy_during_a_task_then_a_mention_arrives_at_the_next_model_call(run: AntigravityRun) -> None:
    scenarios.mid_task(run)
    run.wait_settled()


def test_4_a_prompt_typed_while_it_listens_runs_without_esc(run: AntigravityRun) -> None:
    """The session is idle and its Stop hook waits on the broker. The person types a prompt and presses Enter:
    agy queues it behind the hook, which sees it in history.jsonl and steps aside within a second, and agy
    runs it. No Esc, and nothing else typed. The prompt asks for a say, so the answer is in the room."""
    assert run.joined, "the join scenario did not complete"
    run.wait_settled()
    before = run.last_id()
    word = f"typed-{nonce()}"
    run.type(f'call say with the text "{word}"')
    run.reply(word, after=before, timeout=180)
    run.wait_settled(180)  # the turn ended and the hook waits again: it is listening
    record(run, "typed_while_listening", escaped=False)


def test_5_quit_leaves_it_idle_and_not_listening_and_a_resume_is_woken(run: AntigravityRun) -> None:
    """Quitting agy (Ctrl+C) kills its held hook, so the broker ends the park: the member stays in the room,
    idle (agy reports no end of a session, so it never shows offline), and a mention then waits, with the
    reason, for its person to type. Resumed, it gets that mention with their first prompt, and the next one
    wakes it."""
    assert run.joined, "the join scenario did not complete"
    run.wait_settled()
    run.quit()
    run.last_screen = run.wait_exited(60)
    word = f"quit-{nonce()}"
    asked = run.mention(say_text(word))
    run.wait(lambda: (run.member() or {}).get("parked"), 60, "the mention to wait for the quit session")
    m = run.member()
    assert m is not None and m["status"] == "idle" and m["queued"] >= 1, m
    assert "type in Antigravity" in (m["parked_reason"] or ""), m
    record(run, "quit", status=m["status"], parked_reason=m["parked_reason"])
    scenarios.resume(run)
    run.reply(word, after=asked)


def test_6_a_revoked_token_ends_it(run: AntigravityRun) -> None:
    scenarios.revoked_token(run)
