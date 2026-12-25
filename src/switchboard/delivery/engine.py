"""The delivery engine: a synchronous policy core (DESIGN.md §8.2).

The engine owns every delivery decision. It reads and writes the store and
reads the clock, but does no network or process I/O and never touches
asyncio: every method returns a list of ``Action``s (ResolveSink, Notice,
Snapshot) for the async ``Runner`` to carry out. That keeps every rule
unit-testable with a FakeClock.

Offers are two-phase (§8.7): a batch is *offered* when it leaves (a wait()
result, a read()/say() answer, a hook reply) and *confirmed* only on
evidence from the verified session that received it; otherwise it expires
and its deliveries go back to pending. Duplicates are possible; skips are not.
There is no push: nothing reaches a session over HTTPS (§49) that it hasn't
asked for, so an idle one is woken by its own Stop hook, which *parks*
(a ``park`` sink the engine fills with a follow-up), and a Devin Stop hook returns
a ``decision: block`` (a wake batch, or the "call wait()" re-arm). Both are
*continuations*: confirmed by the hook's ack plus the session's next hook, per the
adapter's ``continue_verdict``.
The watchdog (an unanswered @mention is brought back as a reminder
up to ``watchdog_max`` times, then the human is told; a mention waiting on a
parked member is escalated too), the rate-limit check behind say(), and no
park while every room of the session is paused. The read-first rule
behind pass() (§24): refused while a peer message reached the member only as
a "call read()" stub.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any

from switchboard import envelope
from switchboard.adapters import adapter_for
from switchboard.adapters.base import Adapter
from switchboard.clock import Clock
from switchboard.config import Config
from switchboard.delivery import rules
from switchboard.delivery.sinks import Sink, SinkRegistry
from switchboard.meeting.speech import VOICE_HINT, VOICE_STYLE
from switchboard.models import (
    CONTINUE_PATHS,
    PULL_PATHS,
    REPORT_ONLY_EVENTS,
    WATCHDOG_DONE,
    Action,
    Answer,
    Batch,
    HookEvent,
    HookOut,
    Item,
    Membership,
    Message,
    Notice,
    Participant,
    Release,
    ResolveSink,
    Room,
    Snapshot,
    display_room,
    join_code_hash,
)
from switchboard.store import Store

log = logging.getLogger("switchboard.engine")

TURN_BOUNDARY_EVENTS = frozenset({"UserPromptSubmit", "Stop", "SessionStart", "SessionEnd", "Interrupt"})
CONFIRMING_EVENTS = frozenset({"PostToolUse", "UserPromptSubmit"})
MAX_READ = 50
WAIT_PRE_FRESH_S = 30.0  # a wait()'s PreToolUse is at most this much older than the call
TOUCH_MIN_S = 15.0  # a call or a wait re-stamps ``last_seen`` at most this often (#814)
NC_SWEEP_S = 30.0  # how often the tick looks for sessions that became not connected (#814)
# statuses a stop continuation (or a Devin re-arm) set; undone if no hook ever follows
STOP_BUSY_SRCS = frozenset({"stop:followup", "stop:block", "stop:rearm"})
TIMER_EXPIRIES = frozenset({"no_ack", "no_hook", "backstop"})  # expiries no hook caused
TAINTED_GENS_MAX = 16  # Devin prompts remembered as having started a background subagent
REARM_WINDOW_S = 3600.0  # the per-participant re-arm cap's window


@dataclass
class Cont:
    """An unconfirmed stop continuation (a parked Stop hook's follow-up, a Devin Stop block)."""

    participant_id: int
    created_at: float = 0.0
    acked_at: float | None = None  # the hook printed it (hook.ack)


class Engine:
    def __init__(
        self,
        store: Store,
        clock: Clock,
        cfg: Config,
        adapters: dict[str, Adapter],
        sinks: SinkRegistry | None = None,
        *,
        key: bytes | None = None,
        test_mode: bool = False,
    ):
        self.store = store
        self.clock = clock
        self.cfg = cfg
        self.adapters = adapters
        self.sinks = sinks or SinkRegistry()
        # batch-token HMAC key: random per broker start, memory only (§2)
        self.key = key or secrets.token_bytes(32)
        self.test_mode = test_mode
        self.attachments: Any = None  # files a room holds (files.py, §53); set once the broker is up
        # whether a session has a working routine wake (§49.17, #1060): its fire takes the place of the
        # parked notice. Set once the broker is up; nothing has one before
        self.routine_wakes: Callable[[int], bool] = lambda participant_id: False
        # whether a room's live call is speaking agents' @call lines (§52); set once the broker is up.
        # None, as in the engine tests, means voice is off everywhere.
        self.voice_on: Callable[[int], bool] | None = None
        self.parked: dict[int, str] = {}  # membership_id -> reason
        # A Stop wait its own side ended (Esc, a timeout in the harness) leaves no wake path until the
        # session's next hook (#449). The adapter's reason is kept even with nothing pending, so
        # Members says why an idle session is deaf. Memory only: a restart ends every connection.
        self.lost_stops: dict[int, str] = {}  # participant_id -> why it is not listening
        # Sessions held at an approval prompt that came while they were idle and listening (#1150): a
        # background subagent's (Claude Code names none, §49.9). Their listener stays open through it,
        # held like any session waiting on an approval, and the hold's end makes them idle again, not
        # busy, so what waited reaches the listener. Memory only: a restart ends every listener, and the
        # session's next hook settles its status.
        self.idle_holds: set[int] = set()
        # /wake (#137): membership_id -> the newest message id the person's ask covers
        self.wake_now: dict[int, int] = {}
        self.parked_since: dict[int, float] = {}  # membership_id -> when this parked spell began
        self._parked_at: dict[int, tuple[int, int]] = {}  # membership_id -> (room, participant) of its spell
        self.parked_escalated: set[int] = set()  # told the human about this parked spell (§8.5)
        # (membership_id, message_id): told the human this @mention is overdue while
        # its member isn't idle (busy, waiting on approval, offline; §20)
        self.stalled_told: set[tuple[int, int]] = set()
        # membership id -> the non-idle status the human was told about: one notice per busy stretch (#787)
        self.stalled_stretch: dict[int, str] = {}
        self.peer_marks: dict[int, int] = {}  # offered batch with chatter -> the boundary it was made at
        self.hook_acks: dict[int, tuple[str, float]] = {}  # batch_id -> (ack nonce, deadline)
        self.pull_deadlines: dict[int, float] = {}  # batch_id -> expiry (confirmation expected)
        self.ack_modes: dict[int, str] = {}  # participant_id -> test --ack mode
        self.continues: dict[int, Cont] = {}  # batch_id -> unconfirmed stop continuation
        self.wait_calls: dict[int, tuple[str, float]] = {}  # participant_id -> its last wait() PreToolUse
        self.background_waits: set[int] = set()  # returned batches whose task notification starts a turn
        self.pull_tool_use: dict[int, str] = {}  # batch_id -> the tool_use_id whose PostToolUse confirms it
        self.first_action: dict[int, int] = {}  # participant_id -> wake batch awaiting its first action
        # Devin: prompt ids (gens) that started a background subagent, per participant.
        # The subagent's hooks carry the prompt id it started in (F§6 5.2) and it can
        # outlive that prompt, so the taint is kept per gen, not only for the current one.
        # Memory only: a broker restart forgets it (the current prompt's flag is persisted).
        self.tainted_gens: dict[int, dict[str, float]] = {}
        self.rearm_log: dict[int, list[float]] = {}  # participant_id -> recent re-arm times
        self.rearm_busy: dict[int, float] = {}  # participant_id -> when a re-arm set it busy
        # Devin over HTTPS (#448): participant_id -> when its open wait()'s connection dropped; and the
        # sessions the tick then took offline for it, which any later hook brings back
        self.wait_drops: dict[int, float] = {}
        self.gone_by_drop: set[int] = set()
        # Not connected (#814, §49.14): the sessions the last sweep found with no wait open and nothing
        # heard for too long, so a change shows in Members without a message to carry it; and when the
        # sweep last ran. Memory only: the state itself is worked out from stored times and the open sinks.
        self.not_connected: set[int] = set()
        self.nc_swept_at: float = 0.0
        # Sessions the broker knows it gave the standing guidance in full (#543): at their join(), or in a
        # full SessionStart reminder. Only these may be given the pointer instead. Memory only, so a
        # restart (every upgrade) makes it unknown and the next reminder is full again; a session that
        # ended is dropped, because the same id can start over with an empty context.
        self.guidance_given: set[int] = set()
        # While a hook event is processed, evaluations are collected here and run
        # once its status and context are settled (see claim_for_hook).
        self._deferred: set[int] | None = None

    # ================================================================ helpers
    @property
    def d(self) -> Any:
        return self.cfg.delivery

    def now(self) -> float:
        return self.clock.now()

    def adapter(self, p: Participant) -> Adapter:
        return self.adapter_for(p.harness)

    def adapter_for(self, harness: str) -> Adapter:
        """The adapter of a ``harness`` session; see ``adapters.adapter_for``."""
        return adapter_for(self.adapters, harness)

    def token(self, b: Batch) -> str:
        return envelope.batch_token(self.key, b.id, b.membership_id)

    def parked_reason(self, membership_id: int) -> str | None:
        m = self.store.get_membership(membership_id) if self.lost_stops else None
        if m is not None and m.active and m.participant_id in self.lost_stops:
            p = self.store.get_participant(m.participant_id)
            # idle with no wait open: a session whose Stop hook is waiting again is listening
            if p is not None and p.active and p.status == "idle" and not self.sinks.parks_for(p.id):
                return self.lost_stops[m.participant_id]
        return self.parked.get(membership_id)

    def wakes_at(self, membership_id: int) -> float | None:
        """When the hold on unaddressed chatter (#137) lets this member's waiting messages wake
        it, for the member list; None when nothing waits on the hold. A quiet member (§50) has
        none for ordinary chatter; listening call lines have their own deadline (§52.1).
        Only for a member that such a wake would reach now: idle, not held or parked (no wake
        path: the Inspector says to poke it instead), in a
        room that isn't paused and has budget, and not already in its own wait() (which gets
        chatter without the hold)."""
        m = self.store.get_membership(membership_id)
        if m is None or not m.active or m.held or membership_id in self.parked:
            return None
        p = self.store.get_participant(m.participant_id)
        room = self.store.room_by_id(m.room_id)
        if p is None or room is None or room.paused or room.budget_spent:
            return None
        if self._voice_loop(room):
            return None  # only a person's message wakes this member now (#713): nothing waits on a hold
        sink = self.sinks.open_for(p.id, m.id)
        if not rules.is_idle(rules.effective_status(p.status, sink is not None)):
            return None
        if not rules.peer_ok(m.peer_batch_boundary, p.boundary_seq):
            return None
        return rules.chatter_wakes_at(
            self.store.pending_items(m.id),
            self._hold_s(sink),
            addressed_only=m.quiet,
            listening_call=m.listen_call_id if m.listen else None,
            room=room,
            listen_quiet_s=self.d.listen_quiet_s,
            listen_hold_s=self.d.listen_hold_s,
            listen_ask_s=self.d.listen_ask_s,
        )

    # the humans (DESIGN.md §32): the owner, and on a hosted broker everyone the owner added
    def _humans(self) -> list[str]:
        return [self.cfg.human_name] + [p.name for p in self.store.people()]

    def _whose(self) -> str:
        humans = self._humans()
        return f"{humans[0]}'s" if len(humans) == 1 else "people's"

    def _a_human(self) -> str:
        humans = self._humans()
        return humans[0] if len(humans) == 1 else "a person"

    def _snap(self, room_ids: Iterable[int]) -> list[Action]:
        return [Snapshot(r) for r in sorted(set(room_ids))]

    def _fit(
        self,
        items: list[Item],
        room: Room,
        m: Membership,
        *,
        peer_inline: bool,
        max_chars: int,
        item_limit: int | None = envelope.ITEM_LIMIT,
        shrink: bool = True,
    ) -> envelope.Fit:
        def fit_for(text: str) -> envelope.Fit:
            return envelope.fit_batch(
                items,
                room=room.name,
                recipient=m.screen_name,
                human_name=self.cfg.human_name,
                peer_inline=peer_inline,
                max_chars=max_chars,
                item_limit=item_limit,
                shrink=shrink,
                room_rules=text,
                listening=m.listen,
            )

        pending = m.rules_seen < room.rules_version
        if pending and room.rules_text:
            fit = fit_for(room.rules_text)
            # The first item is kept even at a tiny limit. Check the final frame too:
            # the rules are all-or-nothing, and an oversized frame must leave them unseen.
            preview = envelope.render_batch(
                fit.items,
                room=room.name,
                recipient=m.screen_name,
                human_name=self.cfg.human_name,
                token="x" * envelope.TOKEN_MAX,
                peer_inline=peer_inline,
                more=True,
                item_limit=item_limit,
                limits=fit.limits,
                room_rules=room.rules_text,
                listening=m.listen,
            )
            if len(preview) <= max_chars:
                return replace(fit, rules_version=room.rules_version)
        fit = fit_for("")
        return replace(fit, rules_version=room.rules_version if pending and not room.rules_text else 0)

    def _render(
        self,
        b: Batch,
        fit: envelope.Fit,
        room: Room,
        p: Participant,
        m: Membership,
        *,
        peer_inline: bool,
        item_limit: int | None = envelope.ITEM_LIMIT,
        more: bool = False,
        mark_seen: bool = True,
    ) -> str:
        text = envelope.render_batch(
            fit.items,
            room=room.name,
            recipient=m.screen_name,
            human_name=self.cfg.human_name,
            token=self.token(b),
            peer_inline=peer_inline,
            more=more,
            item_limit=item_limit,
            limits=fit.limits,
            room_rules=fit.room_rules,
            listening=m.listen,
        )
        if mark_seen and fit.rules_version:
            self.store.mark_rules_seen(m.id, fit.rules_version)
        # a stored file named by one of these messages: a short-lived link for this agent only,
        # added beside the text, never written into the message (§53)
        if self.attachments is not None and fit.items:
            notes = self.attachments.download_notes(fit.items, m.id, p.harness)
            if notes:
                text += "\n" + notes
        # a listening agent with call lines: whether it alone may answer a general question (§52.1)
        if m.listen and any(it.sender_kind == "meeting" for it in fit.items):
            text += "\n" + rules.listen_guidance(self._listeners(room, m))
        # a batch with call lines, while a person has voice on in the call: how an agent speaks (§52).
        # Said here and only here, so there is no tool parameter and no join text for it.
        if (
            self.voice_on is not None
            and any(it.sender_kind == "meeting" for it in fit.items)
            and self.voice_on(room.id)
        ):
            text += "\n" + VOICE_STYLE + "\n" + VOICE_HINT
        # each caller records ``chars=len(text)`` in the batch's ``offer`` event: what the agent
        # was handed, for ``switchboard report``'s characters by path (DESIGN.md §12.6, #275)
        return text

    def _listeners(self, room: Room, m: Membership) -> int:
        """Agents in the room listening to the call ``m`` listens to, ``m`` included (§52.1)."""
        return max(
            1,
            sum(
                1
                for x in self.store.room_memberships(room.id)
                if x.listen and x.listen_call_id == m.listen_call_id
            ),
        )

    def _rooms_of(self, participant_id: int) -> list[int]:
        return [m.room_id for m in self.store.participant_memberships(participant_id)]

    def _event(
        self,
        kind: str,
        *,
        room_id: int | None = None,
        membership_id: int | None = None,
        participant_id: int | None = None,
        **data: Any,
    ) -> None:
        self.store.add_event(
            kind, room_id=room_id, membership_id=membership_id, participant_id=participant_id, data=data
        )

    def _ctx(self, m: Membership) -> tuple[Participant, Room] | None:
        p = self.store.get_participant(m.participant_id)
        room = self.store.room_by_id(m.room_id)
        if p is None or room is None or not p.active:
            return None
        return p, room

    # ============================================================== evaluate
    def evaluate(self, membership_id: int) -> list[Action]:
        """Decide whether anything goes out to one member now (§8.2)."""
        if self._deferred is not None:
            self._deferred.add(membership_id)
            return []
        out = self._evaluate(membership_id)
        self._track_parked(membership_id)
        return out

    def _track_parked(self, membership_id: int) -> None:
        """Keep when a member's parked spell began (the watchdog's parked escalation), and
        write a ``parked``/``unparked`` event at each edge (``switchboard report``, §12.6)."""
        if membership_id in self.parked:
            if membership_id not in self.parked_since:
                self.parked_since[membership_id] = self.now()
                m = self.store.get_membership(membership_id)
                if m is not None:
                    self._parked_at[membership_id] = (m.room_id, m.participant_id)
                    self._event(
                        "parked",
                        room_id=m.room_id,
                        membership_id=membership_id,
                        participant_id=m.participant_id,
                        reason=self.parked[membership_id],
                    )
        else:
            since = self.parked_since.pop(membership_id, None)
            self.parked_escalated.discard(membership_id)
            where = self._parked_at.pop(membership_id, None)
            if since is not None and where is not None:
                self._event(
                    "unparked",
                    room_id=where[0],
                    membership_id=membership_id,
                    participant_id=where[1],
                    seconds=round(self.now() - since, 1),
                )

    def _unpark(self, membership_id: int) -> None:
        self.parked.pop(membership_id, None)
        self._track_parked(membership_id)

    def _evaluate(self, membership_id: int) -> list[Action]:
        m = self.store.get_membership(membership_id)
        if m is None or not m.active:
            self.parked.pop(membership_id, None)
            return []
        ctx = self._ctx(m)
        if ctx is None:
            return []
        p, _ = ctx
        room = self.store.refill_budget(m.room_id)
        sink = self.sinks.open_for(p.id, m.id)
        eff = rules.effective_status(p.status, sink is not None)
        was = self.parked.pop(m.id, None)
        out: list[Action] = []

        def unparked() -> list[Action]:
            return [Snapshot(room.id)] if was is not None else []

        if room.paused or m.held or eff in ("waiting-approval", "offline"):
            return unparked()
        if self.store.inflight_offer(m.id):
            if was is not None:
                self.parked[m.id] = was  # unchanged until the offer settles
            return []
        pending = self.store.pending_items(m.id)
        if not pending:
            return unparked()
        adapter = self.adapter(p)
        caps = adapter.caps(p)
        # A held Stop hook stubs peer text (#548): cap by that stub, not the inline line.
        peers_stubbed = sink is not None and sink.kind == "park" and sink.path not in caps.inline_paths
        rel = rules.releasable(
            pending,
            room=room,
            eff=eff,
            peer_batch_boundary=m.peer_batch_boundary,
            boundary_seq=p.boundary_seq,
            now=self.now(),
            quiet_s=self.d.quiet_s,
            max_hold_s=self.d.max_hold_s,
            batch_max_msgs=self.d.batch_max_msgs,
            max_chars=min(self.d.batch_max_chars, caps.ctx_max_chars),
            hold_s=self._hold_s(sink),
            wake_now=self._wake_now(m.id, pending),
            peers_stubbed=peers_stubbed,
            addressed_only=m.quiet,
            listening_call=m.listen_call_id if m.listen else None,
            listen_quiet_s=self.d.listen_quiet_s,
            listen_hold_s=self.d.listen_hold_s,
            listen_ask_s=self.d.listen_ask_s,
            voice_loop=self._voice_loop(room),
        )
        if rel is None:
            unread = rules.unread_stubs(pending) if sink is not None and sink.kind == "wait" else []
            if unread and sink is not None:
                # A wait() takes an @mention or a reply announced as "not shown here" and
                # never read (unaddressed chatter does not, #548): a pull like read() (whole
                # texts, not counted), so a wait loop that skipped the read() can't sit on
                # them until its timeout (the read-first rule, §24).
                ids = set(unread)
                pull = Release(
                    items=tuple(i for i in pending if i.message_id in ids),
                    kind="pull",
                    counted=False,
                    reason="unread",
                )
                return self._fill_sink(p, m, room, pull, sink, pending) + unparked()
            if rules.budget_blocked(
                pending,
                room=room,
                eff=eff,
                peer_batch_boundary=m.peer_batch_boundary,
                boundary_seq=p.boundary_seq,
                addressed_only=m.quiet,
                listening_call=m.listen_call_id if m.listen else None,
            ):
                out += self._budget_exhausted(room)
            return out + unparked()
        route = adapter.route(p, rel, sink, self.now())
        if route.kind == "sink" and sink is not None:
            out += self._fill_sink(p, m, room, rel, sink, pending)
            out += unparked()
        elif route.kind == "none" and not adapter.parkable:
            # a cloud agent is pull only by design (§8.5, §49.16): what waits for it is unread, never parked
            out += unparked()
        elif route.kind == "none":
            reason = route.reason or "no wake path"
            self.parked[m.id] = reason
            if was != reason:
                out.append(Snapshot(room.id))
        else:  # pull: the next hook / tool call claims it; defer: re-evaluated later
            out += unparked()
        return out

    def _hold_s(self, sink: Sink | None) -> float:
        """The hold on unaddressed chatter (#137) is for wakes that start a turn. An agent already
        in its own wait() call asked for messages: holding them would only time the call out,
        and the agent's next wait() costs as much as the delivery would have."""
        return 0.0 if sink is not None and sink.kind == "wait" else self.d.unaddressed_hold_s

    def _wake_now(self, membership_id: int, pending: list[Item]) -> bool:
        """``/wake`` (#137) covers the chatter that was waiting when the person asked, and holds
        until that has gone out: a busy agent gets it at its next idle moment. Chatter that
        arrives after the ask waits on the hold as usual, so the ask can't outlive its messages."""
        mark = self.wake_now.get(membership_id)
        if mark is None:
            return False
        if not any(d.prio == 0 and d.notified_at is None and d.message_id <= mark for d in pending):
            del self.wake_now[membership_id]
            return False
        return True

    def evaluate_participant(self, participant_id: int) -> list[Action]:
        out: list[Action] = []
        for m in self.store.participant_memberships(participant_id):
            out += self.evaluate(m.id)
        return out

    def evaluate_room(self, room_id: int) -> list[Action]:
        out: list[Action] = []
        for m in self.store.room_memberships(room_id):
            out += self.evaluate(m.id)
        return out

    # ------------------------------------------------------------ offer paths
    def _count_listening(self, m: Membership, rel: Release) -> list[Action]:
        """Charge listening offers, not explicit pulls or ordinary chatter/priority wakes (§52.1)."""
        if not m.listen or not rel.listen_wake:
            return []
        if not self.store.count_listen_wake(m.id, self.d.listen_max_wakes):
            return []
        self._event("listen_cap", room_id=m.room_id, membership_id=m.id, call_id=m.listen_call_id)
        return [
            Notice(
                m.room_id,
                "info",
                f"{m.screen_name} stopped listening: listening wake cap reached for this call",
            ),
            Snapshot(m.room_id),
        ]

    def _after_counted(self, room_id: int) -> list[Action]:
        room = self.store.room_by_id(room_id)
        if room is not None and room.budget_spent:
            return self._budget_exhausted(room)
        return []

    def _budget_exhausted(self, room: Room) -> list[Action]:
        if not self.store.mark_budget_notice(room.id, room.budget_window_start):
            return []
        self._event("budget_exhausted", room_id=room.id, window=room.budget_window_start)
        return [
            Notice(
                room.id,
                "warn",
                f"the wake budget for this hour is used up: agents now wake only for "
                f"{self._whose()} messages. Raise it with /budget <n> in the web UI.",
            ),
            Snapshot(room.id),
        ]

    def _fill_sink(
        self, p: Participant, m: Membership, room: Room, rel: Release, sink: Sink, pending: list[Item]
    ) -> list[Action]:
        """A wait() call returns the release (plus any notified stubs: wait is a pull path)."""
        if sink.kind == "park":
            return self._fill_park(p, m, room, rel, sink)
        chosen = {i.message_id for i in rel.items}
        extra = [i for i in pending if i.notified_at is not None and i.message_id not in chosen]
        caps = self.adapter(p).caps(p)
        max_chars = min(self.d.batch_max_chars, caps.ctx_max_chars)
        items = rules.cap(list(rel.items) + rules.human_first(extra), self.d.batch_max_msgs, max_chars)
        # a wait() result is a tool result: texts are shown whole, never cut
        fit = self._fit(items, room, m, peer_inline=True, max_chars=max_chars, item_limit=None, shrink=False)
        items = list(fit.items)
        b = self.store.create_batch(
            m.id,
            path=sink.path,
            kind=rel.kind,
            wake_kind="wait_return" if rel.kind == "wake" else None,
            wake_reason=rel.reason,
            counted=rel.counted,
            items=envelope.inline_flags(items, True, fit.partial),
        )
        if rel.kind != "pull":  # announced items pulled back (§24) use no peer batch
            self._mark_peer(b, p, items)
        self.store.mark_posted(b.id)
        text = self._render(b, fit, room, p, m, peer_inline=True, item_limit=None)
        sink.batch_id = b.id
        if sink.meta.get("background"):
            self.background_waits.add(b.id)
        tu = sink.meta.get("tool_use_id")
        if isinstance(tu, str):
            self.pull_tool_use[b.id] = tu  # Devin: only this call's PostToolUse confirms it
        out: list[Action] = [
            self._close_sink(
                sink, {"status": "messages", "text": text, "batch_id": b.id, "count": len(items)}, "filled"
            )
        ]
        self._event(
            "offer",
            room_id=room.id,
            membership_id=m.id,
            participant_id=p.id,
            batch_id=b.id,
            path=b.path,
            n=len(items),
            counted=rel.counted,
            chars=len(text),
            ids=_ids(items),
        )
        out += self._arm_pull(b, p)
        if rel.counted:
            out += self._count_listening(m, rel)
            out += self._after_counted(room.id)
        out.append(Snapshot(room.id))
        return out

    def _fill_park(self, p: Participant, m: Membership, room: Room, rel: Release, sink: Sink) -> list[Action]:
        """A parked Stop hook returns a wake batch as its follow-up (§9.4, §49.4): the next
        user message, so peer text is a stub. Counted as a ``stop_cont`` wake; confirmed by the
        hook's ack plus the next hook."""
        caps = self.adapter(p).caps(p)
        inline = sink.path in caps.inline_paths
        fit = self._fit(
            list(rel.items),
            room,
            m,
            peer_inline=inline,
            max_chars=min(self.d.batch_max_chars, caps.ctx_max_chars),
        )
        items = list(fit.items)
        b = self.store.create_batch(
            m.id,
            path=sink.path,
            kind=rel.kind,
            wake_kind="stop_cont",
            wake_reason=rel.reason,
            counted=rel.counted,
            items=envelope.inline_flags(items, inline, fit.partial),
        )
        self._mark_peer(b, p, items)
        self.store.mark_posted(b.id)
        text = self._render(b, fit, room, p, m, peer_inline=inline)
        ack = self._continue(b, p)
        sink.batch_id = b.id
        out: list[Action] = [
            self._close_sink(
                sink,
                {"status": "messages", "text": text, "batch_id": b.id, "ack": ack, "count": len(items)},
                "filled",
            )
        ]
        self._event(
            "offer",
            room_id=room.id,
            membership_id=m.id,
            participant_id=p.id,
            batch_id=b.id,
            path=b.path,
            n=len(items),
            counted=rel.counted,
            chars=len(text),
            ids=_ids(items),
        )
        # the follow-up starts a turn: busy until a hook says otherwise
        self._set_status_quiet(p, "busy", "stop:followup")
        if rel.counted:
            out += self._count_listening(m, rel)
            out += self._after_counted(room.id)
        out += self._snap(self._rooms_of(p.id))
        return out

    def _mark_peer(self, b: Batch, p: Participant, items: Iterable[Item]) -> None:
        """A wake batch carrying peer chatter uses this turn boundary's one peer
        batch (§8.2) once it is *confirmed*: an offer that expires (a lost frame,
        a failed turn/start) must not leave the chatter waiting for a boundary
        that may never come (never lose a wake)."""
        if any(i.prio == 0 for i in items):
            self.peer_marks[b.id] = p.boundary_seq

    def _continue(self, b: Batch, p: Participant) -> str:
        """Arm a stop continuation: the hook must ack it, then the session's next hook confirms it."""
        ack = secrets.token_hex(16)
        self.hook_acks[b.id] = (ack, self.now() + self.d.hook_ack_s)
        self.continues[b.id] = Cont(participant_id=p.id, created_at=self.now())
        return ack

    def _set_status_quiet(self, p: Participant, status: str, src: str) -> None:
        """A status change decided inside an evaluation (no re-evaluation from here)."""
        cur = self.store.get_participant(p.id)
        if cur is None or cur.status == status or cur.status in ("waiting-approval", "offline"):
            return
        before, after = self.store.set_status(p.id, status, src)
        self._event("status", participant_id=p.id, frm=before.status, to=after.status, src=src)

    def _arm_pull(self, b: Batch, p: Participant) -> list[Action]:
        """How a pull batch (wait/read/say) will be confirmed (§8.7, §9.6)."""
        ack = self.adapter(p).pull_ack(p, self.ack_modes.get(p.id))
        if ack == "immediate":
            return self.on_confirm(b.id, f"{p.harness}:immediate")
        if ack == "never" or (ack == "hooks" and p.hooks_seen_at is not None):
            self.pull_deadlines[b.id] = self.now() + self.d.pull_ack_s
        # next_call, or no hooks ever seen: the member's next switchboard call confirms it
        return []

    # ========================================================== confirmation
    def on_confirm(self, batch_id: int, evidence: str) -> list[Action]:
        self.hook_acks.pop(batch_id, None)
        self.pull_deadlines.pop(batch_id, None)
        self.pull_tool_use.pop(batch_id, None)
        self.background_waits.discard(batch_id)
        self.continues.pop(batch_id, None)
        peer_mark = self.peer_marks.pop(batch_id, None)
        b = self.store.confirm_batch(batch_id, evidence)
        if b is None:
            return []
        m = self.store.get_membership(b.membership_id)
        if m is None:
            return []  # pragma: no cover - membership rows are deleted only with a room without members (§28)
        if peer_mark is not None:
            self.store.mark_peer_batch(m.id, peer_mark)
        self._event(
            "confirm",
            room_id=m.room_id,
            membership_id=m.id,
            participant_id=m.participant_id,
            batch_id=b.id,
            evidence=evidence,
        )
        return self.evaluate(m.id) + [Snapshot(m.room_id)]

    def on_expire(self, batch_id: int, reason: str) -> list[Action]:
        """An offer failed: its deliveries go back to pending."""
        self.hook_acks.pop(batch_id, None)
        self.pull_deadlines.pop(batch_id, None)
        self.pull_tool_use.pop(batch_id, None)
        self.background_waits.discard(batch_id)
        self.peer_marks.pop(batch_id, None)
        cont = self.continues.pop(batch_id, None)
        cur = self.store.get_batch(batch_id)
        if cur is None or cur.state != "offered":
            if cont is not None and reason in TIMER_EXPIRIES:
                # cancelled meanwhile (a removal or leave of that room): the busy it set still goes
                return self._undo_stop_busy(cont.participant_id, cont.created_at, f"expired:{reason}")
            return []
        b = self.store.expire_batch(batch_id, reason)
        if b is None:
            return []  # pragma: no cover - checked offered just above, in this same synchronous call
        m = self.store.get_membership(b.membership_id)
        if m is None:
            return []  # pragma: no cover - membership rows are deleted only with a room without members (§28)
        self._event(
            "expire",
            room_id=m.room_id,
            membership_id=m.id,
            participant_id=m.participant_id,
            batch_id=b.id,
            path=b.path,
            reason=reason,
        )
        out: list[Action] = []
        if cont is not None and reason in TIMER_EXPIRIES:
            # the continuation set the member busy; with no hook since, no turn ran
            # (an expiry a hook caused leaves the status to that hook). Set idle
            # before publishing the miss count, which readers use to observe expiry.
            out += self._undo_stop_busy(m.participant_id, cont.created_at, f"expired:{reason}")
        return out + self.evaluate(m.id) + [Snapshot(m.room_id)]

    def _undo_stop_busy(self, participant_id: int, since: float, src: str) -> list[Action]:
        """A stop continuation or re-arm set the member busy (a turn should start).
        If no hook of the session came after ``since``, no turn ran: back to idle,
        so the member shows parked instead of busy for good."""
        p = self.store.get_participant(participant_id)
        if p is None or not p.active or p.status != "busy" or p.status_src not in STOP_BUSY_SRCS:
            return []
        if p.hooks_seen_at is not None and p.hooks_seen_at > since:
            return []
        return self.set_status(p, "idle", src, bump=True)

    def expire_pull_batches(
        self,
        participant_id: int,
        reason: str,
        *,
        before: float | None = None,
        paths: Iterable[str] = PULL_PATHS,
    ) -> list[Action]:
        """Unconfirmed wait/read/say answers of this participant go back to pending."""
        out: list[Action] = []
        paths = frozenset(paths)
        for m in self.store.participant_memberships(participant_id):
            for b in self.store.offered_batches(m.id, paths):
                if before is not None and b.created_at >= before:
                    continue
                out += self.on_expire(b.id, reason)
        return out

    def before_call(self, p: Participant) -> list[Action]:
        """An agent.* call is evidence that earlier pull answers reached the model
        when there is no hook to say so (``pull_ack`` ``next_call``; hook-less sessions).
        It also confirms the session's acked stop continuations (``_call_confirms``)."""
        out = self._call_confirms(p)
        ack = self.adapter(p).pull_ack(p, self.ack_modes.get(p.id))
        if ack in ("immediate", "never") or (ack == "hooks" and p.hooks_seen_at is not None):
            return out
        for m in self.store.participant_memberships(p.id):
            for b in self.store.offered_batches(m.id, PULL_PATHS):
                out += self.on_confirm(b.id, "next_call")
        return out

    def _call_confirms(self, p: Participant) -> list[Action]:
        """A tool call from the session after a stop continuation was acked (printed
        by its hook) is the continuation's turn running: confirm it now, as the
        session's next hook would (§8.7). Without this a Cursor follow-up (no pre-tool
        hook) stays offered until the postToolUse *after* the agent's first call, so
        that call, say pass(), would come before its stubs were pending: never refused
        by the read-first rule, and a read() would find nothing (§24). A human prompt
        in between expires the continuation first (its hook comes before the turn).
        Not for a harness whose hook runs before each tool call (Antigravity CLI)."""
        out: list[Action] = []
        if not self.adapter(p).call_confirms_continue:
            return out
        now = self.now()
        for bid, c in list(self.continues.items()):
            if c.participant_id != p.id or c.acked_at is None:
                continue
            b = self.store.get_batch(bid)
            if b is None or b.state != "offered":
                continue
            self.store.set_batch_times(bid, turn_start_at=now, first_action_at=now)
            self._event("first_action", participant_id=p.id, batch_id=bid)
            out += self.on_confirm(bid, "agent_call")
        return out

    def check_token(self, participant_id: int, batch_id: int, mac: str) -> Batch | None:
        b = self.store.get_batch(batch_id)
        if b is None:
            return None
        m = self.store.get_membership(b.membership_id)
        if m is None or m.participant_id != participant_id:
            return None
        if not envelope.check_token(self.key, mac, b.id, m.id):
            return None
        return b

    def on_hook_ack(self, batch_id: int, ack: str) -> list[Action]:
        want = self.hook_acks.get(batch_id)
        if want is None or not isinstance(ack, str) or not hmac.compare_digest(want[0], ack):
            return []
        cont = self.continues.get(batch_id)
        if cont is not None:
            # a stop continuation was printed; the session's next hook confirms it (§8.7)
            self.hook_acks.pop(batch_id, None)
            cont.acked_at = self.now()
            return []
        return self.on_confirm(batch_id, "hook_ack")

    # ============================================================ rate limit
    def check_say(self, p: Participant, m: Membership, reply_to: Message | None) -> float | None:
        """The rate limit on say() (§8.4): None if the say may go ahead, else the
        seconds until it may (and a ``rate_limited`` event). Replying to the
        human, or to a message that @mentions the sender, is exempt, as is a
        member with priority items in context it hasn't answered yet. A refused
        say is queued by ``AgentService.say`` and posted when the limit allows."""
        exempt = rules.rate_limit_exempt(
            reply_to_kind=reply_to.sender_kind if reply_to is not None else None,
            reply_to_mentions=reply_to.mentions if reply_to is not None else (),
            sender_name=m.screen_name,
            unhandled_priority=self.store.unhandled_priority(m.id),
        )
        retry = rules.check_rate_limit(p.last_say_at, self.now(), self.d.rate_limit_s, exempt)
        if retry is not None:
            self._event(
                "rate_limited",
                room_id=m.room_id,
                membership_id=m.id,
                participant_id=p.id,
                retry_after_s=retry,
            )
        return retry

    def reply_taken(self, m: Membership, reply_to: int | None) -> list[tuple[Item, Answer]]:
        """Taking turns on a person's message that names nobody (§8.8): empty if the say may go ahead,
        else each question it answers with the other agent's earlier answer to it, oldest first. A say
        is held only when it can be nothing but a second answer: every question it answers
        (``rules.questions_answered``) has been answered by another agent already, so a question nobody
        has answered yet leaves the say free. Reads only."""
        taken = []
        for q in rules.questions_answered(self.store.in_context_items(m.id), reply_to):
            a = rules.reply_taken(q, m.screen_name, self.store.answers_to(m.room_id, q.message_id, m.id))
            if a is None:
                return []
            taken.append((q, a))
        return taken

    def _owed(self, m: Membership) -> list[Item]:
        """What this member still owes in its room (#542).

        Open delivery state (§8.5) and, for a person's message that names nobody, the
        take-turns answer (``reply_taken``, §8.8). The rule stays pure; this gathers the
        answers the way ``reply_taken`` does.
        """
        owed: list[Item] = []
        for item in self.store.reached_items(m.id):
            answers = (
                self.store.answers_to(m.room_id, item.message_id, m.id)
                if rules.is_unaddressed_question(item)
                else ()
            )
            if rules.still_owed(item, m.screen_name, answers):
                owed.append(item)
        return owed

    def _waiting(self, m: Membership) -> list[tuple[Item, str]]:
        """This member's own messages an addressee still has open (#542).

        One entry per addressee. Open is ``waiting_on`` (``still_owed`` on that
        addressee's delivery): an @mention of them, or a reply to their message,
        that reached them and is not handled. A person's message that names nobody
        is not addressed to one member. The answers are gathered the way
        ``reply_taken`` does, and only for that case.
        """
        waiting: list[tuple[Item, str]] = []
        for item, name in self.store.reached_by_others(m.room_id, m.id):
            answers = (
                self.store.answers_to(m.room_id, item.message_id, item.membership_id)
                if rules.is_unaddressed_question(item)
                else ()
            )
            if rules.waiting_on(item, name, answers):
                waiting.append((item, name))
        return waiting

    def _open_lines(self, m: Membership, *, skip: Iterable[int] = ()) -> str:
        """The still-owed and waiting lines for a ``read()`` of this room (#542).

        Ids this read just returned are left out of the owed line: they were shown
        a moment ago. Both lines are ids, names and ages, never message text.
        """
        skip_ids = set(skip)
        owed = [(None, i) for i in self._owed(m) if i.message_id not in skip_ids]
        waiting = [(None, item, name) for item, name in self._waiting(m)]
        return envelope.still_on_note(owed, self.now()) + envelope.waiting_on_note(waiting, self.now())

    def hold_reply(self, p: Participant, m: Membership, taken: list[tuple[Item, Answer]]) -> None:
        """A say was held for these answers (``reply_taken``): nothing is posted. The questions count as
        handled for this member, as a ``pass()`` would make them: it was shown the answer, and a question
        another agent has answered is not re-delivered as unanswered when its turn ends (§8.5). Writes a
        ``reply_taken`` event. What to do next is the agent's: pass(), or say it again with ``since``."""
        question, answer = taken[0]
        self.store.handle_items(m.id, [q.message_id for q, _ in taken])
        self._event(
            "reply_taken",
            room_id=m.room_id,
            membership_id=m.id,
            participant_id=p.id,
            question=question.message_id,
            answer=answer.message_id,
            by=answer.sender,
        )

    def check_pass(self, p: Participant, m: Membership) -> list[int]:
        """The read-first rule (§24): [] if pass() may go ahead, else the ids of peer
        messages this member saw only as "call read()" stubs (and a ``pass_refused``
        event). Unaddressed chatter stubs are not in that list (#548). A refusal is
        no answer: nothing is handled and the watchdog goes on. read() always shows
        every such item (they are pending), so it can't wedge."""
        ids = rules.unread_stubs(self.store.pending_items(m.id))
        if ids:
            self._event(
                "pass_refused",
                room_id=m.room_id,
                membership_id=m.id,
                participant_id=p.id,
                reason="read_first",
                n=len(ids),
                ids=ids[:20],
            )
        return ids

    # ================================================================= pulls
    def pull(
        self, p: Participant, m: Membership, path: str, limit: int, *, before_id: int | None = None
    ) -> tuple[str, int | None, int, bool, list[Action]]:
        """read()/say() answer: every pending item (notified stubs too), oldest first.

        Returns (text, batch_id, count, more, actions). A ``read()`` also names what
        is still owed in the room and what this member is waiting on someone else to
        handle (#542): ids, names and ages, no message text. Ids this read just
        returned are left off the owed line.
        """
        out: list[Action] = []
        if path == "read":
            # a newer read() takes back earlier unconfirmed answers: never skip
            out += self.expire_pull_batches(p.id, "newer_read")
        room = self.store.room_by_id(m.room_id)
        assert room is not None
        pending = self.store.pending_items(m.id)
        if before_id is not None:
            pending = [i for i in pending if i.message_id < before_id]
        limit = max(1, min(int(limit), MAX_READ))
        items, more = rules.pull_items(pending, limit)
        if not items:
            text = envelope.batch_header(room.name, self.cfg.human_name, 0, 0, 0)
            # nothing new: name what is still open, without its text (#542). A say()'s unread
            # and a history page (before_id) stay as they were.
            if path == "read" and before_id is None:
                text += self._open_lines(m)
            return text, None, 0, False, out
        # whole texts, up to pull_max_chars rendered; the rest is "more"
        fit = self._fit(
            items, room, m, peer_inline=True, max_chars=self.d.pull_max_chars, item_limit=None, shrink=False
        )
        items, more = list(fit.items), more or fit.more
        b = self.store.create_batch(
            m.id, path=path, kind="pull", items=envelope.inline_flags(items, True, fit.partial)
        )
        self.store.mark_posted(b.id)
        text = self._render(b, fit, room, p, m, peer_inline=True, item_limit=None, more=more)
        # the messages just returned are the result; what else is still open follows them (#542).
        # A say()'s unread and a history page (before_id) stay as they were.
        if path == "read" and before_id is None:
            note = self._open_lines(m, skip=(i.message_id for i in items))
            if note:
                text += "\n" + note.lstrip()
        self._event(
            "offer",
            room_id=room.id,
            membership_id=m.id,
            participant_id=p.id,
            batch_id=b.id,
            path=path,
            n=len(items),
            counted=False,
            chars=len(text),
            ids=_ids(items),
        )
        out += self._arm_pull(b, p)
        out.append(Snapshot(room.id))
        return text, b.id, len(items), more, out

    # ================================================================= sinks
    def open_wait(
        self, p: Participant, m: Membership, wait_id: str, timeout_s: float, conn_id: int | None = None
    ) -> tuple[Sink, list[Action]]:
        """A wait() call: supersede older sinks, expire unconfirmed pulls, open, evaluate."""
        out: list[Action] = []
        for old in self.sinks.for_participant(p.id):
            out.append(
                self._close_sink(
                    old,
                    {
                        "status": "superseded",
                        "text": "[switchboard] this wait() was replaced by a newer wait() call.",
                    },
                    "superseded",
                )
            )
        out += self.expire_pull_batches(p.id, "superseded")
        now = self.now()
        sink = self.sinks.open(
            participant_id=p.id,
            membership_id=m.id,
            room_id=m.room_id,
            kind="wait",
            path="wait",
            wait_id=wait_id,
            opened_at=now,
            deadline=now + float(timeout_s),
            conn_id=conn_id,
        )
        self.wait_drops.pop(p.id, None)  # it called wait() again: it is alive (#448)
        out += self.touch(p)
        pre = self.wait_calls.pop(p.id, None)
        if pre is not None and now - pre[1] <= WAIT_PRE_FRESH_S:
            sink.meta["tool_use_id"] = pre[0]  # the PreToolUse of this very wait() call (Devin)
        # Each new wait() is a turn boundary for peer batches: an agent that
        # loops wait() inside one prompt (Claude when idle, Devin's wait loop)
        # would otherwise get one chatter batch per prompt and then only
        # timeouts. Wakes stay bounded by the budget and the loop guard.
        sink_status = self.adapter(p).sink_status
        if sink_status or p.hooks_seen_at is None:
            # status is inferred from sinks
            self.store.set_status(p.id, "idle" if sink_status else p.status, "sink", bump_boundary=True)
        else:
            self.store.bump_boundary(p.id)
        out += self.evaluate(m.id)
        out.append(Snapshot(m.room_id))
        return sink, out

    def open_park(
        self, p: Participant, ev: HookEvent, secs: float, conn_id: int | None = None
    ) -> tuple[Sink, list[Action]]:
        """A Stop hook parks (§9.4, §49.4): one live park per session (an older one resolves with
        no continuation), serving every room of the session. The engine fills it with the first
        wake batch that is due."""
        out: list[Action] = []
        for old in self.sinks.parks_for(p.id):
            out.append(self._close_sink(old, None, "superseded"))
        ms = self.store.participant_memberships(p.id)
        now = self.now()
        m = ms[0]
        sink = self.sinks.open(
            participant_id=p.id,
            membership_id=m.id,
            room_id=m.room_id,
            kind="park",
            path="stop_followup",
            wait_id=f"park-{secrets.token_hex(4)}",
            opened_at=now,
            deadline=now + float(secs),
            conn_id=conn_id,
        )
        self._event("park", participant_id=p.id, secs=round(float(secs), 1))
        out += self.touch(p)
        out += self.evaluate_participant(p.id)
        return sink, out + self._snap(m2.room_id for m2 in ms)

    def release_parks(self, participant_id: int, reason: str) -> list[Action]:
        """Open parks of this session resolve with no continuation (``{}``)."""
        return [self._close_sink(s, None, reason) for s in self.sinks.parks_for(participant_id)]

    def close_for_restart(self) -> list[Action]:
        """End open waits and parks without offering or confirming any message (§15)."""
        return [self._close_sink(s, {"status": "restarting"}, "restart") for s in self.sinks.open_sinks()]

    def _close_sink(self, sink: Sink, result: dict[str, Any] | None, reason: str) -> Action:
        s = self.sinks.close(sink.id, result, reason)
        if s is not None:
            p = self.store.get_participant(s.participant_id)
            if p is not None and p.active:
                # a wait that ends (its round, or its connection) is the last time it was there (#814)
                self.store.update_participant(p.id, last_seen=self.now())
            if p is not None and self.adapter(p).sink_status and p.status == "idle" and p.active:
                self.store.set_status(p.id, "busy", "sink")
        return ResolveSink(sink.id, result or {"status": "cancelled"})

    def sink_timeout(self, sink_id: int) -> list[Action]:
        s = self.sinks.get(sink_id)
        if s is None or not s.open:
            return []
        room = self.store.room_by_id(s.room_id)
        name = room.name if room else "?"
        if room is not None and room.paused:
            res = {"status": "paused", "text": paused_text(room)}
        else:
            secs = int(round(s.deadline - s.opened_at))
            text = f"[switchboard] {name}: no new messages within {secs} s."
            # an open wait() takes unread stubs (``_evaluate``), except while a hold, a pause, an
            # approval prompt or another offer keeps it from filling: then say so (§24)
            unread = rules.unread_stubs(self.store.pending_items(s.membership_id))
            if unread:
                text += envelope.unread_note(name, len(unread))
            res = {"status": "timeout", "text": text}
        return [self._close_sink(s, res, res["status"]), Snapshot(s.room_id)]

    def unwait(self, p: Participant, wait_id: str) -> list[Action]:
        """The harness cancelled a wait(): close it, and take back anything it was given."""
        s = self.sinks.find_wait(p.id, wait_id)
        out: list[Action] = []
        if s is None:
            return out
        if s.open:
            out.append(self._close_sink(s, {"status": "cancelled"}, "unwait"))
        if s.batch_id is not None:
            out += self.on_expire(s.batch_id, "unwait")
        out += self.evaluate(s.membership_id)
        out.append(Snapshot(s.room_id))
        return out

    def wait_dropped(self, p: Participant) -> list[Action]:
        """A wait() was cancelled, which is what its connection dropping looks like to the broker. For
        a harness whose agent is gone when that happens and it doesn't call again (``Adapter.
        wait_drop_means_gone``), start the clock: the tick takes it offline unless it calls or sends
        a hook first (#448). Its membership stays, and any later hook brings it back."""
        if self.adapter(p).wait_drop_means_gone():
            self.wait_drops[p.id] = self.now()
        return []

    # ================================================== not connected (#814, §49.14)
    def not_connected_for(self, participant_id: int, status: str, heard_at: float | None) -> float | None:
        """When the session was last heard from, if it is not connected: no wait open (``rules.
        not_connected_since`` has the numbers). The one place that joins stored times to the open sinks."""
        return rules.not_connected_since(
            status, heard_at, self.sinks.open_for(participant_id) is not None, self.now()
        )

    def not_connected_since(self, p: Participant) -> float | None:
        return self.not_connected_for(p.id, p.status, rules.heard_at(p.last_seen, p.last_say_at))

    def touch(self, p: Participant) -> list[Action]:
        """A call from the session, or a wait of its opening or closing: proof it is there. Stored at most
        every ``TOUCH_MIN_S`` (a hook already writes ``last_seen``). Clears not connected at once."""
        now = self.now()
        was = p.id in self.not_connected
        if not was and p.last_seen is not None and now - p.last_seen < TOUCH_MIN_S:
            return []
        self.store.update_participant(p.id, last_seen=now)
        return self._connected_again(p.id) if was else []

    def _connected_again(self, participant_id: int) -> list[Action]:
        self.not_connected.discard(participant_id)
        return self._snap(m.room_id for m in self.store.participant_memberships(participant_id))

    def not_connected_end_days(self) -> int:
        """The admin's setting: days not connected before a session is ended; 0 is never."""
        raw = self.store.setting_get(rules.NOT_CONNECTED_END_KEY)
        try:
            return rules.clamp_end_days(int(raw)) if raw is not None else rules.NOT_CONNECTED_END_DAYS
        except ValueError:
            return rules.NOT_CONNECTED_END_DAYS

    def not_connected_sweep(self, now: float) -> list[Action]:
        """Every ``NC_SWEEP_S``: show who just became not connected or connected again (Members changes
        by time, not by a message), and end a session that has been not connected for the admin's days,
        the way a removal ends it: it joins again (#814)."""
        if now - self.nc_swept_at < NC_SWEEP_S:
            return []
        self.nc_swept_at = now
        out: list[Action] = []
        end_days = self.not_connected_end_days()
        current: dict[int, float] = {}
        for p in self.store.joined_participants():
            since = self.not_connected_since(p)
            if since is None:
                continue
            if rules.not_connected_expired(since, now, end_days):
                out += self._end_not_connected(p, end_days)
                continue
            current[p.id] = since
        changed = set(current) ^ self.not_connected
        self.not_connected = set(current)
        for pid in sorted(changed):
            out += self._snap(m.room_id for m in self.store.participant_memberships(pid))
        return out

    def _end_not_connected(self, p: Participant, days: int) -> list[Action]:
        out: list[Action] = []
        self.not_connected.discard(p.id)
        for m in self.store.end_participant(p.id, "not_connected"):
            out += self.on_membership_ended(m.id, "not_connected")
            out.append(
                Notice(
                    m.room_id,
                    "info",
                    f"{m.screen_name} was removed: not connected for {days} day{'s' if days != 1 else ''}."
                    " It can join again.",
                )
            )
            out.append(Snapshot(m.room_id))
        self._event("not_connected_end", participant_id=p.id, days=days)
        return out

    def subagent_tool_ran(self, p: Participant) -> list[Action]:
        """A tool finished inside a subagent of the session (#472). A subagent's hooks settle nothing for
        the session (#446) except this: if the session is shown waiting on an approval prompt, a tool
        running anywhere in it means the prompt was answered (Claude Code sends the prompt's Notification
        with no subagent id even for a subagent's prompt, and no hook of its own when it is answered), so
        the hold ends. Without it a prompt in a subagent that runs for minutes would keep the session
        "waiting" long after the person approved. It never delivers, confirms or reports anything else.
        Ending the hold is the session heard (``touch``): a subagent's hook writes no ``last_seen`` of its
        own, and ``heard_at`` no longer reads ``status_at`` (#948)."""
        cur = self.store.get_participant(p.id)
        if cur is None or cur.status != "waiting-approval":
            return []
        # a prompt that came while the session was idle leaves it idle, still listening (#1150)
        status = "idle" if p.id in self.idle_holds else "busy"
        self.idle_holds.discard(p.id)
        return self.touch(cur) + self.set_status(cur, status, "hook:subagent")

    def holds_idle(self, participant_id: int) -> bool:
        """Whether this session is held at a prompt that came while it was idle and listening (#1150): its
        listener's later rounds still wait, held, instead of being refused as a turn's would be."""
        return participant_id in self.idle_holds

    def close_conn_sinks(self, conn_id: int) -> list[Action]:
        out: list[Action] = []
        for s in self.sinks.for_conn(conn_id):
            p = self.store.get_participant(s.participant_id) if s.kind == "park" else None
            if p is not None and p.status == "idle":
                why = self.adapter(p).stop_wait_lost(self.now() - s.opened_at)
                if why is not None:
                    self.lost_stops[p.id] = why
            out.append(self._close_sink(s, {"status": "cancelled"}, "disconnect"))
            out.append(Snapshot(s.room_id))
        return out

    # ============================================================== messages
    def on_message(self, msg_id: int) -> list[Action]:
        """After a chat message commits: the loop guard, then every recipient."""
        msg = self.store.get_message(msg_id)
        if msg is None or msg.kind != "chat":
            return []
        out: list[Action] = []
        room = self.store.room_by_id(msg.room_id)
        if room is None:
            return []  # pragma: no cover - a room is deleted only without members (§28)
        if msg.sender_kind == "agent" and rules.hop_tripped(room):
            out += self.pause_room(
                room.id,
                LOOP_GUARD_REASON,
                event="loop_guard",
                notice=f"loop guard: {room.hop_count} agent messages in a row"
                f" with no message from {self._a_human()}. {room.name}"
                " is paused; /resume in the web UI to continue."
                f" /hops <n> changes the limit (now {room.hop_limit}).",
            )
        if msg.sender_kind == "agent" and self._voice_loop(room, exactly=True):
            self._event("voice_loop", room_id=room.id, lines=rules.VOICE_LOOP_LINES)
            out.append(
                Notice(
                    room.id,
                    "warn",
                    f"{rules.VOICE_LOOP_LINES} agent messages in a row on a live call with no one speaking"
                    f" on it or writing here: agents now wake only for {self._whose()} messages until"
                    " someone speaks on the call or writes in the room.",
                )
            )
        out += self.evaluate_room(room.id)
        out.append(Snapshot(room.id))
        return out

    def _voice_loop(self, room: Room, *, exactly: bool = False) -> bool:
        """Whether this room's agents are waking only for a person, because its call has had
        ``VOICE_LOOP_LINES`` agent messages in a row (#713, §52.2). ``exactly``: only at the message that
        makes it so (the one that earns the notice), not at every one after it. Read from the stored
        messages, so a restart forgets nothing and no counter can drift."""
        call = self.store.open_meeting(room.id)
        if call is None or call.state != "live":
            return False
        n = rules.VOICE_LOOP_LINES
        kinds = self.store.recent_chat_senders(room.id, 4 * n)
        if exactly:
            return rules.voice_loop_run(kinds, n + 1) == n
        return rules.voice_loop_tripped(kinds, True)

    # ============================================================== commands
    def pause_room(
        self, room_id: int, reason: str, *, event: str = "pause", notice: str | None = None
    ) -> list[Action]:
        self.store.set_paused(room_id, True, reason)
        out: list[Action] = []
        if event != "pause":
            self._event(event, room_id=room_id, reason=reason)
        if notice:
            out.append(Notice(room_id, "warn", notice))
        return out + self._pause_actions(room_id)

    def _pause_actions(self, room_id: int) -> list[Action]:
        """/pause (or the loop guard): open waits return 'paused' and held Stop hooks end."""
        out: list[Action] = []
        room = self.store.room_by_id(room_id)
        for s in self.sinks.for_room(room_id):
            out.append(self._close_sink(s, {"status": "paused", "text": paused_text(room)}, "paused"))
        for m in self.store.room_memberships(room_id):
            # a Cursor stop park ends too, unless another room of that session is still live
            if self.sinks.parks_for(m.participant_id) and all(
                (r := self.store.room_by_id(x.room_id)) is None or r.paused
                for x in self.store.participant_memberships(m.participant_id)
            ):
                out += self.release_parks(m.participant_id, "paused")
            self._unpark(m.id)
        out.append(Snapshot(room_id))
        return out

    def on_command(self, room_id: int, name: str, membership_id: int | None = None) -> list[Action]:
        if name == "pause":
            return self._pause_actions(room_id)
        if name in ("resume", "budget", "rename", "room"):
            return self.evaluate_room(room_id) + [Snapshot(room_id)]
        if name == "release" and membership_id is not None:
            return self.evaluate(membership_id) + [Snapshot(room_id)]
        if name == "hold" and membership_id is not None:
            self._unpark(membership_id)
            return [Snapshot(room_id)]
        if name in ("quiet", "unquiet", "meeting") and membership_id is not None:
            # on: a due chatter release stops; off: chatter already past the hold goes now
            return self.evaluate(membership_id) + [Snapshot(room_id)]
        if name == "wake" and membership_id is not None:
            waiting = [i.message_id for i in self.store.pending_items(membership_id) if i.prio == 0]
            if waiting:
                self.wake_now[membership_id] = max(waiting)
            return self.evaluate(membership_id) + [Snapshot(room_id)]
        return [Snapshot(room_id)]

    def on_membership_ended(self, membership_id: int, reason: str) -> list[Action]:
        """Leave, removal or session end: open waits get told, nothing more is offered."""
        self.wake_now.pop(membership_id, None)
        m = self.store.get_membership(membership_id)
        if m is not None and not self.store.participant_memberships(m.participant_id):
            self.lost_stops.pop(m.participant_id, None)
            self.idle_holds.discard(m.participant_id)  # no room left: nothing waits for the hold's end
        out: list[Action] = []
        status = "removed" if reason == "removed" else "left"
        text = (
            "[switchboard] you were removed from the room by your user; you can join again."
            if reason == "removed"
            else "[switchboard] you are no longer in this room."
        )
        if reason == "closed":
            # /close (§28.3): the room is already renamed #name~closed-<id>; name it as people saw it
            room = self.store.room_by_id(m.room_id) if m is not None else None
            status = "closed"
            closer = envelope.closer_phrase(self.cfg.human_name, has_people=bool(self.store.people()))
            text = (
                f"[switchboard] {display_room(room.name) if room is not None else 'this room'}"
                f" was closed by {closer}; you are no longer in it."
            )
        for s in self.sinks.for_membership(membership_id):
            out.append(self._close_sink(s, {"status": status, "text": text}, reason))
        if m is not None and not self.store.participant_memberships(m.participant_id):
            out += self.release_parks(m.participant_id, reason)  # no room left to follow up for
        elif m is not None and not self._unpaused_memberships(m.participant_id):
            out += self.release_parks(m.participant_id, "paused")  # the rooms left are all paused
        self._unpark(membership_id)
        for b in self.store.offered_batches(
            membership_id
        ):  # pragma: no cover - callers end it in the store first
            self.hook_acks.pop(b.id, None)
            self.pull_deadlines.pop(b.id, None)
        for bid in list(self.peer_marks):  # the store cancelled this member's offers
            cur = self.store.get_batch(bid)
            if cur is None or cur.state != "offered":
                self.peer_marks.pop(bid, None)
        if m is not None:
            out.append(Snapshot(m.room_id))
        return out

    # ================================================================ status
    def set_status(self, p: Participant, status: str, src: str, *, bump: bool = False) -> list[Action]:
        if p.status == status and not bump:
            return []
        before, after = self.store.set_status(p.id, status, src, bump_boundary=bump)
        if before.status != after.status:
            self._event("status", participant_id=p.id, frm=before.status, to=after.status, src=src)
        out = self.evaluate_participant(p.id)
        return out + self._snap(self._rooms_of(p.id))

    # ================================================================= hooks
    def claim_for_hook(self, p: Participant, ev: HookEvent) -> tuple[HookOut | None, list[Action]]:
        """A hook event from the verified participant: confirmations, status, then
        (only where §7.3 allows it) priority context for the model.

        Every evaluation the event triggers (a confirmation, an expiry, the
        status change) runs once at the end, with the status this event set and
        after its own context was claimed (§9.1 "updates status first"). Without
        that, the UserPromptSubmit that confirms an idle-wake frame would
        evaluate the member as still idle and wake it a second time into the turn
        the first wake just started, instead of giving the rest as hook context."""
        if self._deferred is not None:  # pragma: no cover - hooks are not re-entrant
            return self._claim_for_hook(p, ev)
        self._deferred = set()
        try:
            hook_out, out = self._claim_for_hook(p, ev)
        finally:
            deferred, self._deferred = self._deferred, None
        for mid in sorted(deferred):
            out += self.evaluate(mid)
        return hook_out, out

    def _claim_for_hook(self, p: Participant, ev: HookEvent) -> tuple[HookOut | None, list[Action]]:
        now = self.now()
        E = ev.ev
        out: list[Action] = []
        adapter = self.adapter(p)
        if adapter.stale_hook(p, ev):
            # an older turn's end, reported after the next turn began: nothing of the session changes, not
            # even an approval hold, which only the session's own next hook ends (§7.4, §11)
            return None, []
        if adapter.other_thread(p, ev):
            # a subagent's hook must not change or take the session's messages; the one thing a tool that
            # finished in it says is that an approval prompt was answered (#472)
            return None, self.subagent_tool_ran(p)
        self.lost_stops.pop(p.id, None)  # the session's own hook: it is reachable again
        was_idle = p.status in ("idle", "starting")
        upd: dict[str, Any] = {"hooks_seen_at": now, "last_seen": now}
        if ev.sid and adapter.reports_session_id:
            upd["session_id"] = ev.sid[:128]
        if ev.permission_mode and adapter.reports_approval_mode:
            upd["approval_mode"] = approval_mode_of(ev.permission_mode)
        # input into the running turn (Codex's steers) is not a new turn
        mid_turn = adapter.is_mid_turn(p, ev, was_idle)
        gen = (ev.gen or "")[:128] or None
        if p.gen is None and gen is not None and adapter.anchors_turn(p, ev):
            upd["gen"] = gen
        if E == "UserPromptSubmit" and not mid_turn:
            upd.update(
                gen=gen,
                gen_tainted=int(gen is not None and gen in self.tainted_gens.get(p.id, {})),
                rearms_in_gen=0,
            )
        if adapter.starts_subagent(ev):
            self._taint(p.id, gen or p.gen)
            if gen is None or gen == p.gen:
                upd["gen_tainted"] = 1
        mode_changed = "approval_mode" in upd and upd["approval_mode"] != p.approval_mode
        p = self.store.update_participant(p.id, **upd)
        self.rearm_busy.pop(p.id, None)  # a hook came: the re-arm (if any) was acted on
        self.wait_drops.pop(p.id, None)  # a hook came: whatever dropped its wait() is alive (#448)
        if p.id in self.not_connected:
            out += self._connected_again(p.id)  # a hook is the proof it is there (#814)
        revived = p.id in self.gone_by_drop and p.status == "offline"
        self.gone_by_drop.discard(p.id)
        # A hook of a prompt that started a background subagent may be the subagent's
        # (Devin, F§6 5.2): no context, no continue, no re-deliver for it. Only
        # ``adapter.starts_subagent`` taints a prompt, so only such a harness has one.
        tainted = bool(p.gen_tainted) or (gen is not None and gen in self.tainted_gens.get(p.id, {}))
        stale_sub = tainted and gen is not None and gen != p.gen
        # An approval prompt while the session is idle is a background subagent's where the harness says
        # so (#1150): the session's own listener stays open through it, held; and a later round of that
        # listener, which comes back as a Stop, waits on with the hold kept.
        held_idle = p.id in self.idle_holds and p.status == "waiting-approval"
        idle_prompt = (
            adapter.asks_approval(ev)
            and adapter.idle_prompt_is_a_subagents()
            and (p.status == "idle" or held_idle)  # a second prompt, while the first holds it idle
        )
        relisten = E == "Stop" and ev.again and held_idle
        if idle_prompt:
            self.idle_holds.add(p.id)
        elif not relisten:
            self.idle_holds.discard(p.id)  # any other hook of the session's own: it moved on
        if not stale_sub:
            # A parked stop hook of this session ends at any hook of it: a newer
            # stop parks anew, anything else means the conversation moved on (§9.4). Except
            # SessionStart (#484): Claude Code runs its two SessionStart hooks, the report and
            # the listener, at the same time, so the listener's first round may already be
            # parked when the report arrives, and ending it left the session deaf. A park a
            # process that quit left behind ends with its connection (§49.4).
            if E != "SessionStart" and not idle_prompt:
                out += self.release_parks(p.id, "superseded" if E == "Stop" else f"hook:{E}")
            # Devin: an interrupt sends no cancel, so the wait() the agent left behind
            # would swallow the next message; any other hook of the session ends it
            # (not a hook that may be a subagent's: the main agent's wait is live).
            if adapter.closes_waits(p, ev) and not tainted:
                out += self._close_orphan_waits(p, ev)
            if adapter.is_wait_pre(ev):
                self.wait_calls[p.id] = ((ev.tool_use_id or "")[:128], ev.t if ev.t else now)

        # A Stop while a long call is still open backgrounds it; it does not cancel its answer.
        # The next prompt after that answer is the task notification (#558). Remember only those
        # waits, not every pull answer: an unrelated prompt still expires a foreground call.
        background_after = adapter.background_wait_after_s()
        if not tainted and background_after is not None:
            if E == "Stop":
                for sink in self.sinks.for_participant(p.id):
                    if sink.kind == "wait" and now - sink.opened_at >= background_after:
                        sink.meta["background"] = True
            elif E == "UserPromptSubmit":
                for m in self.store.participant_memberships(p.id) if self.background_waits else ():
                    for batch in self.store.offered_batches(m.id, ("wait",)):
                        if batch.id in self.background_waits and batch.created_at < (ev.t or now):
                            out += self.on_confirm(batch.id, "hook:UserPromptSubmit:background_wait")
                # A prompt before the result is ready is not that result's notification. It
                # starts a new turn, so the old wait no longer has evidence for this shortcut.
                for sink in self.sinks.for_participant(p.id):
                    sink.meta.pop("background", None)

        # 1. confirmations carried by this event
        confirmed: set[int] = set()
        if E in CONFIRMING_EVENTS and ev.ok is not False:
            for bid, mac in ev.tokens:
                b = self.check_token(p.id, bid, mac)
                if b is None or b.state != "offered" or b.path in CONTINUE_PATHS:
                    continue  # continuations are confirmed by the next hook (below)
                if b.path in PULL_PATHS and not adapter.pull_confirms(
                    b.path, self.pull_tool_use.get(b.id), ev
                ):
                    continue
                confirmed.add(b.id)
                if b.wake_kind == "wait_return" and E == "PostToolUse" and not stale_sub:
                    # a wait() answer is in context now (§12.5 "in context")
                    self.store.set_batch_times(b.id, turn_start_at=ev.t if ev.t else now)
                    self.first_action[p.id] = b.id
                out += self.on_confirm(b.id, f"hook:{E}")
        if stale_sub:
            # A background subagent of an earlier prompt (its hooks carry the prompt id
            # it started in, F§6 5.2): it confirms only what it read itself. It never
            # settles the main agent's continuations, ends its turn or waits, changes
            # its status, or gets context or a Stop continue (which would continue it).
            return None, out
        out += self._settle_continues(p, ev, mid_turn=mid_turn)
        if E == "PreToolUse":
            action_bid = self.first_action.pop(p.id) if p.id in self.first_action else None
            if action_bid is not None:
                # the agent's first action after a wake (Devin's latency mark, §12.5)
                self.store.set_batch_times(action_bid, first_action_at=ev.t if ev.t else now)
                self._event("first_action", participant_id=p.id, batch_id=action_bid)
        elif E in TURN_BOUNDARY_EVENTS and not mid_turn:
            # the turn ended (or a new one began) with no tool call since the wake:
            # it had no first action (a later PreToolUse, e.g. the re-armed wait(), isn't it)
            self.first_action.pop(p.id, None)
        if E == "UserPromptSubmit" and not mid_turn:
            self._event("turn_start", participant_id=p.id, src="hook")
        # 2. a turn ended without confirmation of a pull answer
        if E in TURN_BOUNDARY_EVENTS and not mid_turn:
            out += self.expire_pull_batches(p.id, f"hook:{E}", before=ev.t)
        # 3. re-deliver once: priority items the turn saw but didn't answer (§8.5)
        if E == "Stop" and not tainted and adapter.redeliver_on_stop(p, ev):
            out += self._redeliver(p)

        # 4. status (§7.4). A hook that says the session put an approval prompt up sets
        # waiting-approval (information for the room, #472); the session's next hook of any kind says
        # the prompt was answered or given up, so it clears it by the rule of its own event
        new, bump = None, False
        if adapter.asks_approval(ev):
            new = "waiting-approval"
        elif E in ("SessionStart",):
            new = "idle"
        elif E in ("UserPromptSubmit", "PreInvocation", "PostToolUse", "PostToolUseFailure"):
            new = "busy"
        elif E in ("Stop", "Interrupt"):
            if not tainted and not relisten:
                new, bump = "idle", p.status != "idle"
        elif E == "SessionEnd":
            if adapter.ends_session(ev):
                new = "offline"
                self.guidance_given.discard(p.id)
        elif revived:
            new = "busy"  # any hook of a session taken offline for a dropped wait() says it is alive (#448)
        elif p.status == "waiting-approval" and E not in REPORT_ONLY_EVENTS:
            new = "busy"  # a hook with no status of its own (Devin's PreToolUse): the turn moved on
        p = self.store.get_participant(p.id) or p
        if new is not None and (
            new != "waiting-approval" or p.status != "offline" or revived or p.idle_at_restart
        ):
            out += self.set_status(p, new, f"hook:{E}", bump=bump)
            p = self.store.get_participant(p.id) or p
        elif mode_changed:
            out += self._snap(self._rooms_of(p.id))

        # 5. output, only where the harness table allows it
        hook_out: HookOut | None = None
        if tainted:
            pass  # Devin: this hook may be a subagent's (see above)
        elif E in adapter.context_events(p) and p.status != "waiting-approval":
            if E == "SessionStart":
                hook_out = self._reminder(p, ev.source)
            else:
                hook_out, acts = self._claim_context(p, "hook_ups" if E == "UserPromptSubmit" else "hook_ctx")
                out += acts
        elif E == "Stop" and (p.status != "waiting-approval" or relisten):
            # held at an idle prompt, the park opens all the same: nothing reaches it while the hold lasts
            secs = adapter.park_s(p, ev)
            if secs is not None and self._unpaused_memberships(p.id):
                # the hook long-polls; the evaluation at the end of this event may fill the
                # park at once (§9.4)
                sink, acts = self.open_park(p, ev, secs)
                out += acts
                hook_out = HookOut("park", "", sink_id=sink.id)
            elif adapter.stop_continues(p):
                hook_out, acts = self._stop_continue(p, ev)
                out += acts
        return hook_out, out

    def _unpaused_memberships(self, participant_id: int) -> list[Membership]:
        """Memberships of this session whose room is not paused. A Stop
        hook parks only for these: a park serves every room of the session, and
        /pause ends one only when all of them are paused (§8.5), so a stop that
        arrives then gets no park either (no continuation until /resume)."""
        out = []
        for m in self.store.participant_memberships(participant_id):
            room = self.store.room_by_id(m.room_id)
            if room is not None and not room.paused:
                out.append(m)
        return out

    def _taint(self, participant_id: int, gen: str | None) -> None:
        """Remember a prompt that started a background subagent (newest last, capped)."""
        if not gen:
            return
        gens = self.tainted_gens.setdefault(participant_id, {})
        gens.pop(gen, None)
        gens[gen] = self.now()
        while len(gens) > TAINTED_GENS_MAX:
            gens.pop(next(iter(gens)))

    def _close_orphan_waits(self, p: Participant, ev: HookEvent) -> list[Action]:
        """wait() calls of this session opened before this hook started are orphans
        (Devin sends no cancel on an interrupt): close them, and take back an
        answer one was already given (§9.5). The next wait() works as usual."""
        out: list[Action] = []
        t = ev.t if ev.t is not None else self.now()
        for s in self.sinks.for_participant(p.id):
            if s.kind == "wait" and s.opened_at < t:
                out.append(
                    self._close_sink(
                        s,
                        {
                            "status": "superseded",
                            "text": "[switchboard] this wait() ended: your session moved on.",
                        },
                        "orphaned",
                    )
                )
                out.append(Snapshot(s.room_id))
        out += self.expire_pull_batches(p.id, f"hook:{ev.ev}", before=t, paths=("wait",))
        return out

    def _settle_continues(self, p: Participant, ev: HookEvent, *, mid_turn: bool) -> list[Action]:
        """This session's unconfirmed stop continuations, judged by this hook (§8.7)."""
        out: list[Action] = []
        adapter = self.adapter(p)
        for bid, c in list(self.continues.items()):
            if c.participant_id != p.id:
                continue
            # Steered input continues the turn that received the wake (#1187). Use the
            # adapter's decision from before the participant's turn id was updated.
            acked = c.acked_at is not None
            v = "confirm" if mid_turn and acked else adapter.continue_verdict(p, acked, ev)
            if v == "confirm":
                t = ev.t if ev.t else self.now()
                self.store.set_batch_times(bid, turn_start_at=t)  # §12.5: "first hook"
                if ev.ev == "PreToolUse":
                    self.store.set_batch_times(bid, first_action_at=t)
                    self._event("first_action", participant_id=p.id, batch_id=bid)
                else:
                    self.first_action[p.id] = bid
                out += self.on_confirm(bid, f"hook:{ev.ev}")
            elif v:
                out += self.on_expire(bid, v)
        return out

    def _stop_continue(self, p: Participant, ev: HookEvent) -> tuple[HookOut | None, list[Action]]:
        """Devin's Stop (§9.5): a wake release now as ``decision: block`` (peer text
        stubbed: the reason arrives as a user message), else the "call wait()"
        re-arm while the budget and ``rearm_max_per_prompt`` allow, else nothing."""
        adapter = self.adapter(p)
        caps = adapter.caps(p)
        best: tuple[int, Membership, Room, Release] | None = None
        ms = self.store.participant_memberships(p.id)
        for m in ms:
            room = self.store.refill_budget(m.room_id)
            if room.paused or m.held or self.store.inflight_offer(m.id):
                continue
            pending = self.store.pending_items(m.id)
            rel = rules.releasable(
                pending,
                room=room,
                eff="idle",
                peer_batch_boundary=m.peer_batch_boundary,
                boundary_seq=p.boundary_seq,
                now=self.now(),
                quiet_s=self.d.quiet_s,
                max_hold_s=self.d.max_hold_s,
                batch_max_msgs=self.d.batch_max_msgs,
                max_chars=min(self.d.batch_max_chars, caps.ctx_max_chars),
                hold_s=self.d.unaddressed_hold_s,
                wake_now=self._wake_now(m.id, pending),
                # Devin's Stop block stubs peer text, same as a held Stop hook (#548).
                peers_stubbed="stop_block" not in caps.inline_paths,
                addressed_only=m.quiet,
                listening_call=m.listen_call_id if m.listen else None,
                listen_quiet_s=self.d.listen_quiet_s,
                listen_hold_s=self.d.listen_hold_s,
                listen_ask_s=self.d.listen_ask_s,
                voice_loop=self._voice_loop(room),
            )
            if rel is None or rel.kind != "wake":
                continue
            top = max(i.prio for i in rel.items)
            if best is None or top > best[0]:
                best = (top, m, room, rel)
        out: list[Action] = []
        if best is not None:
            _, m, room, rel = best
            inline = "stop_block" in caps.inline_paths
            fit = self._fit(
                list(rel.items),
                room,
                m,
                peer_inline=inline,
                max_chars=min(self.d.batch_max_chars, caps.ctx_max_chars),
            )
            items = list(fit.items)
            b = self.store.create_batch(
                m.id,
                path="stop_block",
                kind="wake",
                wake_kind="stop_cont",
                wake_reason=rel.reason,
                counted=rel.counted,
                items=envelope.inline_flags(items, inline, fit.partial),
            )
            self._mark_peer(b, p, items)
            self.store.mark_posted(b.id)
            ack = self._continue(b, p)
            text = self._render(b, fit, room, p, m, peer_inline=inline)
            self._event(
                "offer",
                room_id=room.id,
                membership_id=m.id,
                participant_id=p.id,
                batch_id=b.id,
                path=b.path,
                n=len(items),
                counted=rel.counted,
                chars=len(text),
                ids=_ids(items),
            )
            out += self.set_status(p, "busy", "stop:block")
            if rel.counted:
                out += self._count_listening(m, rel)
                out += self._after_counted(room.id)
            return HookOut("continue", text, b.id, ack), out + [Snapshot(room.id)]
        per_prompt, per_hour = adapter.rearm_caps()
        if p.rearms_in_gen >= per_prompt:
            return None, out
        # a per-session hourly cap on top of the per-prompt one: re-arms spend the
        # room's shared budget, and the per-prompt count resets at every prompt
        now = self.now()
        recent = [t for t in self.rearm_log.get(p.id, []) if now - t < REARM_WINDOW_S]
        self.rearm_log[p.id] = recent
        if len(recent) >= per_hour:
            return None, out
        for m in ms:
            room = self.store.refill_budget(m.room_id)
            if room.paused or m.held or room.budget_spent:
                continue
            self.store.spend_budget(room.id)
            recent.append(now)
            self.store.update_participant(p.id, rearms_in_gen=p.rearms_in_gen + 1)
            self._event(
                "rearm", room_id=room.id, membership_id=m.id, participant_id=p.id, n=p.rearms_in_gen + 1
            )
            out += self.set_status(p, "busy", "stop:rearm")
            self.rearm_busy[p.id] = now
            out += self._after_counted(room.id)
            text = adapter.rearm_text(room.name, caps.wait_cap_s)
            return HookOut("continue", text), out + [Snapshot(room.id)]
        return None, out

    def _redeliver(self, p: Participant) -> list[Action]:
        """Stop: each in-context priority item of this member that got no say()
        or pass() goes back to pending once, for the next idle wake (again=yes)."""
        out: list[Action] = []
        for m in self.store.participant_memberships(p.id):
            ids = rules.redeliver_ids(self.store.in_context_items(m.id))
            n = self.store.requeue(m.id, ids, redeliver=True)
            if n:
                self._event(
                    "requeue",
                    room_id=m.room_id,
                    membership_id=m.id,
                    participant_id=p.id,
                    reason="redeliver",
                    n=n,
                    ids=ids[:20],
                )
                out.append(Snapshot(m.room_id))
        return out

    def note_guidance_given(self, participant_id: int) -> None:
        """A join() just gave this session the standing guidance in full (#543): it may be given
        the pointer at a later /clear, until the broker restarts or the session ends."""
        self.guidance_given.add(participant_id)

    def _reminder(self, p: Participant, source: str | None) -> HookOut | None:
        """After startup, /clear, a resume or a compaction: which rooms the session is in, a fresh
        join code for each (#304), what it still owes in them, and what it is waiting on someone
        else to handle (#542). The context that held the join's own code may be gone, and without
        one a later restart can't take the name back; the earlier code stops working. Both lines
        are ids, names and ages only: this text is hook context, so nobody's words stay in it (§8.6).

        The standing guidance goes in full unless ``rules.reminder_is_full`` says the session has it
        (#543); the untrusted-peer line is in the text either way. A full reminder is remembered as
        given only when it fits what the harness prints, since a longer one would answer nothing
        (``hook_replies.render``)."""
        pairs, codes = [], {}
        owed: list[tuple[str, Item]] = []
        waiting: list[tuple[str, Item, str]] = []
        rules_behind = False
        for m in self.store.participant_memberships(p.id):
            room = self.store.room_by_id(m.room_id)
            if room is None:
                continue
            pairs.append((room.name, m.screen_name))
            rules_behind = rules_behind or m.rules_seen < room.rules_version
            code = secrets.token_hex(8)
            self.store.set_join_code(m.id, join_code_hash(code))
            codes[room.name] = code
            owed.extend((room.name, item) for item in self._owed(m))
            waiting.extend((room.name, item, name) for item, name in self._waiting(m))
        if not pairs:
            return None
        full = rules.reminder_is_full(
            p.harness, source, given_in_full=p.id in self.guidance_given, rules_behind=rules_behind
        )
        text = envelope.render_reminder(pairs, self._humans(), codes, owed, self.now(), waiting, full=full)
        if full and len(text) <= self.adapter(p).caps(p).ctx_max_chars:
            self.guidance_given.add(p.id)
        return HookOut("context", text)

    def _claim_context(self, p: Participant, path: str) -> tuple[HookOut | None, list[Action]]:
        """Mid-task priority items for the model, as hook context (one room per hook call)."""
        adapter = self.adapter(p)
        caps = adapter.caps(p)
        best: tuple[int, Membership, Room, Release] | None = None
        for m in self.store.participant_memberships(p.id):
            room = self.store.refill_budget(m.room_id)
            if room.paused or m.held or self.store.inflight_offer(m.id):
                continue
            rel = rules.releasable(
                self.store.pending_items(m.id),
                room=room,
                eff="busy",
                peer_batch_boundary=m.peer_batch_boundary,
                boundary_seq=p.boundary_seq,
                now=self.now(),
                quiet_s=self.d.quiet_s,
                max_hold_s=self.d.max_hold_s,
                batch_max_msgs=self.d.batch_max_msgs,
                max_chars=min(self.d.batch_max_chars, caps.ctx_max_chars),
                hold_s=self.d.unaddressed_hold_s,
                addressed_only=m.quiet,
                listening_call=m.listen_call_id if m.listen else None,
                listen_quiet_s=self.d.listen_quiet_s,
                listen_hold_s=self.d.listen_hold_s,
                listen_ask_s=self.d.listen_ask_s,
                voice_loop=self._voice_loop(room),
            )
            if rel is None:
                continue
            top = max(i.prio for i in rel.items)
            if best is None or top > best[0]:
                best = (top, m, room, rel)
        if best is None:
            return None, []
        _, m, room, rel = best
        inline = path in caps.inline_paths
        # fitted to the hook's printable limit: nothing is cut after this, and
        # an item whose text had to be cut stays pending for read() (§8.6)
        fit = self._fit(
            list(rel.items),
            room,
            m,
            peer_inline=inline,
            max_chars=min(self.d.batch_max_chars, caps.ctx_max_chars),
        )
        items = list(fit.items)
        b = self.store.create_batch(
            m.id, path=path, kind="priority", items=envelope.inline_flags(items, inline, fit.partial)
        )
        self.store.mark_posted(b.id)
        ack = secrets.token_hex(16)
        self.hook_acks[b.id] = (ack, self.now() + self.d.hook_ack_s)
        text = self._render(b, fit, room, p, m, peer_inline=inline)
        self._event(
            "offer",
            room_id=room.id,
            membership_id=m.id,
            participant_id=p.id,
            batch_id=b.id,
            path=path,
            n=len(items),
            counted=False,
            chars=len(text),
            ids=_ids(items),
        )
        return HookOut("context", text, b.id, ack), [Snapshot(room.id)]

    # ================================================================== tick
    def tick(self, now: float | None = None) -> list[Action]:
        """Timers: hook-ack and pull expiries, the offer backstop, wait deadlines, a dropped
        wait()'s clock (Devin over HTTPS, #448), and quiet-period / max-hold releases."""
        now = self.now() if now is None else now
        out: list[Action] = []
        for bid, (_ack, deadline) in list(self.hook_acks.items()):
            if now >= deadline:
                out += self.on_expire(bid, "no_ack")
        for bid, deadline in list(self.pull_deadlines.items()):
            if now >= deadline:
                out += self.on_expire(bid, "no_confirm")
        for bid, c in list(self.continues.items()):
            # printed (acked), but the session never sent another hook
            if c.acked_at is not None:
                cp = self.store.get_participant(c.participant_id)
                window = self.adapter(cp).confirm_window_s() if cp is not None else 0.0
                if now - c.acked_at >= window:
                    out += self.on_expire(bid, "no_hook")
        for pid, t in list(self.rearm_busy.items()):
            # a Devin re-arm with no hook of the session since: it never ran
            rp = self.store.get_participant(pid)
            if rp is None or now - t >= self.adapter(rp).confirm_window_s():
                self.rearm_busy.pop(pid, None)
                out += self._undo_stop_busy(pid, t, "rearm:no_hook")
        for b in self.store.offered_batches():
            if now - b.created_at >= self.d.offer_backstop_s:
                out += self.on_expire(b.id, "backstop")
        for s in self.sinks.open_sinks():
            if now >= s.deadline:
                out += self.sink_timeout(s.id)
        for pid, dropped_at in list(self.wait_drops.items()):
            wp = self.store.get_participant(pid)
            if wp is None or not wp.active or wp.status == "offline":
                self.wait_drops.pop(pid, None)
            elif rules.wait_drop_expired(now, dropped_at):
                self.wait_drops.pop(pid, None)
                self.gone_by_drop.add(pid)
                out += self.set_status(wp, "offline", "wait:dropped")
        out += self.not_connected_sweep(now)
        out += self.watchdog(now)
        for mid in self.store.memberships_with_pending():
            out += self.evaluate(mid)
        return out

    # ============================================================== watchdog
    def watchdog(self, now: float | None = None) -> list[Action]:
        """Unanswered @mentions (§8.5, run every tick).

        - An @mention in context (or notified as a stub) for ``watchdog_s`` with
          no say()/pass() from the member since, while the member is effectively
          idle, goes back to pending as a *reminder* (a counted wake like any
          other, ``reminder=yes`` and a reminder header), ``reminders += 1``.
        - After ``watchdog_max`` reminders the human gets a ``watchdog_escalate``
          warn notice; the item stays readable with read() but never wakes again.
        - A mention still pending because the member is *parked* (nothing can
          reach it) for ``watchdog_s`` escalates once per parked spell.
        - A member that isn't idle (busy in a turn, waiting on an approval
          prompt, offline) can't be reminded; once an @mention has gone
          unanswered for as long as reminding and escalating would have taken,
          ``(watchdog_max + 1) * watchdog_s``, the human is told (a notice only,
          once per busy stretch, #787; the reminders still follow once the member is idle).
        Paused rooms and held members are left alone."""
        d = self.d
        if d.watchdog_s <= 0:
            return []
        now = self.now() if now is None else now
        wmax = max(0, min(int(d.watchdog_max), WATCHDOG_DONE - 1))
        out: list[Action] = []
        by_member: dict[int, list[Item]] = {}
        for it in self.store.watch_items(now - d.watchdog_s):
            by_member.setdefault(it.membership_id, []).append(it)
        # forget stalled notices for items no longer watched (answered, reminded, left)
        self.stalled_told &= {
            (it.membership_id, it.message_id) for items in by_member.values() for it in items
        }
        self._end_idle_stretches()
        for mid, items in by_member.items():
            m = self.store.get_membership(mid)
            ctx = self._ctx(m) if m is not None and m.active else None
            if m is None or ctx is None:
                continue
            p, room = ctx
            if room.paused or m.held:
                continue
            sink = self.sinks.open_for(p.id, m.id)
            eff = rules.effective_status(p.status, sink is not None)
            idle = rules.is_idle(eff)
            if not idle:
                out += self._watchdog_stalled(m, room, eff, items, now, wmax)
                continue
            answered = self.store.last_answer_at(m.id)
            verdicts: dict[str, list[int]] = {}
            for it in items:
                v = rules.watchdog_verdict(
                    it, now=now, watchdog_s=d.watchdog_s, watchdog_max=wmax, answered_at=answered, idle=idle
                )
                if v is not None:
                    verdicts.setdefault(v, []).append(it.message_id)
            if not verdicts:
                # watch_items picked only due items (float rounding at the edge aside)
                continue  # pragma: no cover - only due items are picked
            if verdicts.get("done"):
                self.store.watchdog_done(m.id, verdicts["done"], keep_count=False)
            ids = verdicts.get("remind", [])
            if ids and self.store.watchdog_requeue(m.id, ids):
                self._event(
                    "watchdog_remind",
                    room_id=room.id,
                    membership_id=m.id,
                    participant_id=p.id,
                    n=len(ids),
                    ids=ids[:20],
                )
            ids = verdicts.get("escalate", [])
            if ids and self.store.watchdog_done(m.id, ids, keep_count=True):
                self._event(
                    "watchdog_escalate",
                    room_id=room.id,
                    membership_id=m.id,
                    participant_id=p.id,
                    why="unanswered",
                    n=len(ids),
                    ids=ids[:20],
                )
                out.append(
                    Notice(
                        room.id,
                        "warn",
                        f"watchdog: {m.screen_name} hasn't answered @mention {_id_list(ids)}"
                        f" after {wmax} reminder{'s' if wmax != 1 else ''}. It can still read()"
                        f" it, but won't be woken for it again.",
                    )
                )
            out += self.evaluate(m.id)
            out.append(Snapshot(room.id))
        for mid, reason in list(self.parked.items()):
            since = self.parked_since.get(mid)
            if mid in self.parked_escalated or since is None or now - since < d.watchdog_s:
                continue
            m = self.store.get_membership(mid)
            parked_room = self.store.room_by_id(m.room_id) if m is not None else None
            if m is None or parked_room is None or not m.active or parked_room.paused or m.held:
                continue
            if self.routine_wakes(m.participant_id):
                continue  # a cloud agent its routine wakes: the fire is its poke (§49.17)
            due = rules.parked_escalation(
                self.store.pending_items(mid), parked_since=since, now=now, watchdog_s=d.watchdog_s
            )
            if not due:
                continue
            self.parked_escalated.add(mid)
            ids = [i.message_id for i in due]
            self._event(
                "watchdog_escalate",
                room_id=parked_room.id,
                membership_id=m.id,
                participant_id=m.participant_id,
                why="parked",
                n=len(ids),
                ids=ids[:20],
            )
            out.append(
                Notice(
                    parked_room.id,
                    "warn",
                    f"watchdog: {m.screen_name} is parked — needs a poke ({reason})."
                    f" Waiting for it: @mention {_id_list(ids)}.",
                )
            )
        return out

    def _end_idle_stretches(self) -> None:
        """A member that is idle again (or gone) ends its busy stretch: its next one may be told (#787)."""
        for mid in list(self.stalled_stretch):
            m = self.store.get_membership(mid)
            ctx = self._ctx(m) if m is not None and m.active else None
            if ctx is None:
                del self.stalled_stretch[mid]
                continue
            sink = self.sinks.open_for(ctx[0].id, mid)
            if rules.is_idle(rules.effective_status(ctx[0].status, sink is not None)):
                del self.stalled_stretch[mid]

    def _watchdog_stalled(
        self, m: Membership, room: Room, eff: str, items: list[Item], now: float, wmax: int
    ) -> list[Action]:
        """@mentions overdue on a member that isn't idle: tell the human once per busy stretch (#787).

        Later mentions in the same stretch are marked told and not announced again; the first
        notice lists what was overdue when it went out (a posted line can't be edited)."""
        d = self.d
        due = [
            i
            for i in rules.stalled(items, now=now, watchdog_s=d.watchdog_s, watchdog_max=wmax)
            if (m.id, i.message_id) not in self.stalled_told
        ]
        if not due:
            return []
        # looked at once: a say()/pass() since it arrived answers it (settled once the member is idle)
        self.stalled_told.update((m.id, i.message_id) for i in due)
        due = rules.stalled(
            due,
            now=now,
            watchdog_s=d.watchdog_s,
            watchdog_max=wmax,
            answered_at=self.store.last_answer_at(m.id),
        )
        if not due:
            return []
        if self.stalled_stretch.get(m.id) == eff:
            return []  # told already for this stretch; the new mention is marked, not announced again
        self.stalled_stretch[m.id] = eff
        ids = [i.message_id for i in due]
        self._event(
            "watchdog_escalate",
            room_id=room.id,
            membership_id=m.id,
            participant_id=m.participant_id,
            why="not_idle",
            status=eff,
            n=len(ids),
            ids=ids[:20],
        )
        what = {"busy": "busy in a turn", "waiting-approval": "waiting on an approval prompt"}.get(eff, eff)
        later = " It will be reminded once it is idle." if wmax > 0 else ""
        return [
            Notice(
                room.id,
                "warn",
                f"watchdog: {m.screen_name} hasn't answered @mention {_id_list(ids)} for"
                f" {_duration((wmax + 1) * d.watchdog_s)}; it is {what}.{later}",
            )
        ]


BYPASS_MODES = frozenset({"bypassPermissions"})
# Recorded modes that run nothing unapproved: Claude's auto too (a classifier
# approves or blocks each call, and falls back to prompting after repeated
# blocks), and dontAsk (denies what isn't pre-approved) (#73). Anything else
# (a future mode, a value no recording has shown) is 'unknown', shown as "?"
# = treat like ⚠ (fail closed, §6.3).
PROMPTING_MODES = frozenset({"default", "acceptEdits", "plan", "auto", "dontAsk"})


def approval_mode_of(permission_mode: str) -> str:
    if permission_mode in BYPASS_MODES:
        return "bypass"
    if permission_mode in PROMPTING_MODES:
        return "prompting"
    return "unknown"


def _duration(secs: float) -> str:
    return f"{int(secs)} s" if secs < 120 else f"{int(secs // 60)} min"


def _ids(items: Iterable[Item]) -> list[int]:
    """The message ids a batch carries, for its ``offer`` event (the report's per-message latency)."""
    return [i.message_id for i in items]


def _id_list(ids: list[int], n: int = 5) -> str:
    shown = ", ".join(f"#{i}" for i in ids[:n])
    return shown + (f" and {len(ids) - n} more" if len(ids) > n else "")


LOOP_GUARD_REASON = "loop guard"  # the reason on_message's trip pauses a room with


def paused_text(room: Room | None) -> str:
    """What an open wait() returns while ``room`` is paused. It names the room's real cause: a
    person's /pause, or the loop guard, which nobody ran (#239). It never says how to lift the
    guard: agents can't run /hops, and the guard is there to stop them looping."""
    name = room.name if room is not None else "?"
    end = "End your turn now; don't call wait() again until your user resumes the room."
    if room is not None and room.paused_reason == LOOP_GUARD_REASON:
        return (
            f"[switchboard] {name} is paused: the loop guard stopped it after {room.hop_count} agent"
            f" messages in a row. {end}"
        )
    return f"[switchboard] {name} is paused by your user. {end}"
