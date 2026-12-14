"""A verified member sets one status line for its session in every joined room (#292)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from conftest import InProcBroker
from fakes.fake_agent import FakeAgent

from switchboard.config import Config


@pytest.fixture
def broker(tmp_home: Path):
    b = InProcBroker(tmp_home, Config(human_name="alice")).start()
    web = b.web_client()
    for room in ("#build", "#docs"):
        assert web.post("/api/rooms", json={"name": room}, headers=b.write_headers()).status_code == 200
    b.web = web
    yield b
    web.close()
    b.stop()


def member(b: InProcBroker, room: str) -> dict[str, Any]:
    return b.web.get(f"/api/rooms/{room}/members").json()["members"][0]  # type: ignore[attr-defined]


async def test_status_is_a_bounded_note_across_a_sessions_rooms(broker: InProcBroker) -> None:
    async with FakeAgent(broker.home, "status-session") as agent:
        await agent.join("#build", "worker")
        await agent.join("#docs", "writer")
        before = broker.web.get("/api/rooms/build/messages").json()["messages"]  # type: ignore[attr-defined]
        result = await agent.call("status", text="  CI 31/39\n green  ")
        # the line break stays (#1168); leading spaces stay, trailing ones go
        assert result["status_line"] == "  CI 31/39\n green"
        for room in ("build", "docs"):
            row = member(broker, room)
            assert row["status_line"] == "  CI 31/39\n green"
            assert row["status_line_at"] is not None
            assert row["status_line_stale"] is False
            assert 0 < row["status_line_remaining_s"] <= 1800
        assert broker.web.get("/api/rooms/build/messages").json()["messages"] == before  # type: ignore[attr-defined]
        long = await agent.call("status", text="x" * 900)
        assert long["status_line"] == "x" * 600
        assert member(broker, "docs")["status_line"] == "x" * 600
        cleared = await agent.call("status", text="")
        assert cleared["status_line"] is None
        assert member(broker, "build")["status_line"] is None
        assert member(broker, "docs")["status_line"] is None


def test_status_text_that_isnt_a_string_is_a_bad_request(broker: InProcBroker) -> None:
    """The service checks the text itself (the MCP tool's schema is the client's): a number or a
    list is refused as ``bad_request``. The code and the message were once passed the wrong way
    round, so the error's code was the sentence."""
    from switchboard.broker.agent_http import HttpConn
    from switchboard.broker.agents import AgentConn
    from switchboard.broker.service import ServiceError

    conn = HttpConn(1, "", AgentConn("test", "", test_session="status-raw"))
    agents = broker.state.agents
    broker.on_loop(agents.join, conn, {"room": "#build", "screen_name": "worker"})
    mid = broker.on_loop(
        lambda: broker.state.store.find_member(broker.state.store.get_room("#build").id, "worker")
    )
    for bad in (7, ["CI green"], None):
        with pytest.raises(ServiceError) as ei:
            broker.on_loop(agents.status, conn, {"cred": f"m:{mid.membership_id}", "text": bad})
        assert ei.value.code == "bad_request" and "status text" in str(ei.value), bad
    assert member(broker, "build")["status_line"] is None


async def test_status_note_keeps_lines_squeezes_blanks_and_caps_lines_and_length(
    broker: InProcBroker,
) -> None:
    """A status is a short Markdown note (#1168): its lines are kept (CRLF too), trailing space goes,
    blank lines at the ends go and a run of them is one, leading spaces stay for nested lists, at most 12
    lines, then 600 characters; empty clears it. Fails on the old one-line, 160-character status."""
    async with FakeAgent(broker.home, "note-session") as agent:
        await agent.join("#build", "worker")
        text = "\r\n\r\n  \nDoing **it**   \n\n\n\n- one\n  - nested  \n\n  "
        result = await agent.call("status", text=text)
        assert result["status_line"] == "Doing **it**\n\n- one\n  - nested"
        assert member(broker, "build")["status_line"] == "Doing **it**\n\n- one\n  - nested"
        many = await agent.call("status", text="\n".join(f"line {i}" for i in range(30)))
        assert many["status_line"].split("\n") == [f"line {i}" for i in range(12)]
        wide = await agent.call("status", text="\n".join("y" * 100 for _ in range(10)))
        assert len(wide["status_line"]) == 600 and wide["status_line"].count("\n") == 5
        assert (await agent.call("status", text=" \n \n"))["status_line"] is None
        assert member(broker, "build")["status_line"] is None
