"""An agent's asks, and the answers its person gives them from the Needs view (DESIGN.md §65).

An ask is an agent's say with ``options``: 2 to 4 answers its person can click, checked and redacted like a
review board question's (``reviews.options``). It is stored beside its message (``asks``) and is open until
the person who owns the agent answers it, or the agent leaves the room. Only that person may answer it
here: the agent's token says whose it is (``service.host_person``), the same check as the review board's
hand-off. The message @mentions that person, so Home, the room's badge, Mentions, Focus mode and a webhook
treat it as addressed to them with no code of their own (``home.addressed_to``).

An answer from the Needs view is a person's message in the room: a reply to the agent's message that
@mentions the agent. It wakes that agent, and any other agent it @mentions, as a person's message does;
every other agent gets it as chatter, at its next turn (``store.insert_message``'s
``unaddressed_chatter``). Everything outside the Needs view delivers as before. A clicked answer is posted
in switchboard's own words, naming the option by its number and never the agent's words for it, which would
reach every agent as the person's (#177). Typed text is the person's own and is posted as written.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

from switchboard.broker import home
from switchboard.broker.service import MAX_MESSAGE_ID, ServiceError
from switchboard.delivery.rules import parse_mentions
from switchboard.models import Message, Room
from switchboard.reviews import ReviewError, pick
from switchboard.schema import ASK_OPTIONS_MAX

log = logging.getLogger(__name__)

# How long an answered ask stays on the page while its agent hasn't spoken since: the card's "You answered".
ANSWERED_SHOWN_S = 24 * 3600
# a person's own messages read to see which of the questions to them they have answered
QUESTION_ANSWERS = 1000


def encode_options(options: Sequence[str]) -> str:
    """An ask's options as the ``asks.options`` column stores them: JSON with each character as itself, so
    an option's length there is its own length plus its quotes and any escapes."""
    return json.dumps(list(options), ensure_ascii=False, separators=(",", ":"))


def options_fit(options: Sequence[str]) -> str:
    """``encode_options``, refused with what to change when it is over the column's bound
    (``schema.ASK_OPTIONS_MAX``): checked before the ask's message is posted, never after."""
    stored = encode_options(options)
    if len(stored) > ASK_OPTIONS_MAX:
        raise ServiceError(
            "bad_request",
            f"the options are too long together once stored ({len(stored)} > {ASK_OPTIONS_MAX} characters):"
            " give fewer or shorter answers",
        )
    return stored


