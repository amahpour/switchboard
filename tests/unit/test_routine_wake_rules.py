"""A cloud agent's routine wake (#1060, DESIGN.md §49.17): what may be saved, what a fire says, and when one
is sent. Pure: the URL and token checks, the fixed text, what an answer means, and ``rules.RoutineWake`` on a
``FakeClock``, so every rule is a time advanced, never slept."""

from __future__ import annotations

import pytest
from conftest import FakeClock

from switchboard import routine_wake
from switchboard.delivery import rules
from switchboard.models import Item

GOOD = "https://api.anthropic.com/v1/claude_code/routines/trig_01AbCdEf234/fire"


# ------------------------------------------------------------------ the URL
def test_the_fire_url_is_kept_as_its_routine_id_and_rebuilt() -> None:
    """The one accepted shape gives its routine id, and the URL sent is rebuilt from it, so it is never the
    string a person typed. Fails if a URL that passes is used as typed, or the id is read wrongly."""
    assert routine_wake.fire_url_problem(GOOD) is None
    assert routine_wake.routine_of(GOOD) == "trig_01AbCdEf234"
    assert routine_wake.fire_url("trig_01AbCdEf234") == GOOD
    with pytest.raises(ValueError):
        routine_wake.fire_url("trig_../x")


@pytest.mark.parametrize(
    "url",
    [
        "http://api.anthropic.com/v1/claude_code/routines/trig_01AbCdEf234/fire",  # not https
        "https://api.anthropic.com:443/v1/claude_code/routines/trig_01AbCdEf234/fire",  # a port, even 443
        "https://api.anthropic.com:8443/v1/claude_code/routines/trig_01AbCdEf234/fire",
        "https://user@api.anthropic.com/v1/claude_code/routines/trig_01AbCdEf234/fire",  # userinfo
        "https://user:pw@api.anthropic.com/v1/claude_code/routines/trig_01AbCdEf234/fire",
        "https://api.anthropic.com@evil.example.com/v1/claude_code/routines/trig_01AbCdEf234/fire",
        "https://api.anthropic.com.evil.example.com/v1/claude_code/routines/trig_01AbCdEf234/fire",
        "https://evil.example.com/v1/claude_code/routines/trig_01AbCdEf234/fire",  # another host
        # the host exactly as written
        "https://API.anthropic.com/v1/claude_code/routines/trig_01AbCdEf234/fire",
        "https://api.anthropic.com/v1/claude_code/routines/trig_01AbCdEf234/fire?x=1",  # a query
        "https://api.anthropic.com/v1/claude_code/routines/trig_01AbCdEf234/fire?",
        "https://api.anthropic.com/v1/claude_code/routines/trig_01AbCdEf234/fire#x",  # a fragment
        "https://api.anthropic.com/v1/claude_code/routines/trig_01AbCdEf234/fire/",  # another path
        "https://api.anthropic.com/v1/claude_code/routines/trig_01AbCdEf234",
        "https://api.anthropic.com/v1/claude_code/routines/routine_01AbCdEf234/fire",  # not trig_
        "https://api.anthropic.com/v1/claude_code/routines/trig_/fire",  # no id
        "https://api.anthropic.com/v1/claude_code/routines/trig_01-Ab/fire",  # other characters
        "https://api.anthropic.com/v1/claude_code/routines/trig_01%2e%2e/fire",
        "https://api.anthropic.com/v1/claude_code/routines/trig_" + "a" * 65 + "/fire",  # over the cap
        "https://api.anthropic.com/v1/claude_code/routines/../routines/trig_01AbCdEf234/fire",
        " " + GOOD,
        GOOD + "\n",
        "https://api.anthropic.com/v1/claude_code/routines/trig_01ÄbC/fire",
        "",
        None,
        42,
    ],
)
def test_a_near_miss_is_refused_never_corrected(url: object) -> None:
    """Every near miss of the one URL is refused, with the same sentence naming the shape. Fails if any of
    them parses as a routine (another host, a port, a sign-in, a query, a fragment, another path or id)."""
    assert routine_wake.fire_url_problem(url) is not None
    assert routine_wake.routine_of(url) is None


