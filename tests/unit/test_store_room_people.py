"""The store's rooms and messages on each engine (DESIGN.md §4.1, #1026): a room's people (§44, §63),
its settings and budget, its former names, and the reads of its history around a message. On SQLite
always; on Postgres too when ``SWITCHBOARD_TEST_POSTGRES_URL`` is set (CI's postgres-suite job).

What these catch: a statement that only one engine runs (``instr``, ``json_extract``, ``MAX(a, b)``, an
``INSERT OR IGNORE``, a subquery without a name), a rowcount that differs by engine, and a method whose
statements are split across two transactions."""

from __future__ import annotations

import json

import pytest
from conftest import FakeClock
from sqlalchemy import text
from test_store import add_agent, delivery_rows

from switchboard.store import Conflict, Store

pytestmark = pytest.mark.postgres


def say(store: Store, room: int, name: str = "alice", sender: str = "human", **kw: object) -> int:
    via = {"human": "web", "agent": "mcp", "system": "system"}[sender]
    return store.insert_message(room, sender_name=name, sender_kind=sender, via=via, text="x", **kw).id  # type: ignore[arg-type]


def test_a_rooms_people_are_added_once_and_removed(store_on: Store, clock: FakeClock) -> None:
    """A private room is made with its first person in the same transaction; a second add of someone is
    refused quietly (``ON CONFLICT DO NOTHING`` on both engines, counted as no row), people read back in
    the order they were added, and "joined with" is kept until the person opens the room. Fails if a
    duplicate raises, or counts as added."""
    room = store_on.create_room("#secret", "alice", 60, 0, private_for=0)
    assert room.private and store_on.room_people(room.id) == [0]
    clock.advance(1)
    assert store_on.room_person_add(room.id, 7, added_by=0, joined_with="codex-1")
    assert not store_on.room_person_add(room.id, 7, added_by=0)
    clock.advance(1)
    assert store_on.room_person_add(room.id, 3, added_by=0)
    assert store_on.room_people(room.id) == [0, 7, 3]
    public = store_on.create_room("#open", "alice", 60, 0, member=7)
    assert store_on.person_rooms(7) == {room.id: "codex-1", public.id: None}
    assert sorted(store_on.rooms_of_person(7)) == [room.id, public.id]
    assert store_on.room_person_remove(room.id, 7) and not store_on.room_person_remove(room.id, 7)
    assert store_on.room_people(room.id) == [0, 3]


def test_using_a_room_joins_the_one_person_unless_they_left_it(store_on: Store) -> None:
    """Opening or posting in a public room makes the person a member quietly, once (§63); a room they left
    (a ``room_people`` leave event, read as JSON) is never joined again this way, and an event whose data
    isn't JSON or is another person's leave changes nothing. Fails if Postgres reads the event's JSON
    differently from SQLite's ``json_extract``, or a bad row breaks the read."""
    r = store_on.create_room("#build", "alice", 60, 0)
    other = store_on.create_room("#other", "alice", 60, 0)
    assert store_on.room_person_used(r.id, 0) and not store_on.room_person_used(r.id, 0)
    store_on.room_person_remove(r.id, 0)
    store_on.add_event("room_people", room_id=r.id, data={"what": "leave", "person": 0})
    assert not store_on.room_person_used(r.id, 0)
    for data in ("not json", "[1, 2]", json.dumps({"what": "leave", "person": 5})):
        store_on.sql.run(
            text("INSERT INTO events(ts, room_id, kind, data) VALUES(0, :room, 'room_people', :data)"),
            {"room": other.id, "data": data},
        )
    assert store_on.room_person_used(other.id, 0)  # not JSON, a list, someone else's leave: not 0's
    assert not store_on.room_person_used(other.id, 5)  # 5 left #other
    assert store_on.room_people(other.id) == [0]


def test_opening_a_room_moves_the_mark_and_clears_joined_with_once(store_on: Store, clock: FakeClock) -> None:
    """The seen mark only moves forward and never past the room's newest message; "joined with" goes once
    the mark moves past where it stood, and ``used`` makes the person a member in the same transaction.
    Fails if the upsert's ``WHERE`` (forward only) is lost on either engine."""
    r = store_on.create_room("#build", "alice", 60, 0)
    first = say(store_on, r.id)
    store_on.room_person_add(r.id, 4, added_by=0, joined_with="claude-1")
    assert store_on.home_mark_seen(4, r.id, first) == first
    second = say(store_on, r.id)
    assert store_on.room_opened(4, r.id, first) == first  # not past where it stood: the note stays
    assert store_on.person_rooms(4) == {r.id: "claude-1"}
    assert store_on.room_opened(4, r.id, second + 100) == second  # never past the newest
    assert store_on.person_rooms(4) == {r.id: None}
    assert store_on.home_mark_seen(4, r.id, first) == second  # never back
    clock.advance(1)
    assert store_on.room_opened(0, r.id, second, used=True) == second
    assert store_on.room_people(r.id) == [4, 0]


