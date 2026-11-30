"""A Claude cloud agent's avatar (#1072, DESIGN.md §29.11, §49.16): an agent on a cloud token that Claude's
connector signed in to (``signed_in_from`` is ``claude.ai``, from the admin's exact list) shows the Claude
avatar, in the member list, on its messages and in the Inspector. It is only a picture: the harness stays
``cloud``. A token made in Settings, or signed in from another host, keeps the cloud tile, and nothing an
agent sends (its client name, its join) picks its avatar.
"""

from __future__ import annotations

import httpx
import pytest
from conftest import InProcBroker
from test_cloud_agents import Cloud, admin_switch, room_switch

from switchboard.broker import agent_tokens, cloud_agents


@pytest.fixture
def build(broker: InProcBroker, web: httpx.Client) -> InProcBroker:
    broker.call("room.create", {"name": "#build"})
    admin_switch(broker, True)
    assert room_switch(web, broker, "#build", True)["status"] == 200
    return broker


def signin_token(b: InProcBroker, device: str, host: str) -> str:
    return b.on_loop(
        lambda: agent_tokens.make_signin(b.state, None, device, "alice", "Claude", signed_in_from=host)
    )["token"]


def typed_token(b: InProcBroker, device: str) -> str:
    return b.on_loop(lambda: agent_tokens.make(b.state, None, device, "alice", cloud=True))["token"]


def post(b: InProcBroker, token: str, name: str, *, client: str = "example-chat-connector") -> None:
    chat = Cloud(b, token, client=client).start()
    try:
        assert chat.call("join", room="#build", screen_name=name)["ok"] is True
        assert chat.call("say", room="#build", text=f"hello from {name}")["ok"] is True
    finally:
        chat.close()


def avatars(web: httpx.Client) -> dict[str, tuple[str, str | None]]:
    """name -> (harness, avatar) from the members, and the same pair of each agent's message."""
    out = {
        m["name"]: (m["harness"], m.get("avatar"))
        for m in web.get("/api/rooms/build/members").json()["members"]
    }
    for m in web.get("/api/rooms/build/messages").json()["messages"]:
        if m["sender_kind"] == "agent":
            assert (m["harness"], m.get("avatar")) == out[m["from"]], m
    return out


def test_a_cloud_token_signed_in_from_claude_ai_shows_the_claude_avatar(
    build: InProcBroker, web: httpx.Client
) -> None:
    """Members and messages of an agent on a token Claude's connector signed in to say ``claude``, and the
    harness stays ``cloud``. Fails if the avatar isn't sent, or if it replaces the harness (the tier, the wake
    and every rule about cloud agents read the harness)."""
    post(build, signin_token(build, "claude-chat", "claude.ai"), "claude-1")
    assert avatars(web) == {"claude-1": ("cloud", "claude")}
    detail = web.get("/api/rooms/build/members/claude-1").json()["member"]
    assert detail["harness"] == "cloud" and detail["tier"] == "cloud" and detail["avatar"] == "claude"


def test_every_other_cloud_token_keeps_the_cloud_tile(build: InProcBroker, web: httpx.Client) -> None:
    """A token made in Settings, and one signed in from another allowed host (or claude.ai's port, or a host
    that merely ends in it), has no avatar of its own. Fails if the table matches by anything but the host."""
    post(build, typed_token(build, "typed"), "typed-1")
    for i, host in enumerate(("chat.example.com", "claude.ai:8443", "notclaude.ai")):
        post(build, signin_token(build, f"other-{i}", host), f"other-{i}")
    got = avatars(web)
    assert set(got) == {"typed-1", "other-0", "other-1", "other-2"}
    assert all(v == ("cloud", None) for v in got.values()), got


def test_nothing_an_agent_sends_picks_its_avatar(build: InProcBroker, web: httpx.Client) -> None:
    """A typed token whose client calls itself Claude, joins as ``claude`` and says so in its
    user agent, is still the cloud tile. Fails if the client name, the screen name or a header
    reaches the avatar."""
    token = typed_token(build, "typed")
    chat = Cloud(build, token, client="Claude").start()
    try:
        chat.c.headers["user-agent"] = "claude.ai"
        assert chat.call("join", room="#build", screen_name="claude")["ok"] is True
        chat.result(
            "say", room="#build", text="not sent", avatar="claude", harness="claude"
        )  # no such argument
        assert chat.call("say", room="#build", text="I am Claude")["ok"] is True
    finally:
        chat.close()
    assert avatars(web) == {"claude": ("cloud", None)}


def test_the_avatar_table_is_claude_ais_only() -> None:
    """The table is one small pure map from a host to an avatar slot: claude.ai, and nothing else."""
    assert cloud_agents.avatar_for("claude.ai") == "claude"
    assert cloud_agents.avatar_for(None) is None
    for host in ("claude.com", "Claude.ai", "claude.ai:8443", "x.claude.ai", ""):
        assert cloud_agents.avatar_for(host) is None, host