class Asks:
    def __init__(self, state: Any) -> None:
        self.state = state
        # memberships with an answered ask on the page: their next message in the room takes it off, so the
        # room is told then. Filled from what the page was last sent (``shown``), so a restart refills it.
        self._answered: set[int] = set()

    @property
    def store(self) -> Any:
        return self.state.store

    @property
    def svc(self) -> Any:
        return self.state.service

    # ----------------------------------------------------------------- reads
    def shown(self, room: Room) -> list[dict[str, Any]]:
        """A room's open asks, and those answered whose agent hasn't spoken since, oldest first: what the
        page draws. A membership's id stays on the server."""
        since = self.state.clock.now() - ANSWERED_SHOWN_S
        rows = self.store.asks_shown(room.id, since)
        self._answered.update(a["membership_id"] for a in rows if a["state"] == "answered")
        return [{k: v for k, v in a.items() if k != "membership_id"} for a in rows]

    def questions(self, room: Room, person_key: int) -> list[dict[str, Any]]:
        """Each agent's newest message to this person in ``room`` that they haven't answered (with a reply to
        it, or a later message of theirs that names the agent), from the stored history of the last
        ``home.WAIT_DAYS`` days: the Needs view's open questions, as message frames. The page holds only the
        room's newest messages, and a question older than those is still one. The same test as the page's
        (``needsOf``), which goes on from here with the messages that arrive."""
        me = self.svc.person_name(person_key)
        if me is None:
            return []
        now = self.state.clock.now()
        found, mine = self.store.needs_lines(
            room.id, me, now - home.WAIT_DAYS * home.DAY_S, home.CANDIDATES, QUESTION_ANSWERS
        )
        replied = {reply_to for _, reply_to, _ in mine if reply_to is not None}
        named: dict[str, int] = {}
        for mid, _, mentions in mine:
            for n in mentions:
                if isinstance(n, str):
                    named[n.lower()] = max(named.get(n.lower(), 0), mid)
        newest: dict[tuple[str, str], Message] = {}
        for m, to_me in found:
            if not home.addressed_to(m, me, to_me):
                continue
            if m.id in replied or named.get(m.sender_name.lower(), 0) > m.id:
                continue
            newest[(m.sender_name, m.sender_host or "")] = m  # oldest first, so the newest one stays
        return self.svc.message_frames(sorted(newest.values(), key=lambda m: m.id))

    def owner_key(self, msg: Message) -> int:
        """Whose agent posted ``msg``, as ``room_people`` keys a person (0: the owner)."""
        return int(self.svc.host_person(msg.sender_host or ""))

    def owner_name(self, room: Room, host: str) -> str | None:
        """The name an ask @mentions: the person whose agent runs on ``host``, when that person is one the
        room's agents answer to (``room_humans``); None otherwise, and the ask then pings nobody."""
        name = self.svc.person_name(self.svc.host_person(host))
        if name is None:
            return None
        humans = {h.lower() for h in self.svc.room_humans(room)}
        return name if name.lower() in humans else None

    # ----------------------------------------------------------------- changes
    def publish(self, room: Room) -> None:
        self.state.hub.asks(room.name, self.shown(room))

    def opened(self, room: Room) -> None:
        """An agent's say in ``room`` was an ask: its row was stored with its message
        (``store.insert_message``'s ``ask_options``), and the room is told."""
        self.publish(room)

    def spoke(self, room: Room, membership_id: int) -> None:
        """An agent said something in ``room``: an answered ask of its leaves the page now. A say from an
        agent with none on the page runs nothing here."""
        if membership_id in self._answered:
            self._answered.discard(membership_id)
            self.publish(room)

    def left(self, membership_id: int) -> None:
        """The agent left (or its session ended): its open asks close, an answered one leaves the page (no
        message of its will take it off now), and the room is told."""
        rooms = set(self.store.close_asks_of(membership_id))
        if membership_id in self._answered:
            self._answered.discard(membership_id)
            member = self.store.get_membership(membership_id)
            if member is not None:
                rooms.add(member.room_id)
        for room_id in sorted(rooms):
            room = self.store.room_by_id(room_id)
            if room is not None:
                self.publish(room)

    def replied(self, room: Room, msg: Message, person_key: int) -> None:
        """A person's message ``msg`` replied to something: if that is an open ask of an agent this person
        owns, the reply answers it, from the chat as from the Needs view."""
        if msg.reply_to is None:
            return
        ask = self.store.ask_open(msg.reply_to)
        if ask is None:
            return
        target = self.store.get_message(msg.reply_to)
        if target is None or self.owner_key(target) != person_key:
            return
        if self.store.answer_ask(target.id, msg.id, msg.sender_name):
            self.publish(room)

    def answer(
        self, room: Room, message_id: Any, *, person: tuple[str, int | None], option: Any, text: Any
    ) -> Message:
        """Answer an agent's message from the Needs view: pick one of its ask's options (by number, 1 to n),
        type an answer, or both. Only the person who owns the agent may. Returns the posted message."""
        # a number out of a message id's range never reaches SQL, which would raise on it
        if type(message_id) is not int or not 0 < message_id <= MAX_MESSAGE_ID:
            raise ServiceError("bad_request", "message must be a message id")
        target = self.store.get_message(message_id)
        if (
            target is None
            or target.room_id != room.id
            or target.kind != "chat"
            or target.sender_kind != "agent"
            or target.sender_membership_id is None
        ):
            raise ServiceError("not_found", f"no message {message_id} from an agent in {room.name}")
        member = self.store.get_membership(target.sender_membership_id)
        if member is None or member.left_at is not None or member.room_id != room.id:
            # the answer @mentions the agent by name: once it has left, the name reaches nobody, or another
            # agent that joined under it since
            raise ServiceError(
                "conflict",
                f"{target.sender_name} has left {room.name} since it sent message {target.id}:"
                " nothing would get the answer",
            )
        name, person_id = person
        if self.owner_key(target) != self.svc.person_key(person_id):
            raise ServiceError(
                "forbidden",
                f"only the person whose agent {target.sender_name} is can answer it from the Needs view",
            )
        typed = text.strip() if isinstance(text, str) else ""
        if text is not None and not isinstance(text, str):
            raise ServiceError("bad_request", "text must be a string")
        ask = self.store.ask_open(target.id)
        lines: list[str] = []
        if option is not None:
            if ask is None:
                raise ServiceError("conflict", f"{target.sender_name}'s ask is no longer open")
            try:
                n = pick(option, len(ask["options"]), "option")
            except ReviewError as e:
                raise ServiceError("bad_request", str(e)) from None
            lines.append(f"@{target.sender_name}: option {n + 1} of your ask.")
        if typed:
            # the parser delivery reads the answer's mentions with, so a longer name that starts with the
            # agent's (@claude-1-helper) is not taken for it
            mentioned = parse_mentions(typed, [target.sender_name])
            lines.append(typed if mentioned or lines else f"@{target.sender_name} {typed}")
        if not lines:
            raise ServiceError("bad_request", "pick an option or write an answer")
        msg = self.svc.human_say(
            room.name, "\n\n".join(lines), "web", person=person, reply_to=target.id, unaddressed_chatter=True
        )
        return msg
