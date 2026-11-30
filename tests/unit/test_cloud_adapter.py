"""A cloud agent's adapter and switches, called directly (DESIGN.md §49.16, #1054): pull only, its session its
token, and every switch off unless it says exactly yes."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest

from switchboard.adapters import adapter_for, build_adapters, cloud
from switchboard.adapters.cloud import CloudAdapter
from switchboard.broker import cloud_agents
from switchboard.config import Config
from switchboard.models import AgentTokenRow, HookEvent, Participant, Release, Room

CFG = Config(human_name="alice")
WAKE = Release(items=(), kind="wake", counted=True, reason="human")
PRIO = Release(items=(), kind="priority", counted=False, reason="human")
SINK = SimpleNamespace(path="wait", id=41)


def part() -> Participant:
    base: dict[str, Any] = {f.name: None for f in dataclasses.fields(Participant)}
    base.update(
        id=7,
        harness="cloud",
        session_key="cloud@phone-chat:token-3",
        host="phone-chat",
        status="idle",
        approval_mode="unknown",
        boundary_seq=0,
        gen_tainted=False,
        rearms_in_gen=0,
        created_at=1.0,
    )
    return Participant(**base)


def test_a_cloud_agent_is_served_by_its_own_adapter() -> None:
    """``cloud`` sessions get the cloud adapter, not the ``unknown`` one. Fails if a cloud agent were routed
    by another harness's rules."""
    adapters = build_adapters(CFG)
    assert isinstance(adapter_for(adapters, "cloud"), CloudAdapter)


def test_nothing_wakes_it_it_hears_only_what_it_asks_for() -> None:
    """A priority item waits for its next call; anything else goes nowhere, saying why, and a batch (there
    is no sink) is never routed to. Fails if a cloud agent had any route but the ones it asked for."""
    a = CloudAdapter(CFG)
    p = part()
    assert a.route(p, WAKE, SINK, 0.0).kind == "none"  # a batch is never routed to a wait
    assert a.route(p, PRIO, None, 0.0).kind == "pull"
    idle = a.route(p, WAKE, None, 0.0)
    assert idle.kind == "none" and "pull only" in (idle.reason or "")
    assert a.tier(p) == ("cloud", "pull only")
    # no hook is ever answered with anything, and no Stop parks or re-arms
    stop = HookEvent(harness="cloud", event="Stop", t=0.0)
    assert a.context_events(p) == frozenset() and a.park_s(p, stop) is None and a.rearm_caps() == (0, 0)
    assert not a.reports_session_id and not a.reports_approval_mode
    assert a.pull_ack(p, "immediate") == "next_call"  # a client's ask changes nothing


def test_it_has_no_wait_cap_and_its_guidance_says_read() -> None:
    """There is no cloud ``WAIT_CAP_S``, and the join text tells it to read, not wait. Fails if the cap came
    back or the guidance sent a chat to a tool it isn't offered (#1061)."""
    assert not hasattr(cloud_agents, "WAIT_CAP_S")
    text = CloudAdapter(CFG).join_guidance(part(), "#build")
    assert 'read("#build")' in text and "wait(" not in text


def test_its_session_is_its_token_and_its_name_and_nothing_else() -> None:
    """The session key is made only from ``token-<id>:<name>`` (#1064), the name a screen name: the token
    alone, a thread id, an MCP session id, a name that isn't one or no id at all is refused. Fails if a cloud
    agent's identity could come from anything else its client sends, or one token could be only one agent."""
    a = CloudAdapter(CFG)
    assert a.session_key("phone-chat", "token-3:builder") == "cloud@phone-chat:token-3:builder"
    assert cloud.thread(3, "chat") == "token-3:chat"
    assert cloud.token_prefix("phone-chat", 3) == "cloud@phone-chat:token-3:"
    assert cloud.name_of("cloud@phone-chat:token-3:builder") == "builder"
    assert cloud.name_of("cloud@phone-chat:token-3") is None
    bad_names = ("token-3", "token-3:", "token-3:Builder", "token-3:1x", "token-3:a b", "token-3:" + "a" * 25)
    uuid = "00000000-0000-4000-8000-0000000000a1"
    for bad in (None, "", "token-0:x", "token-x:x", uuid, "s-1", *bad_names):
        with pytest.raises(ValueError):
            a.session_key("phone-chat", bad)
    for name in ("", "Builder", "a:b", "a" * 25):
        with pytest.raises(ValueError):
            cloud.thread(3, name)


class Settings:
    def __init__(self, value: str | None) -> None:
        self.value = value

    def setting_get(self, key: str) -> str | None:
        assert key == cloud_agents.KEY
        return self.value


def room(flag: Any) -> Room:
    return Room(
        id=1,
        name="#build",
        created_at=1.0,
        created_by="alice",
        paused=False,
        paused_reason=None,
        budget_per_hour=0,
        budget_remaining=0,
        budget_window_start=0.0,
        budget_notice_window=None,
        hop_count=0,
        hop_limit=0,
        last_msg_at=None,
        cloud_agents=flag,
    )


@pytest.mark.parametrize("value", [None, "", "off", "1", "true", "ON", " on", "on ", "yes"])
def test_the_admin_switch_is_off_unless_it_says_exactly_on(value: str | None) -> None:
    """Fails if a missing or unknown value turned cloud agents on (an unrecognized value fails closed)."""
    assert not cloud_agents.enabled(Settings(value))
    assert not cloud_agents.room_open(Settings(value), room(True))


def test_a_room_is_open_only_with_both_switches_on() -> None:
    """Fails if a room's own yes let a cloud agent in while the admin's is off, or anything but a real True
    counted as the room's yes."""
    assert cloud_agents.room_open(Settings("on"), room(True))
    for flag in (False, 1, "1", None):
        assert not cloud_agents.room_open(Settings("on"), room(flag))


def test_only_a_stored_one_makes_a_cloud_token() -> None:
    """Fails if a token row with anything but 1 in ``cloud`` read as a cloud agent's."""
    base = dict(id=1, person_id=None, device="d", token_hash="0" * 64, created_at=1.0, last_used_at=None)
    assert AgentTokenRow(**base, revoked_at=None, cloud=1).is_cloud
    for v in (0, 2, -1):
        assert not AgentTokenRow(**base, revoked_at=None, cloud=v).is_cloud


def test_what_waits_for_a_cloud_agent_is_unread_never_a_fault() -> None:
    """Members, /who and ``switchboard who`` say a cloud agent's waiting messages as a neutral count (§8.5,
    §49.16): pull only, a routine that wakes it, and the one warning, a routine wake that stopped. Nothing
    waiting says nothing. Fails if a count is worded as a poke, or the stopped wake reads as a working one."""
    line = cloud_agents.unread_line
    assert line(0, None) is None and line(0, {"broken": None}) is None
    assert line(3, None) == "3 unread: it reads when you ask it to"
    assert line(1, {"broken": None}) == "1 unread: its routine wakes it"
    assert line(2, {"broken": "the routine was removed"}) == "2 unread: its routine wake stopped"
    for r in (None, {"broken": None}, {"broken": "x"}):
        assert "poke" not in (line(1, r) or "")