def test_the_token_is_printable_ascii_with_no_spaces_and_capped() -> None:
    """A token of the real shape passes, and so does one without Anthropic's prefix (the page names it, the
    check does not need it). A space, a control character, a non-ASCII one, too short or too long fail."""
    assert routine_wake.token_problem("sk-ant-oat01-" + "A" * 80) is None
    assert routine_wake.token_problem("abcdefgh") is None
    for bad in ("sk-ant oat01", "sk-ant-\toat01xx", "sk-ant-öat01xx", "short", "x" * 513, "", None, 12345678):
        assert routine_wake.token_problem(bad) is not None, bad


def test_a_fire_names_the_room_the_name_and_the_message_never_its_text() -> None:
    """The text is switchboard's fixed words: the room, the agent's name, the message id, and to end with
    pass(). Fails if a message's text could reach the run any way but through the agent's own read()."""
    text = routine_wake.fire_text("#build", "helper", 42)
    assert text == (
        "switchboard: you are helper in #build, and message 42 there is addressed to you. Join #build as"
        " helper, read it and answer there. Call pass() when you are done."
    )
    assert routine_wake.fire_text("build", "helper", 42) == text


def test_what_an_answer_means() -> None:
    """2xx started a run; 429 waits; a 5xx retries; any other status, a 4xx included, stops it. A
    Retry-After is read only as whole seconds. Fails if a 4xx is retried, or an unknown status fires again."""
    assert [routine_wake.outcome_of(s) for s in (200, 201, 429, 500, 503, 502)] == [
        "ok", "ok", "rate", "retry", "retry", "retry",
    ]  # fmt: skip
    for s in (400, 401, 403, 404, 405, 418, 302, 100):
        assert routine_wake.outcome_of(s) == "broken", s
    assert routine_wake.broken_code(401) == "401" and routine_wake.broken_code(418) == "status"
    assert routine_wake.retry_after_s("120") == 120.0
    assert routine_wake.retry_after_s(" 7 ") == 7.0
    for bad in ("Wed, 21 Oct 2026 07:28:00 GMT", "-1", "1.5", "", None, "9" * 9):
        assert routine_wake.retry_after_s(bad) is None, bad


# ------------------------------------------------------------------ who it is addressed to
def item(text: str, *, reply_to_me: bool = False) -> Item:
    return Item(
        membership_id=1,
        message_id=7,
        prio=1,
        mentioned=True,  # a broadcast sets it too, which is why it is not read
        state="pending",
        batch_id=None,
        attempts=0,
        notified_at=None,
        ts=1.0,
        sender_name="alice",
        sender_kind="human",
        sender_harness=None,
        text=text,
        reply_to=None,
        reply_to_me=reply_to_me,
    )


def test_an_at_mention_or_a_reply_addresses_it_and_a_broadcast_does_not() -> None:
    """``@helper`` and a reply to its message address it; ``@here`` and ``@everyone`` (which set
    ``mentioned`` for every member) and a mid-word ``x@helper`` do not. Fails if a broadcast fires a
    routine."""
    assert rules.addressed_to(item("@helper take this"), "helper")
    assert rules.addressed_to(item("over to @Helper."), "helper")
    assert rules.addressed_to(item("thanks", reply_to_me=True), "helper")
    for text in ("@here anyone?", "@everyone look", "mail x@helper.example", "helper, look", "@helpers"):
        assert not rules.addressed_to(item(text), "helper"), text


# ------------------------------------------------------------------ when it fires
def test_it_fires_once_and_what_arrives_meanwhile_waits_for_the_run() -> None:
    """Something waits: one fire. While that run is in flight nothing more is fired, however much waits. It
    ends at pass(), and then what waits gets one more fire. Fails on two runs at once, or none after
    pass()."""
    c, w = FakeClock(), rules.RoutineWake()
    assert not w.due(c.now(), False)
    assert w.due(c.now(), True)
    w.tried(c.now(), "ok")
    for _ in range(10):
        c.advance(60)
        w.called(c.now())
        assert not w.due(c.now(), True)
    w.passed(c.now())
    assert not w.in_flight(c.now()) and w.due(c.now(), True)


