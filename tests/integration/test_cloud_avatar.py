"""A cloud agent's avatar (#1072, #1256, DESIGN.md §29.11, §49.16): an agent on a cloud token that Claude's or
ChatGPT's connector signed in to (``signed_in_from`` is ``claude.ai`` or ``chatgpt.com``, from the admin's
exact list) shows the Claude or the OpenAI avatar, in the member list, on its messages and in the Inspector.
It is only a picture: the harness stays ``cloud``. A token made in Settings, or signed in from another host,
keeps the cloud tile, and nothing an agent sends (its client name, its join) picks its avatar.
"""

from __future__ import annotations

import threading
from typing import Any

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


def test_a_cloud_token_signed_in_from_chatgpt_shows_the_openai_avatar(
    build: InProcBroker, web: httpx.Client
) -> None:
    """Members, messages, the Inspector's detail, Home, Usage and search all say ``codex`` (the slot that
    holds the OpenAI icon) for an agent on a token ChatGPT's connector signed in to, and its harness stays
    ``cloud``. Fails without chatgpt.com in the table, when ChatGPT had the plain cloud tile (#1256)."""
    post(build, signin_token(build, "chatgpt", "chatgpt.com"), "gpt-1")
    assert avatars(web) == {"gpt-1": ("cloud", "codex")}
    detail = web.get("/api/rooms/build/members/gpt-1").json()["member"]
    assert detail["harness"] == "cloud" and detail["tier"] == "cloud" and detail["avatar"] == "codex"
    home = web.get("/api/home").json()
    rows = [
        *(a for a in home["agents"] if a["name"] == "gpt-1"),
        *(c for c in home["done"] if c["kind"] == "turn" and c["who"] == "gpt-1"),
        *(a for a in web.get("/api/usage").json()["agents"] if a["name"] == "gpt-1"),
        *web.get("/api/search", params={"q": "hello"}).json()["hits"],
    ]
    assert len(rows) == 4 and all((r["avatar"], r["harness"]) == ("codex", "cloud") for r in rows), rows


def test_every_other_cloud_token_keeps_the_cloud_tile(build: InProcBroker, web: httpx.Client) -> None:
    """A token made in Settings, and one signed in from another allowed host (or claude.ai's port, or a host
    that merely ends in it or in chatgpt.com), has no avatar of its own.
    Fails if the table matches by anything but the host."""
    post(build, typed_token(build, "typed"), "typed-1")
    for i, host in enumerate(("chat.example.com", "claude.ai:8443", "notclaude.ai", "notchatgpt.com")):
        post(build, signin_token(build, f"other-{i}", host), f"other-{i}")
    got = avatars(web)
    assert set(got) == {"typed-1", "other-0", "other-1", "other-2", "other-3"}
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


def test_the_avatar_table_holds_only_the_exact_hosts() -> None:
    """The table is one small pure map from a host to an avatar slot: these two hosts, nothing like them."""
    assert cloud_agents.AVATAR_BY_HOST == {"claude.ai": "claude", "chatgpt.com": "codex"}
    assert cloud_agents.avatar_for(None) is None
    near = ("claude.com", "Claude.ai", "claude.ai:8443", "x.claude.ai", "chatgpt.com:8443", "x.chatgpt.com")
    for host in (*near, ""):
        assert cloud_agents.avatar_for(host) is None, host


# ---- the pages that list agents outside a room (#1072): Home, Usage and search
def two_agents(build: InProcBroker) -> None:
    """``claude-1`` on a token Claude's connector signed in to, ``typed-1`` on one made in Settings."""
    post(build, signin_token(build, "claude-chat", "claude.ai"), "claude-1")
    post(build, typed_token(build, "typed"), "typed-1")


def test_home_shows_the_claude_avatar_on_a_cloud_agents_cards_and_rows(
    build: InProcBroker, web: httpx.Client
) -> None:
    """Home's finished-turn cards and its agent rows say ``avatar: claude`` for the Claude cloud agent and
    carry no key at all for the one made in Settings, whose harness stays ``cloud``. Fails if Home still sends
    only the harness (the page then draws the cloud tile), or if the helper key leaks into the frame."""
    two_agents(build)
    page = web.get("/api/home").json()
    turns = {c["who"]: c for c in page["done"] if c["kind"] == "turn"}
    assert set(turns) == {"claude-1", "typed-1"}
    assert turns["claude-1"]["avatar"] == "claude" and turns["claude-1"]["harness"] == "cloud"
    assert "avatar" not in turns["typed-1"]
    rows = {a["name"]: a for a in page["agents"]}
    assert rows["claude-1"]["avatar"] == "claude" and rows["claude-1"]["harness"] == "cloud"
    assert "avatar" not in rows["typed-1"]
    for c in [*page["done"], *page["agents"], *page["live"]]:
        assert "_membership" not in c


def test_the_usage_page_shows_the_claude_avatar_on_a_cloud_agents_row(
    build: InProcBroker, web: httpx.Client
) -> None:
    """The usage page's agent rows (posts in the window) carry ``avatar`` for the Claude cloud agent only.
    Fails if the rows keep the harness alone."""
    two_agents(build)
    rows = {a["name"]: a for a in web.get("/api/usage").json()["agents"]}
    assert rows["claude-1"]["avatar"] == "claude" and rows["claude-1"]["harness"] == "cloud"
    assert "avatar" not in rows["typed-1"]


