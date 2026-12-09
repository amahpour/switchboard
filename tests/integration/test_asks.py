"""An agent's ask and the Needs view's answers (DESIGN.md §65), through a real in-process broker, scripted
agents that are MCP clients of ``/mcp``, and the person's own web routes.

claude-1 posts a say with ``options``: the message is stored as an open ask and @mentions the person whose
agent it is. The owner answers it from the Needs view (``POST /api/rooms/<room>/answer``), by an option's
number, by typed text, or both. The answer wakes claude-1 (priority 2) and any agent it @mentions; every
other agent gets it as chatter (priority 0), so it still reads it at its next turn. Everything outside the
Needs view delivers as before: a person's ordinary reply is priority 2 for every agent.

Nothing here sleeps to mean "by now". The broker's quiet period and holds are an hour (and the say rate
limit is off), so chatter wakes nobody in the time a test takes, and the one wake asserted is what an
awaited ``wait()`` returned.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import InProcBroker
from fakes.fake_agent import FakeAgent
from pg_suite import raw_db
from test_passkeys import hosted_broker, stop
from test_people import Browser, join_as_bob, set_up

from switchboard import db
from switchboard.broker.hub import WsSubscriber
from switchboard.broker.web import _ws_hello
from switchboard.config import Config
from switchboard.models import session_key

HOUR = 3600.0
QUIET = Config(human_name="alice").with_delivery(
    quiet_s=HOUR, max_hold_s=HOUR, unaddressed_hold_s=HOUR, rate_limit_s=0.0
)
QUESTION = "Build and run the integration suite?\nIt needs a full checkout."
OPTIONS = ["Yes, run it", "Not yet"]


@pytest.fixture
def broker(tmp_home: Path) -> Iterator[InProcBroker]:
    b = InProcBroker(tmp_home, QUIET).start()
    web = b.web_client()
    assert web.post("/api/rooms", json={"name": "#build"}, headers=b.write_headers()).status_code == 200
    b.web = web  # type: ignore[attr-defined]
    yield b
    web.close()
    b.stop()


def row(b: InProcBroker, sql: str, *args: object) -> tuple | None:
    con = raw_db(b.paths.db, readonly=True)
    try:
        r = con.execute(sql, args).fetchone()
    finally:
        con.close()
    return tuple(r) if r is not None else None


def classified(b: InProcBroker, name: str, message: int) -> tuple[int, int] | None:
    """(prio, mentioned) of the delivery row ``name`` got for ``message``; None when it got no row."""
    return row(  # type: ignore[return-value]
        b,
        "SELECT d.prio, d.mentioned FROM deliveries d JOIN memberships m ON m.id=d.membership_id"
        " WHERE m.screen_name=? AND d.message_id=?",
        name,
        message,
    )


def answer(b: InProcBroker, body: dict[str, object]) -> tuple[int, dict]:
    r = b.web.post("/api/rooms/build/answer", json=body, headers=b.write_headers())  # type: ignore[attr-defined]
    return r.status_code, r.json()


def person_says(b: InProcBroker, text: str, reply_to: int | None = None) -> int:
    body: dict[str, object] = {"text": text, **({"reply_to": reply_to} if reply_to else {})}
    r = b.web.post("/api/rooms/build/say", json=body, headers=b.write_headers())  # type: ignore[attr-defined]
    assert r.status_code == 200, r.text
    return int(r.json()["id"])


def shown(b: InProcBroker) -> list[dict]:
    room = b.state.store.get_room("#build")
    assert room is not None
    return b.on_loop(lambda: b.state.asks.shown(room))  # type: ignore[no-any-return]


async def test_an_ask_is_stored_open_and_mentions_its_owner(broker: InProcBroker) -> None:
    """A say with options is an open ask with those options, and its message @mentions alice, whose agent
    claude-1 is, so Home (asserted here), the badge and Mentions treat it as addressed to her. Fails if the
    options are dropped, the ask isn't recorded, or it pings nobody."""
    async with FakeAgent(broker.home, "ask-asker") as claude:
        await claude.join("#build", "claude-1")
        res = await claude.call("say", room="#build", text=QUESTION, options=OPTIONS)
        assert res["posted_id"], res
        ask_id = int(res["posted_id"])
        stored = row(broker, "SELECT options, state FROM asks WHERE message_id=?", ask_id)
        assert stored is not None and json.loads(stored[0]) == OPTIONS and stored[1] == "open"
        mentions = row(broker, "SELECT mentions FROM messages WHERE id=?", ask_id)
        assert mentions is not None and "alice" in json.loads(mentions[0])
        asks = shown(broker)
        assert [(a["id"], a["from"], a["options"], a["state"]) for a in asks] == [
            (ask_id, "claude-1", OPTIONS, "open")
        ]
        assert "membership_id" not in asks[0]
        # the mention is what Home reads: the ask waits on alice there, as an @mention of her would
        home = broker.web.get("/api/home")  # type: ignore[attr-defined]
        assert home.status_code == 200, home.text
        assert [(c["kind"], c["id"]) for c in home.json()["waiting"]] == [("question", ask_id)]