def test_day_one_joins_what_each_person_had_done_once(store_on: Store, clock: FakeClock) -> None:
    """At the first start that counts membership (§63), each person joins every public room they had
    read, posted in or had an agent of this machine in, private rooms aside; ``meta`` says it ran, and a
    second run adds nothing. Fails if the insert of a select differs by engine or runs twice."""
    seen = store_on.create_room("#seen", "alice", 60, 0)
    posted = store_on.create_room("#posted", "alice", 60, 0)
    agents = store_on.create_room("#agents", "alice", 60, 0)
    secret = store_on.create_room("#secret", "alice", 60, 0, private_for=0)
    bob = store_on.person_add("bob", b"\x01" * 16, "h", 3600)
    store_on.home_mark_seen(bob.id, seen.id, 0)
    say(store_on, posted.id, "bob", sender_person_id=bob.id)
    say(store_on, secret.id, "bob", sender_person_id=bob.id)
    add_agent(store_on, agents.id, "claude-1")  # this machine's: the owner's
    store_on.room_person_add(seen.id, bob.id, added_by=0)  # already a member: kept, not counted
    assert store_on.join_day_one() == 2
    assert store_on.person_rooms(bob.id).keys() == {seen.id, posted.id}
    assert store_on.person_rooms(0).keys() == {agents.id, secret.id}
    assert store_on.meta_get(Store.DAY_ONE_KEY) == repr(clock.now())
    assert store_on.join_day_one() == 0


def test_a_room_keeps_its_former_names(store_on: Store) -> None:
    """A renamed open room answers to its former names, a name another room holds or held is refused, and
    renaming back drops the name from the list. Fails if the unique name's violation isn't a Conflict on
    either engine, or the JSON list of names is lost."""
    r = store_on.create_room("#build", "alice", 60, 0)
    store_on.create_room("#other", "alice", 60, 0)
    got = store_on.rename_open_room(r.id, "#ship", expect="#build")
    assert got.name == "#ship" and store_on.room_aliases(r.id) == ["#build"]
    assert store_on.room_by_alias("#build").id == r.id and store_on.room_by_alias("#nope") is None
    with pytest.raises(Conflict):
        store_on.create_room("#build", "alice", 60, 0)
    with pytest.raises(Conflict):
        store_on.rename_open_room(r.id, "#other", expect="#ship")
    with pytest.raises(Conflict):
        store_on.rename_open_room(r.id, "#x", expect="#build")  # it isn't #build any more
    store_on.rename_open_room(r.id, "#build", expect="#ship")
    assert store_on.room_aliases(r.id) == ["#ship"] and store_on.room_aliases(999) == []
    assert store_on.set_room_rules(r.id, "be brief").rules_version == 2
    assert store_on.set_room_rules(r.id, "be brief").rules_version == 2  # unchanged: not a new version


def test_a_rooms_settings_change_once_and_quiet_its_agents(store_on: Store) -> None:
    """Each on/off setting says whether it changed; quiet also quiets every open membership, once, in id
    order. Fails if the rowcount of an update that changed nothing differs by engine."""
    r = store_on.create_room("#build", "alice", 60, 0)
    _, a = add_agent(store_on, r.id, "a")
    _, b = add_agent(store_on, r.id, "b")
    assert store_on.set_room_call(r.id, "voice", True) and not store_on.set_room_call(r.id, "voice", True)
    assert store_on.set_room_call(r.id, "listen", True)
    assert store_on.set_room_review_on_link(r.id, True) and not store_on.set_room_review_on_link(r.id, True)
    assert store_on.set_room_quiet(r.id, True) and not store_on.set_room_quiet(r.id, True)
    assert store_on.quiet_room_members(r.id) == [a, b]
    assert store_on.quiet_room_members(r.id) == []
    got = store_on.room_by_id(r.id)
    assert (got.call_voice, got.call_listen, got.quiet, got.review_on_link) == (True, True, True, True)
    with pytest.raises(KeyError):
        store_on.set_room_call(r.id, "rules", True)