def test_a_search_hit_of_a_claude_cloud_agent_carries_the_avatar(
    build: InProcBroker, web: httpx.Client
) -> None:
    """A hit on an agent's line has ``avatar`` for the Claude cloud agent and no key for the other. Fails
    if search sends only the harness."""
    two_agents(build)
    hits = {h["from"]: h for h in web.get("/api/search", params={"q": "hello"}).json()["hits"]}
    assert hits["claude-1"]["avatar"] == "claude" and hits["claude-1"]["harness"] == "cloud"
    assert "avatar" not in hits["typed-1"]


def test_the_tokens_of_many_agents_are_looked_up_in_one_query(build: InProcBroker) -> None:
    """``cloud_signed_in_from`` reads every token with one ``IN`` query, not one query per token.

    Only the call's own statements are counted: the recorder goes in and comes out on the loop, around the
    call, and keeps only the loop thread's statements. Patched from the test's thread, it also counted what
    the broker ran while the call waited its turn on the loop (the three posts' own follow-up work, slower
    on Postgres), and saw 5 where the call made 1."""
    for i in range(3):
        post(build, signin_token(build, f"claude-chat-{i}", "claude.ai"), f"claude-{i}")
    store = build.state.store
    ids = [m.membership_id for m in store.members(store.get_room("#build").id)]
    seen: list[str] = []
    original = store.sql.all

    def counted() -> dict[int, str]:
        me = threading.get_ident()

        def recording(stmt: Any, *a: Any, **k: Any) -> Any:
            if threading.get_ident() == me:
                seen.append(str(stmt))
            return original(stmt, *a, **k)

        store.sql.all = recording  # type: ignore[method-assign]
        try:
            return store.cloud_signed_in_from(ids)
        finally:
            store.sql.all = original  # type: ignore[method-assign]

    got = build.on_loop(counted)
    assert sorted(got.values()) == ["claude.ai"] * 3
    assert sum("FROM agent_tokens" in s for s in seen) == 1


# ---- a connector agent that is Claude Code (#1083)
def one_member(web: httpx.Client, name: str) -> dict[str, Any]:
    return next(m for m in web.get("/api/rooms/build/members").json()["members"] if m["name"] == name)


def test_a_cloud_connection_whose_client_is_claude_code_shows_as_claude_code(
    build: InProcBroker, web: httpx.Client
) -> None:
    """A cloud token's connection whose clientInfo name is Claude Code's (``agent_http.CLIENTS``) says
    ``shown_as: claude`` and the client it reported; one with any other name does not. The tier, the harness
    and the avatar do not move: it is still a cloud agent, pull only. Fails if the name is not carried to
    Members, if any other name shows as Claude Code, or if the claim changes the harness or the tier."""
    token = typed_token(build, "typed")
    post(build, token, "cc-1", client="claude-code")
    post(build, typed_token(build, "typed-2"), "other-1", client="Cursor-lookalike")
    cc, other = one_member(web, "cc-1"), one_member(web, "other-1")
    assert cc["shown_as"] == "claude" and other["shown_as"] is None
    # the client it reported goes to the Inspector's detail, never into the broadcast members list
    client_keys = {"client_name", "client_version"}
    assert not client_keys & set(cc) and not client_keys & set(other)
    # and the tile stays #1072's: a token made in Settings keeps the cloud tile whatever its client says
    assert cc["harness"] == "cloud" and cc["tier"] == "cloud" and cc.get("avatar") is None
    detail = web.get("/api/rooms/build/members/cc-1").json()["member"]
    got = (detail["client_name"], detail["client_version"], detail["shown_as"])
    assert got == ("claude-code", "1.0", "claude")
    other_detail = web.get("/api/rooms/build/members/other-1").json()["member"]
    assert other_detail["client_name"] == "Cursor-lookalike"


def test_a_client_name_is_cut_and_never_makes_a_cloud_agent_more_than_one(
    build: InProcBroker, web: httpx.Client
) -> None:
    """The name a cloud client reports is a claim cut to 80 characters (``client_info``), and a long name that
    starts with Claude Code's still isn't Claude Code's. Fails if the cut is missing or a prefix matches."""
    post(build, typed_token(build, "typed"), "long-1", client="claude-code" + "x" * 200)
    m = one_member(web, "long-1")
    detail = web.get("/api/rooms/build/members/long-1").json()["member"]
    assert len(detail["client_name"]) == 80 and m["shown_as"] is None and m["tier"] == "cloud"


def test_who_text_says_unread_for_a_cloud_agent_not_a_poke(build: InProcBroker, web: httpx.Client) -> None:
    """``/who`` shows what waits for a pull-only cloud agent as "N unread: it reads when you ask it to", never
    "parked — needs a poke" (#1083). Fails if the poke flag or the old "queued" count comes back."""
    chat = Cloud(build, typed_token(build, "typed"), client="example-chat-connector").start()
    try:
        assert chat.call("join", room="#build", screen_name="helper")["ok"] is True
        build.call("human.say", {"room": "#build", "text": "@helper take the parser?"})
    finally:
        chat.close()

    def who() -> str:
        svc = build.state.service
        return svc.who_text(svc.room("#build"))

    text = build.on_loop(who)
    assert "1 unread: it reads when you ask it to" in text, text
    assert "poke" not in text and "parked" not in text and "queued" not in text