async def test_bad_options_are_refused_and_nothing_is_posted(broker: InProcBroker) -> None:
    """One option, five, or two the same: refused with what to give, and no message is posted. Fails if a
    say with options the card can't show is stored."""
    async with FakeAgent(broker.home, "ask-bad") as claude:
        await claude.join("#build", "claude-1")
        for options in (["only one"], ["a", "b", "c", "d", "e"], ["same", "same"]):
            res = await claude.call("say", room="#build", text=QUESTION, options=options)
            assert res.get("ok") is False and "option" in res["error"], res
        assert row(broker, "SELECT count(*) FROM messages WHERE sender_name='claude-1' AND kind='chat'") == (
            0,
        )


async def test_a_clicked_answer_wakes_the_asker_and_reaches_the_rest_as_chatter(broker: InProcBroker) -> None:
    """alice clicks option 1 on claude-1's ask. The answer is her message replying to the ask, in
    switchboard's words ("option 1"), never claude-1's own words for it (#177). claude-1's waiting wait()
    returns it as a person's message to it; codex-1 and bravo-1 get it at priority 0, not woken. The ask
    is then answered, and shown as answered until claude-1 speaks again. Fails if every agent is woken, the
    other agents never get it, the agent's words are posted as hers, or the ask stays open."""
    async with (
        FakeAgent(broker.home, "ask-claude") as claude,
        FakeAgent(broker.home, "ask-codex") as codex,
        FakeAgent(broker.home, "ask-bravo") as bravo,
    ):
        await claude.join("#build", "claude-1")
        await codex.join("#build", "codex-1")
        await bravo.join("#build", "bravo-1")
        ask_id = int((await claude.call("say", room="#build", text=QUESTION, options=OPTIONS))["posted_id"])
        waiting = claude.wait_task("#build", timeout_s=30)
        status, body = answer(broker, {"message": ask_id, "option": 1})
        assert status == 200, body
        got = await waiting
        assert f"id={body['id']} " in got["text"] and "to_you=yes" in got["text"]
        text, reply_to = row(broker, "SELECT text, reply_to FROM messages WHERE id=?", body["id"])  # type: ignore[misc]
        assert text == "@claude-1: option 1 of your ask." and reply_to == ask_id
        assert OPTIONS[0] not in text
        assert classified(broker, "claude-1", body["id"]) == (2, 1)
        assert classified(broker, "codex-1", body["id"]) == (0, 0)
        assert classified(broker, "bravo-1", body["id"]) == (0, 0)
        assert row(
            broker, "SELECT state, answer_message_id, answered_by FROM asks WHERE message_id=?", ask_id
        ) == (
            "answered",
            body["id"],
            "alice",
        )
        assert [(a["id"], a["state"]) for a in shown(broker)] == [(ask_id, "answered")]
        await claude.say("#build", "Building in the spare checkout.")
        assert shown(broker) == []