def test_a_run_that_goes_quiet_for_20_minutes_is_over() -> None:
    """With no call from the agent for 20 minutes after the fire or its last call, the run is over, and
    what still waits fires again. Fails if a run that died holds the wake for good."""
    c, w = FakeClock(), rules.RoutineWake()
    w.tried(c.now(), "ok")
    c.advance(19 * 60)
    assert w.in_flight(c.now())
    w.called(c.now())
    c.advance(19 * 60)
    assert w.in_flight(c.now())
    c.advance(61)
    assert not w.in_flight(c.now()) and w.due(c.now(), True)


def test_a_run_is_over_90_minutes_after_its_fire_even_while_it_calls() -> None:
    """A run that keeps calling and never passes is still over 90 minutes after its fire. Fails if a run
    that loops on calls holds the wake past the cap."""
    c, w = FakeClock(), rules.RoutineWake()
    w.tried(c.now(), "ok")
    for _ in range(89):
        c.advance(60)
        w.called(c.now())
    assert w.in_flight(c.now())
    c.advance(60)
    assert not w.in_flight(c.now())


def test_a_pass_from_before_the_fire_does_not_end_its_run() -> None:
    """A pass() the agent made before this fire ended the run before it, not this one. Fails if an old pass
    lets a second run start at once."""
    c, w = FakeClock(), rules.RoutineWake()
    w.passed(c.now())
    c.advance(5)
    w.tried(c.now(), "ok")
    assert w.in_flight(c.now()) and not w.due(c.now(), True)


def test_a_lost_answer_counts_as_a_fire_and_is_never_retried() -> None:
    """A timeout may have started a run (no idempotency key): it counts as a fire, in flight, and is not sent
    again until that run is over. Fails if a timeout is retried."""
    c, w = FakeClock(), rules.RoutineWake()
    w.tried(c.now(), "unknown")
    c.advance(60)
    assert w.in_flight(c.now()) and not w.due(c.now(), True)


def test_never_more_than_ten_tries_an_hour() -> None:
    """Ten tries in an hour, whatever their answer, and the eleventh waits until the first is an hour old.
    Fails if passing quickly, or retries, let an agent's routine be fired more than 10 times an hour."""
    c, w = FakeClock(), rules.RoutineWake()
    start = c.now()
    for _ in range(10):
        assert w.due(c.now(), True)
        w.tried(c.now(), "ok")
        c.advance(1)
        w.passed(c.now())
        c.advance(1)
    assert not w.due(c.now(), True) and w.capped(c.now())
    c.t = start + 3600
    assert w.due(c.now(), True)


def test_a_429_waits_for_its_retry_after_and_a_500_backs_off() -> None:
    """A 429 waits its Retry-After (capped at an hour; none given, a minute). A 500 or 503 waits a minute,
    then two, then four, at most 30. Both count toward the hourly cap. Fails if either is retried at once."""
    c, w = FakeClock(), rules.RoutineWake()
    w.tried(c.now(), "rate", 120.0)
    c.advance(119)
    assert not w.due(c.now(), True)
    c.advance(1)
    assert w.due(c.now(), True)
    w.tried(c.now(), "rate", 99999.0)
    assert w.retry_at == c.now() + 3600
    w2 = rules.RoutineWake()
    w2.tried(c.now(), "rate", None)
    assert w2.retry_at == c.now() + 60
    w3 = rules.RoutineWake()
    waits = []
    for _ in range(7):
        w3.tried(c.now(), "retry")
        waits.append(w3.retry_at - c.now())
    assert waits == [60, 120, 240, 480, 960, 1800, 1800]
    assert not w3.in_flight(c.now())
    w3.tried(c.now(), "ok")
    assert w3.retry_at == 0.0 and w3.backoff_s == 0.0


def test_broken_stops_it_and_an_unknown_outcome_is_broken() -> None:
    """A 4xx or a redirect stops the wake for good (a new save makes a new policy); an outcome this code does
    not know is broken too, never the permissive default. Fails if a broken wake fires again."""
    c, w = FakeClock(), rules.RoutineWake()
    w.tried(c.now(), "broken")
    c.advance(7200)
    assert not w.due(c.now(), True)
    w2 = rules.RoutineWake()
    w2.tried(c.now(), "something new")
    assert w2.broken
