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

import logging
import re
from typing import Any

from switchboard.broker.service import ServiceError
from switchboard.models import Message, Room
from switchboard.reviews import ReviewError, pick

log = logging.getLogger(__name__)

# How long an answered ask stays on the page while its agent hasn't spoken since: the card's "You answered".
ANSWERED_SHOWN_S = 24 * 3600


class Asks:
    def __init__(self, state: Any) -> None:
        self.state = state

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
        return [
            {k: v for k, v in a.items() if k != "membership_id"}
            for a in self.store.asks_shown(room.id, since)
        ]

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

    def opened(self, room: Room, msg: Message, membership_id: int, options: tuple[str, ...]) -> None:
        """An agent's say ``msg`` asks its person to pick one of ``options``."""
        self.store.add_ask(msg.id, room.id, membership_id, options)
        self.publish(room)

    def left(self, membership_id: int) -> None:
        """The agent left (or its session ended): its open asks close, and their rooms are told."""
        for room_id in self.store.close_asks_of(membership_id):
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
        if type(message_id) is not int:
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
            mentioned = re.search(rf"(?<![\w@])@{re.escape(target.sender_name)}\b", typed, re.IGNORECASE)
            lines.append(typed if mentioned or lines else f"@{target.sender_name} {typed}")
        if not lines:
            raise ServiceError("bad_request", "pick an option or write an answer")
        msg = self.svc.human_say(
            room.name, "\n\n".join(lines), "web", person=person, reply_to=target.id, unaddressed_chatter=True
        )
        return msg