async def test_a_typed_answer_wakes_the_agents_it_mentions_too(broker: InProcBroker) -> None:
    """alice types an answer that also @mentions codex-1: claude-1 and codex-1 get it as her message, bravo-1
    as chatter. It is posted as she wrote it, with claude-1 named first. Fails if a mentioned agent is left
    to the chatter hold, or her words are changed beyond naming the agent she answers."""
    async with (
        FakeAgent(broker.home, "type-claude") as claude,
        FakeAgent(broker.home, "type-codex") as codex,
        FakeAgent(broker.home, "type-bravo") as bravo,
    ):
        await claude.join("#build", "claude-1")
        await codex.join("#build", "codex-1")
        await bravo.join("#build", "bravo-1")
        ask_id = int((await claude.call("say", room="#build", text=QUESTION, options=OPTIONS))["posted_id"])
        status, body = answer(
            broker, {"message": ask_id, "text": "Use the spare checkout after @codex-1 is done."}
        )
        assert status == 200, body
        assert row(broker, "SELECT text FROM messages WHERE id=?", body["id"]) == (
            "@claude-1 Use the spare checkout after @codex-1 is done.",
        )
        assert classified(broker, "claude-1", body["id"]) == (2, 1)
        assert classified(broker, "codex-1", body["id"]) == (2, 1)
        assert classified(broker, "bravo-1", body["id"]) == (0, 0)


async def test_an_open_question_without_options_takes_a_typed_answer(broker: InProcBroker) -> None:
    """An agent message with no options (an open question) is answered with text only; an option is refused
    there, since there is no ask. Fails if a number is accepted for a message that offered none."""
    async with FakeAgent(broker.home, "open-claude") as claude, FakeAgent(broker.home, "open-codex") as codex:
        await claude.join("#build", "claude-1")
        await codex.join("#build", "codex-1")
        q = int((await claude.say("#build", "@alice which checkout should I use?"))["posted_id"])
        assert answer(broker, {"message": q, "option": 1})[0] == 409
        status, body = answer(broker, {"message": q, "text": "the spare checkout"})
        assert status == 200, body
        assert classified(broker, "claude-1", body["id"]) == (2, 1)
        assert classified(broker, "codex-1", body["id"]) == (0, 0)


async def test_a_chat_reply_to_an_ask_still_reaches_every_agent_at_once(broker: InProcBroker) -> None:
    """Outside the Needs view nothing changes: alice's chat reply to claude-1's ask answers it, and it is
    priority 2 for every agent, as any message of hers is. Fails if the Needs view's wake rule leaked into the
    room's own say, or a reply from the chat leaves the ask open."""
    async with (
        FakeAgent(broker.home, "plain-claude") as claude,
        FakeAgent(broker.home, "plain-codex") as codex,
    ):
        await claude.join("#build", "claude-1")
        await codex.join("#build", "codex-1")
        ask_id = int((await claude.call("say", room="#build", text=QUESTION, options=OPTIONS))["posted_id"])
        reply = person_says(broker, "Not yet, wait for main to settle.", reply_to=ask_id)
        assert row(broker, "SELECT state, answer_message_id FROM asks WHERE message_id=?", ask_id) == (
            "answered",
            reply,
        )
        assert classified(broker, "claude-1", reply) == (2, 0)
        assert classified(broker, "codex-1", reply) == (2, 0)


async def test_a_chat_reply_from_the_owner_answers_the_ask(broker: InProcBroker) -> None:
    """alice answers in the chat instead, replying to the ask: it is answered all the same, by that message.
    Fails if an ask answered in the room stays open on the Needs view."""
    async with FakeAgent(broker.home, "chat-claude") as claude:
        await claude.join("#build", "claude-1")
        ask_id = int((await claude.call("say", room="#build", text=QUESTION, options=OPTIONS))["posted_id"])
        reply = person_says(broker, "Not yet, wait for main to settle.", reply_to=ask_id)
        assert row(broker, "SELECT state, answer_message_id FROM asks WHERE message_id=?", ask_id) == (
            "answered",
            reply,
        )


