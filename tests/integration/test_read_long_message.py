"""An agent can read any message whole with the call its cut note names (#1016).

A message of 1,501 to 4,000 characters is cut in what an agent is pushed (a join's catch-up, a
batch). The note on the cut says ``read("#room", before=<id+1>, limit=1)``; that call must return
the message whole, for the sender's agent or anyone's, addressed or not. A page of several keeps
the cut, so ``read()`` stays small. These fail if the note still says ``read() shows full`` (a
call that cuts the same way) or if a read of one message is cut at 1,500.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import InProcBroker
from fakes.fake_agent import FakeAgent

from switchboard import envelope
from switchboard.config import Config

FAST = Config(human_name="alice").with_delivery(quiet_s=0.0, max_hold_s=0.0)
CALL_RE = re.compile(r'read\("(#[a-z]+)", before=(\d+), limit=1\)')


def long_text(tag: str, n: int = 3900) -> str:
    """``n`` characters that are the same nowhere twice in a row, so a cut anywhere shows."""
    body = "".join(f"{tag}{i:04d} " for i in range(n))
    return body[:n].rstrip() + "!" * (n - len(body[:n].rstrip()))


def line_text(page: str, message_id: int) -> str:
    """The unquoted text of the page's line for ``message_id``."""
    (line,) = [ln for ln in page.splitlines() if ln.startswith(f"- id={message_id} ")]
    return json.loads(line.split(" text=", 1)[1])


async def post(b: InProcBroker, name: str, text: str) -> int:
    """``text`` said by a new agent called ``name`` (an agent's say is rate limited: one each)."""
    async with FakeAgent(b.home, f"{name}-key") as agent:
        await agent.join("#build", name)
        res = await agent.say("#build", text)
    assert res["posted_id"] is not None, res
    return int(res["posted_id"])


@pytest.fixture
def broker(tmp_home: Path) -> Iterator[InProcBroker]:
    b = InProcBroker(tmp_home, FAST).start()
    web = b.web_client()
    assert web.post("/api/rooms", json={"name": "#build"}, headers=b.write_headers()).status_code == 200
    web.close()
    yield b
    b.stop()


async def test_the_note_on_a_cut_message_names_a_read_that_returns_it_whole(broker: InProcBroker) -> None:
    """bob's agent says two 3,900-character messages, one @-mentioning alice's agent and one not.
    Alice's agent, joining after, sees each cut with a note; the call built from the note returns
    each byte for byte. Fails if the note names a call that cuts again."""
    plain, to_alice = long_text("p"), "@tester " + long_text("q", 3880)
    ids = [await post(broker, n, t) for n, t in (("bob", plain), ("carol", to_alice))]
    async with FakeAgent(broker.home, "alice-key") as alice:
        joined = await alice.join("#build", "tester")
        for mid, sent in zip(ids, (plain, to_alice), strict=True):
            shown = line_text(joined["text"], mid)
            assert len(shown) < len(sent) and "read() shows full" not in shown
            m = CALL_RE.search(shown)
            assert m and int(m.group(2)) == mid + 1, shown[-120:]
            page = await alice.read(
                m.group(1), before=int(m.group(2)), limit=1
            )  # the call, as the note spells it
            assert page["count"] == 1
            assert line_text(page["text"], mid) == envelope.visible(sent)


async def test_a_page_of_several_long_messages_stays_cut(broker: InProcBroker) -> None:
    """Only a read of exactly one message is widened: a page keeps the 1,500-character cut, each
    line naming its own call. Fails if every history page shows long texts whole."""
    ids = [await post(broker, n, long_text(t, 3000)) for n, t in (("bob", "a"), ("carol", "b"))]
    async with FakeAgent(broker.home, "alice-key") as alice:
        await alice.join("#build", "tester")
        page = await alice.read("#build", before=ids[-1] + 1, limit=2)
        assert page.get("count") == 2, page
        for mid in ids:
            shown = line_text(page["text"], mid)
            assert shown.startswith(long_text("a" if mid == ids[0] else "b", 1500)[:100])
            assert shown.endswith(f'read("#build", before={mid + 1}, limit=1) shows it whole)')


async def test_a_long_message_on_a_broker_that_allows_longer_ones_is_read_whole(tmp_home: Path) -> None:
    """With ``[delivery] max_msg_chars`` raised to 6,000, a 5,500-character message is cut in the
    join like any other, and the note's call still returns it whole. Fails if a read of one message
    is cut at a fixed 4,000 rather than at whatever say() let the message be."""
    b = InProcBroker(tmp_home, FAST.with_delivery(max_msg_chars=6000)).start()
    try:
        web = b.web_client()
        assert web.post("/api/rooms", json={"name": "#build"}, headers=b.write_headers()).status_code == 200
        web.close()
        sent = long_text("w", 5500)
        mid = await post(b, "bob", sent)
        async with FakeAgent(b.home, "alice-key") as alice:
            joined = await alice.join("#build", "tester")
            m = CALL_RE.search(line_text(joined["text"], mid))
            assert m and int(m.group(2)) == mid + 1
            page = await alice.read(m.group(1), before=int(m.group(2)), limit=1)
            assert line_text(page["text"], mid) == envelope.visible(sent)
    finally:
        b.stop()
