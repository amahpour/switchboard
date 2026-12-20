"""/remove on a connected agent (#1181, DESIGN.md §28, §49.14): it leaves that room only, what waited for it
is withdrawn, its open wait ends, its claims in the room go, a line says who did it, and the same session
may join again. /kick is not a command any more. Marker: every run."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from conftest import InProcBroker
from fakes.fake_agent import FakeAgent
from pg_suite import raw_db

from switchboard.config import Config

FAST = Config(human_name="alice").with_delivery(quiet_s=0.0, max_hold_s=0.0)
pytestmark = pytest.mark.asyncio


@pytest.fixture
def broker(tmp_home: Path):
    b = InProcBroker(tmp_home, FAST).start()
    web = b.web_client()
    for name in ("#build", "#other"):
        assert web.post("/api/rooms", json={"name": name}, headers=b.write_headers()).status_code == 200
    b.web = web
    yield b
    web.close()
    b.stop()


def command(b: InProcBroker, text: str, slug: str = "build") -> Any:
    return b.web.post(f"/api/rooms/{slug}/command", json={"text": text}, headers=b.write_headers())


async def until(pred: Any, timeout: float = 5.0, what: str = "condition") -> None:
    """Poll ``pred`` on the test's loop until it holds: a wait opens on the broker's loop, with no event
    the test can await."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not pred():
        assert loop.time() < end, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)


def rows(b: InProcBroker, sql: str) -> list[Any]:
    con = raw_db(b.paths.db, readonly=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


async def test_remove_takes_a_connected_agent_out_of_one_room_and_it_may_join_again(
    broker: InProcBroker,
) -> None:
    """/remove ends the membership in that room only (reason ``removed``, ``kicked`` never set), withdraws
    its open deliveries, ends its open wait, releases its claim there, posts who removed it, and the same
    session joins again. Fails if the removal bars the session (the old kick), leaves the wait open or the
    claim held, touches the other room, or is silent about who did it."""
    async with FakeAgent(broker.home, "r1") as a:
        assert (await a.join("#build", "tester"))["ok"]
        assert (await a.join("#other", "tester"))["ok"]
        store = broker.state.store
        build = store.get_room("#build")
        mid = store.active_membership_by_name(build.id, "tester").id
        store.move_claim(build.id, mid, "deploy", 3600.0)
        t = a.wait_task("#build", 20)
        await until(
            lambda: broker.on_loop(lambda: len(broker.state.engine.sinks.open_sinks())) == 1, what="the wait"
        )
        r = command(broker, "/remove tester")
        assert r.status_code == 200 and "removed tester" in r.json()["text"], r.text
        assert (await asyncio.wait_for(t, 5))["status"] == "removed"
        [m] = rows(broker, f"SELECT left_reason, kicked FROM memberships WHERE id={mid}")
        assert tuple(m) == ("removed", 0)
        assert rows(broker, f"SELECT COUNT(*) FROM claims WHERE membership_id={mid}")[0][0] == 0
        assert not rows(
            broker, f"SELECT 1 FROM deliveries WHERE membership_id={mid} AND state IN ('pending','offered')"
        )
        texts = [x.text for x in store.history(build.id)]
        assert "was removed by alice" in texts
        assert (await a.read("#build"))["ok"] is False  # out of #build
        assert (await a.read("#other"))["ok"] is True  # still in #other
        assert (await a.join("#build", "tester"))["ok"]  # nothing bars it


async def test_kick_is_not_a_command_and_a_removal_needs_a_member(broker: InProcBroker) -> None:
    """/kick answers as any unknown command does, for a member that is there; /remove of nobody is a 404.
    Fails if /kick still removes the agent."""
    async with FakeAgent(broker.home, "r2") as a:
        assert (await a.join("#build", "tester"))["ok"]
        kick = command(broker, "/kick tester")
        nope = command(broker, "/nope tester")
        assert kick.status_code == nope.status_code == 400
        assert kick.text == nope.text.replace("nope", "kick")
        assert (await a.read("#build"))["ok"] is True
        assert command(broker, "/remove nobody").status_code == 404