async def test_an_ask_closes_when_its_agent_leaves(broker: InProcBroker) -> None:
    """claude-1 leaves the room: its open ask is closed and leaves the Needs view, and answering it by
    number is refused. Fails if an ask outlives the agent that would act on it."""
    async with FakeAgent(broker.home, "leave-claude") as claude:
        await claude.join("#build", "claude-1")
        ask_id = int((await claude.call("say", room="#build", text=QUESTION, options=OPTIONS))["posted_id"])
        assert (await claude.call("leave", room="#build"))["ok"]
        assert row(broker, "SELECT state FROM asks WHERE message_id=?", ask_id) == ("closed",)
        assert shown(broker) == []
        assert answer(broker, {"message": ask_id, "option": 2})[0] == 409


async def test_answers_are_checked(broker: InProcBroker) -> None:
    """An option out of range, an unknown field, no answer at all, and a message that isn't an agent's are
    each refused, with nothing posted. Fails if any of them posts a message."""
    async with FakeAgent(broker.home, "check-claude") as claude:
        await claude.join("#build", "claude-1")
        ask_id = int((await claude.call("say", room="#build", text=QUESTION, options=OPTIONS))["posted_id"])
        mine = person_says(broker, "a note of mine")
        before = row(broker, "SELECT count(*) FROM messages")
        assert answer(broker, {"message": ask_id, "option": 3})[0] == 400
        assert answer(broker, {"message": ask_id, "option": True})[0] == 400
        assert answer(broker, {"message": ask_id, "option": 1, "url": "x"})[0] == 400
        assert answer(broker, {"message": ask_id})[0] == 400
        assert answer(broker, {"message": ask_id, "text": "   "})[0] == 400
        assert answer(broker, {"message": mine, "text": "hi"})[0] == 404
        assert answer(broker, {"message": "1", "text": "hi"})[0] == 400
        assert row(broker, "SELECT count(*) FROM messages") == before
        assert row(broker, "SELECT state FROM asks WHERE message_id=?", ask_id) == ("open",)


async def test_a_longer_name_that_starts_with_the_agents_is_not_a_mention_of_it(broker: InProcBroker) -> None:
    """alice's typed answer to claude-1 names @claude-1-helper, another agent whose name starts with
    claude-1's. That is not an @mention of claude-1, as delivery reads names, so claude-1's name goes in
    front and claude-1 gets the answer at priority 2. Fails if a prefix match posts it as written, leaving
    claude-1 a priority 0 answer to an ask that is closed."""
    async with (
        FakeAgent(broker.home, "prefix-claude") as claude,
        FakeAgent(broker.home, "prefix-helper") as helper,
    ):
        await claude.join("#build", "claude-1")
        await helper.join("#build", "claude-1-helper")
        ask_id = int((await claude.call("say", room="#build", text=QUESTION, options=OPTIONS))["posted_id"])
        status, body = answer(broker, {"message": ask_id, "text": "Ask @claude-1-helper for a checkout."})
        assert status == 200, body
        assert row(broker, "SELECT text FROM messages WHERE id=?", body["id"]) == (
            "@claude-1 Ask @claude-1-helper for a checkout.",
        )
        assert classified(broker, "claude-1", body["id"]) == (2, 1)
        assert classified(broker, "claude-1-helper", body["id"]) == (2, 1)


async def test_options_in_any_script_are_stored_and_an_ask_too_long_to_store_is_not_posted(
    broker: InProcBroker,
) -> None:
    """Four options of 200 Chinese characters are an ask, stored as written: escaped as \\uXXXX they were
    4,800 characters, over the column's 2,000, and the row was refused after the message was posted. Four of
    200 control characters, which JSON escapes in any encoding, are refused whole, and no message is posted.
    Fails if valid options are lost, or an ask's message is posted without its row."""
    async with FakeAgent(broker.home, "wide-claude") as claude:
        await claude.join("#build", "claude-1")
        wide = [chr(0x4E00 + i) * 200 for i in range(4)]
        res = await claude.call("say", room="#build", text=QUESTION, options=wide)
        assert res.get("posted_id"), res
        stored = row(broker, "SELECT options, state FROM asks WHERE message_id=?", int(res["posted_id"]))
        assert stored is not None and json.loads(stored[0]) == wide and stored[1] == "open"
        before = row(broker, "SELECT count(*) FROM messages")
        controls = [chr(1 + i) * 200 for i in range(4)]
        res = await claude.call("say", room="#build", text="Which one?", options=controls)
        assert res.get("ok") is False and "too long" in res["error"], res
        assert row(broker, "SELECT count(*) FROM messages") == before