def test_the_wake_budget_spends_to_zero_and_says_its_notice_once(store_on: Store) -> None:
    """A spend takes one and stops at zero (once SQLite's two-argument MAX), a room with no budget spends
    nothing, a new rate fills what's left this hour, and an exhausted window is announced once."""
    r = store_on.create_room("#build", "alice", 2, 0)
    assert [store_on.spend_budget(r.id).budget_remaining for _ in range(3)] == [1, 0, 0]
    assert store_on.set_budget_rate(r.id, 5).budget_remaining == 5
    assert store_on.set_budget_rate(r.id, 0).budget_per_hour == 0
    assert store_on.spend_budget(r.id).budget_remaining == 0
    assert store_on.set_hop_limit(r.id, 4).hop_limit == 4
    assert store_on.mark_budget_notice(r.id, 100.0) and not store_on.mark_budget_notice(r.id, 100.0)
    assert store_on.mark_budget_notice(r.id, 3700.0)
    with pytest.raises(ValueError):
        store_on.set_budget_rate(r.id, -1)


def test_reads_around_a_message_and_counts(store_on: Store) -> None:
    """History around a message (any kind) and chat around a chat message, each side capped, oldest
    first; nothing for an id of another room or a notice; chat before an id; counts by kind and range.
    Fails if a named subquery or the union reads differently on either engine."""
    r = store_on.create_room("#build", "alice", 60, 0)
    other = store_on.create_room("#other", "alice", 60, 0)
    ids = []
    for i in range(9):
        kind = "notice" if i % 3 == 2 else "chat"
        ids.append(say(store_on, r.id, "switchboard" if kind == "notice" else "alice",
                       "system" if kind == "notice" else "human", kind=kind))  # fmt: skip
    say(store_on, other.id)
    chats = [i for n, i in enumerate(ids) if n % 3 != 2]
    assert [m.id for m in store_on.history_around(r.id, ids[4], before=2, after=1)] == ids[2:6]
    assert store_on.history_around(other.id, ids[4]) == []
    assert [m.id for m in store_on.chat_around(r.id, chats[3], 2)] == chats[1:6]
    assert store_on.chat_around(r.id, ids[2], 2) == []  # a notice
    assert [m.id for m in store_on.chat_history_before(r.id, chats[3], 2)] == chats[1:3]
    assert store_on.count_messages(r.id) == 9 and store_on.count_messages(r.id, kind="chat") == 6
    assert store_on.count_messages(r.id, after=ids[0], before=ids[8]) == 7
    assert store_on.count_messages(r.id, after=ids[0], before=ids[8], kind="notice") == 2
    assert store_on.last_message_id(other.id) == ids[-1] + 1 and store_on.last_message_id(999) == 0


def test_a_message_naming_a_live_claim_reaches_its_holder_as_a_mention(
    store_on: Store, clock: FakeClock
) -> None:
    """The room's live claims are read in the message's transaction (§47): a line naming one is a
    mention for its holder, and an expired claim names nobody. Fails if the claims read differs by
    engine, or reads a claim at another instant than the message's."""
    r = store_on.create_room("#build", "alice", 60, 0)
    _, holder = add_agent(store_on, r.id, "holder")
    _, other = add_agent(store_on, r.id, "other")
    store_on.sql.run(
        text(
            "INSERT INTO claims(room_id, key_norm, key, membership_id, expires_at)"
            " VALUES(:room, 'billing.py', 'billing.py', :m, :until)"
        ),
        {"room": r.id, "m": holder, "until": clock.now() + 60},
    )
    assert [c.key for c in store_on.claims_for_room(r.id)] == ["billing.py"]
    m1 = store_on.insert_message(
        r.id, sender_name="other", sender_kind="agent", via="mcp", text="touching billing.py now",
        sender_membership_id=other,
    )  # fmt: skip
    clock.advance(61)
    m2 = store_on.insert_message(
        r.id, sender_name="other", sender_kind="agent", via="mcp", text="billing.py again",
        sender_membership_id=other,
    )  # fmt: skip
    assert store_on.claims_for_room(r.id) == []
    assert delivery_rows(store_on) == {(holder, m1.id): (1, 1, "pending"), (holder, m2.id): (0, 0, "pending")}


def test_events_by_kind_room_and_participant(store_on: Store) -> None:
    """``recent_events`` filters by room and by any of several kinds (none: nothing), newest first;
    ``count_events`` by kind, room and participant. Fails if a list of kinds binds differently by engine."""
    r = store_on.create_room("#build", "alice", 60, 0)
    first = store_on.add_event("pause", room_id=r.id)
    store_on.add_event("resume", room_id=r.id, participant_id=3)
    store_on.add_event("pause", participant_id=3)
    assert [e.kind for e in store_on.recent_events(room_id=r.id, kinds=["pause", "resume"])] == [
        "resume",
        "pause",
    ]
    assert store_on.recent_events(kinds=[]) == []
    assert [e.id for e in store_on.recent_events(kinds=["pause"], limit=5)][-1] == first
    assert store_on.count_events("pause") == 2 and store_on.count_events("pause", room_id=r.id) == 1
    assert store_on.count_events("pause", participant_id=3) == 1
    assert store_on.count_events("resume", room_id=r.id, participant_id=3) == 1