async def test_a_message_id_out_of_range_is_refused_before_it_reaches_sql(broker: InProcBroker) -> None:
    """A message id past a signed 64-bit integer, zero or negative is a 400, with nothing posted. Fails if
    the number reaches the store, where SQLite raises OverflowError (a 500)."""
    before = row(broker, "SELECT count(*) FROM messages")
    for message in (2**63, 2**70, 0, -1):
        status, body = answer(broker, {"message": message, "text": "hi"})
        assert status == 400, (message, status, body)
    assert row(broker, "SELECT count(*) FROM messages") == before


async def test_an_answer_to_an_agent_that_has_left_is_refused(broker: InProcBroker) -> None:
    """claude-1 asked alice something in words and left the room. Her typed answer to it is refused (409)
    and nothing is posted: its @claude-1 would reach nobody, or another agent that joined as claude-1 since.
    Fails if a membership that has left is accepted."""
    async with FakeAgent(broker.home, "gone-claude") as claude:
        await claude.join("#build", "claude-1")
        q = int((await claude.say("#build", "@alice which checkout should I use?"))["posted_id"])
        assert (await claude.call("leave", room="#build"))["ok"]
        before = row(broker, "SELECT count(*) FROM messages")
        status, body = answer(broker, {"message": q, "text": "the spare checkout"})
        assert status == 409, body
        assert "has left" in body["message"], body
        assert row(broker, "SELECT count(*) FROM messages") == before


async def test_a_quiet_agent_whose_claim_the_answer_names_is_woken_by_it(broker: InProcBroker) -> None:
    """codex-1 holds a claim on owner/repo#12 and is quiet (§50). alice's answer to claude-1's ask names that
    claim: codex-1 gets it as an @mention of it, priority 2, as a named claim makes any message (§8.1, #541),
    and its waiting wait() returns it. bravo-1, which holds nothing, gets it as chatter. Fails if a claim's
    holder is left to the chatter rules, or the answer wakes everyone."""
    key = "owner/repo#12"
    async with (
        FakeAgent(broker.home, "watch-claude") as claude,
        FakeAgent(broker.home, "watch-codex") as codex,
        FakeAgent(broker.home, "watch-bravo") as bravo,
    ):
        await claude.join("#build", "claude-1")
        await codex.join("#build", "codex-1")
        await bravo.join("#build", "bravo-1")
        assert (await codex.call("claim", room="#build", key=key, ttl=600))["ok"]
        membership = row(broker, "SELECT id FROM memberships WHERE screen_name='codex-1' AND left_at IS NULL")
        assert membership is not None
        broker.on_loop(broker.state.store.set_quiet, int(membership[0]), True)
        ask_id = int((await claude.call("say", room="#build", text=QUESTION, options=OPTIONS))["posted_id"])
        waiting = codex.wait_task("#build", timeout_s=30)
        status, body = answer(broker, {"message": ask_id, "option": 2, "text": f"Wait for {key} to merge."})
        assert status == 200, body
        got = await waiting
        assert f"id={body['id']} " in got["text"], got
        assert classified(broker, "claude-1", body["id"]) == (2, 1)
        assert classified(broker, "codex-1", body["id"]) == (2, 1)
        assert classified(broker, "bravo-1", body["id"]) == (0, 0)


def frames(sub: WsSubscriber, kind: str) -> list[dict[str, Any]]:
    """The frames of ``kind`` a page's subscriber has been sent so far, oldest first (it keeps none)."""
    out = []
    while not sub.q.empty():
        f = sub.q.get_nowait()
        if isinstance(f, dict) and f.get("t") == kind:
            out.append(f)
    return out


def page_hello(b: InProcBroker, after: int | None = None) -> WsSubscriber:
    """A page of alice's (the owner, 0) that says hello for #build, from ``after`` when given, and follows
    it."""
    sub = WsSubscriber()
    sub.person = 0
    hello = {"t": "hello", "rooms": ["#build"], "after": {} if after is None else {"#build": after}}
    assert b.on_loop(_ws_hello, b.state, sub, hello)
    b.on_loop(lambda: b.state.hub.add(sub))
    return sub


async def test_an_answered_card_goes_when_its_agent_speaks_and_a_hello_with_no_asks_says_so(
    broker: InProcBroker,
) -> None:
    """A page following #build has claude-1's answered ask, and gets an asks frame without it as soon as
    claude-1 says anything. A page that says hello then gets an asks frame with none, so one that reconnects
    drops the cards it drew before. Fails if an answered card stays until some other ask changes, or an
    empty room's hello leaves the old cards."""
    async with FakeAgent(broker.home, "spoke-claude") as claude:
        await claude.join("#build", "claude-1")
        ask_id = int((await claude.call("say", room="#build", text=QUESTION, options=OPTIONS))["posted_id"])
        assert answer(broker, {"message": ask_id, "option": 1})[0] == 200
        page = page_hello(broker)
        assert [(a["id"], a["state"]) for a in frames(page, "asks")[-1]["asks"]] == [(ask_id, "answered")]
        await claude.say("#build", "Running it now.")
        told = frames(page, "asks")
        assert told and told[-1]["asks"] == [], told
        again = frames(page_hello(broker), "asks")
        assert again and again[-1]["asks"] == [], again


async def test_an_answered_card_goes_when_its_agent_leaves(broker: InProcBroker) -> None:
    """claude-1's ask is answered and on the page, and claude-1 leaves #build without a word: the page gets
    an asks frame without the card at once, and a page that says hello later has none. Fails if the card
    waits a day for a message from an agent that has gone."""
    async with FakeAgent(broker.home, "gone-claude") as claude:
        await claude.join("#build", "claude-1")
        ask_id = int((await claude.call("say", room="#build", text=QUESTION, options=OPTIONS))["posted_id"])
        assert answer(broker, {"message": ask_id, "option": 1})[0] == 200
        page = page_hello(broker)
        assert [(a["id"], a["state"]) for a in frames(page, "asks")[-1]["asks"]] == [(ask_id, "answered")]
        assert (await claude.call("leave", room="#build"))["ok"]
        told = frames(page, "asks")
        assert told and told[-1]["asks"] == [], told
        again = frames(page_hello(broker), "asks")
        assert again and again[-1]["asks"] == [], again


async def test_a_hello_carries_the_persons_open_questions_from_the_stored_history(
    broker: InProcBroker,
) -> None:
    """claude-1 asked alice twice in words; codex-1 asked and she replied; bravo-1 asked and she later named
    it; delta-1 asked with options (an ask, not a question). A page's hello from after the last message
    replays nothing, and still carries claude-1's newest question, and only that. Fails if the Needs view's
    questions depend on the messages the page was replayed."""
    async with (
        FakeAgent(broker.home, "hist-claude") as claude,
        FakeAgent(broker.home, "hist-codex") as codex,
        FakeAgent(broker.home, "hist-bravo") as bravo,
        FakeAgent(broker.home, "hist-delta") as delta,
    ):
        for agent, name in ((claude, "claude-1"), (codex, "codex-1"), (bravo, "bravo-1"), (delta, "delta-1")):
            await agent.join("#build", name)
        await claude.say("#build", "@alice which checkout should I use?")
        newest = int((await claude.say("#build", "@alice and which branch?"))["posted_id"])
        asked = int((await codex.say("#build", "@alice may I rebase?"))["posted_id"])
        person_says(broker, "Yes, rebase.", reply_to=asked)
        await bravo.say("#build", "@alice is the build green?")
        person_says(broker, "@bravo-1 it is.")
        await delta.call("say", room="#build", text=QUESTION, options=OPTIONS)
        last = row(broker, "SELECT max(id) FROM messages")
        assert last is not None
        page = page_hello(broker, after=int(last[0]))
        sent = [page.q.get_nowait() for _ in range(page.q.qsize())]
        assert not [f for f in sent if f.get("t") == "msg"], sent  # nothing replayed
        asks = [f for f in sent if f.get("t") == "asks"][-1]
        assert [(q["id"], q["from"]) for q in asks["questions"]] == [(newest, "claude-1")], asks


@pytest.mark.sqlite_only("deleting a room takes a verified backup of SQLite's file first (§28.6)")
async def test_deleting_the_room_deletes_its_asks(broker: InProcBroker) -> None:
    """A room with an ask can still be deleted, and its asks go with it. Fails if the new table's rows are
    left behind or block the delete's foreign-key check."""
    async with FakeAgent(broker.home, "delete-claude") as claude:
        await claude.join("#build", "claude-1")
        await claude.call("say", room="#build", text=QUESTION, options=OPTIONS)
        assert (await claude.call("leave", room="#build"))["ok"]

    def delete() -> dict[str, int]:
        store = broker.state.store
        room = store.get_room("#build")
        assert room is not None
        return store.delete_room(  # type: ignore[no-any-return]
            room.id,
            name=room.name,
            created_at=room.created_at,
            expect_counts=db.row_counts(store.con, db.HEAD_TABLES),
            event={},
        )

    broker.on_loop(delete)
    assert row(broker, "SELECT count(*) FROM asks") == (0,)


def test_only_the_agents_owner_answers_its_ask() -> None:
    """On a hosted broker, bob can see #build but claude-1 is alice's agent (the owner's machine): his answer
    is refused and nothing is posted; hers is taken. Fails if anyone who can see a room could answer
    another person's agent from the Needs view."""
    b = hosted_broker()
    admin = set_up(b)
    bob: Browser = join_as_bob(b, admin)
    try:
        assert admin.post("/api/rooms", {"name": "#build"}).status_code == 200
        assert bob.post("/api/rooms/build/people", {"action": "add", "name": "bob"}).status_code == 200

        def seed() -> int:
            store = b.state.store
            room = store.get_room("#build")
            assert room is not None
            p = store.upsert_participant("test", session_key("test", "", "claude-1"), host="")
            m = store.create_membership(room.id, p.id, "claude-1")
            msg = store.insert_message(
                room.id,
                sender_name="claude-1",
                sender_kind="agent",
                via="mcp",
                text=QUESTION,
                sender_membership_id=m.id,
                sender_harness="claude",
                ask_options=json.dumps(OPTIONS),
            )
            return int(msg.id)

        ask_id = b.on_loop(seed)
        r = bob.post("/api/rooms/build/answer", {"message": ask_id, "option": 1})
        assert r.status_code == 403, r.text
        r = admin.post("/api/rooms/build/answer", {"message": ask_id, "option": 2})
        assert r.status_code == 200, r.text
        assert b.state.store.ask_open(ask_id) is None
    finally:
        bob.close()
        admin.close()
        stop(b)


async def test_the_drawer_lists_one_agents_own_messages_paged_back(broker: InProcBroker) -> None:
    """``show=from`` returns only claude-1's chat messages in the room, oldest first, a page at a time with
    the cursor for the page before; another agent's lines and the person's are left out, and no name is
    refused. Fails if the drawer shows anyone else's words, or can't page back."""
    async with FakeAgent(broker.home, "from-claude") as claude, FakeAgent(broker.home, "from-codex") as codex:
        await claude.join("#build", "claude-1")
        await codex.join("#build", "codex-1")
        mine = [int((await claude.say("#build", f"line {i}"))["posted_id"]) for i in range(3)]
        await codex.say("#build", "not claude's")
        person_says(broker, "not an agent's")
        web = broker.web  # type: ignore[attr-defined]
        r = web.get("/api/rooms/build/filter", params={"show": "from", "name": "claude-1", "limit": "2"})
        assert r.status_code == 200, r.text
        page = r.json()
        assert [m["id"] for m in page["messages"]] == mine[1:] and page["next"] == mine[1]
        r = web.get(
            "/api/rooms/build/filter",
            params={"show": "from", "name": "claude-1", "before": str(page["next"])},
        )
        assert [m["id"] for m in r.json()["messages"]] == mine[:1] and r.json()["next"] is None
        assert web.get("/api/rooms/build/filter", params={"show": "from"}).status_code == 400
