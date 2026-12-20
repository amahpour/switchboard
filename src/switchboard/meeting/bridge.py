"""One live call: a joinly session, the lines it posts, and what is said back (DESIGN.md §52).

This is the only async part of a meeting. The broker's lifespan owns one bridge;
each open call is one task and one MCP session. The task always calls
``leave_meeting`` and then closes the client, including when the join fails,
the connection drops, the room closes, or the broker stops. The meeting link
lives only in the task, long enough to join, and is never logged. At a broker stop, a call that has
not left in time has its end written by the bridge itself, while the store is open; from then on the
bridge uses the store no more, so a call that unwinds after the store closes touches nothing (#1036).

Three things go back into the call through the same session, all started by a person. While voice is
on, an agent's ``@call`` line is spoken (``speak_text``), one line at a time off the request that
posted it; while one is being spoken, the bar names its agent (``speaking``, §52.13). A snapshot
(``get_video_snapshot``) is stored as a room file and posted. A room's picture is shown as a screen
share (``share_image``, §52.9), one at a time, and ends with the call. While voice is on, the bot's
own mute button is read once a line is about to be spoken (``mute_status``, §52.12): muted, the room
is told once for that call. A person's ``/meeting unmute`` calls ``unmute_yourself`` once. Whether
voice is on, whether a picture is shared and who is speaking is memory only: a call does not outlive
the process, so neither does any of them.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from switchboard.meeting import ingest, joinly, share, voices
from switchboard.meeting.ingest import LINE_GAP_S
from switchboard.meeting.joinly import (
    INTERRUPTED,
    LEAVE_TIMEOUT_S,
    PARTICIPANT,
    POLL_S,
    RESOURCE,
    SPEAK_TIMEOUT_S,
)
from switchboard.meeting.lines import Line, assembler_for
from switchboard.meeting.links import PLATFORM_LABEL
from switchboard.meeting.names import hotwords
from switchboard.meeting.screen import (
    SNAPSHOT_GAP_S,
    SNAPSHOT_TIMEOUT_S,
    Asker,
    NoFrame,
    frame_from,
    post_snapshot,
    says_screen,
)
from switchboard.meeting.speech import call_line, call_text
from switchboard.meeting.turns import STALE_NOTICE, STALE_S, Turns
from switchboard.meeting.voices import voice_of

log = logging.getLogger("switchboard.meeting")

MIN_WAIT_S = 0.05  # the least the listen loop sleeps for an open line that is due: no spinning
JOIN_TIMEOUT_S = 45.0
LEAVE_WAIT_S = 20.0  # how long a broker stop waits for each call to leave before it cancels the call (#1020)
# A call still running then (joinly stalled in a join or a read) has its end written by the stop, which then
# cancels it and waits at most CANCEL_JOIN_S for it to stop a share, leave and close its client, each of those
# waits cut to CANCELLED_WAIT_S once it is cancelled, so it can still leave the meeting. joinly and the MCP
# library have waits of their own on the way out, so it may take longer: the store does not hang on it, since
# the bridge uses the store no more once the stop has written the ends (``_closed``, #1036).
CANCELLED_WAIT_S = 2.0
CANCEL_JOIN_S = 8.0
SHARE_TIMEOUT_S = 40.0  # joinly waits about eight seconds for Zoom to answer, after it has drawn the picture
MUTE_TIMEOUT_S = 5.0  # reading the mute button is one page evaluation; it must not hold the line
UNMUTE_TIMEOUT_S = 8.0  # joinly clicks the button, twice at most, after showing the toolbar
MUTE_NOTICE = "The bot is muted in the call, so @call lines are not heard."


def _cancelled() -> bool:
    """Whether this call's task is unwinding from the stop's cancel (``shutdown``): what its ``finally`` still
    waits for then gets CANCELLED_WAIT_S, so it can leave the meeting inside the stop's CANCEL_JOIN_S."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


@dataclass
class _Live:
    """What a joined call holds that a command or a say reaches: its client, the agents' lines
    waiting to be spoken, and when a snapshot last began (the broker's clock)."""

    client: Any
    turns: Turns = field(default_factory=Turns)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    worker: asyncio.Task[None] | None = None
    last_snapshot: float | None = None
    voices: bool = False  # this joinly's speak_text takes a voice (the patch, §52.5)
    missing: set[str] = field(default_factory=set)  # voices Kokoro lacked, already told to the room
    sharing: str | None = None  # the name of the picture being shared in the call, once Zoom has taken it
    share_busy: bool = False  # a share or its stop is under way: no second one starts beside it
    mute_told: bool = False  # the room has been told this call that the bot is muted (§52.12)
    reads_mute: bool | None = None  # this joinly has mute_status; None until asked once
    unmute_busy: bool = False  # an unmute is under way: the command calls the tool once
    speaker: int | None = None  # the membership whose line is with speak_text now, for the bar (§52.13)


class MeetingBridge:
    """The calls the broker has open. ``start`` and ``stop`` are called on the broker's loop."""

    def __init__(self, state: Any):
        self.state = state
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._stops: dict[int, asyncio.Event] = {}
        self._reasons: dict[int, str] = {}
        self._voice: set[int] = set()  # rooms whose call is speaking agents' @call lines
        self._live: dict[int, _Live] = {}  # calls the bot has joined
        self._side: set[asyncio.Task[None]] = set()  # snapshots under way, kept from being collected
        # set by the stop once it has written the end of every call still running: from then on nothing here
        # uses the store, which may close while a call is still unwinding (shutdown, #1036)
        self._closed = False
        joinly.install_redact()

    def recover(self) -> None:
        """A call that was open when the process died has no session left to leave.
        Mark it ended so the room is not stuck on 'live'."""
        for row in self.state.store.open_meetings():
            self.state.store.end_meeting(row.id, "the broker restarted during the call")
            self.state.service.notice_in(row.room_id, "The call ended because the broker restarted.")
            self.state.service.publish_settings(row.room_id)

    def start(self, room_id: int, url: str) -> None:
        """Join ``url``. The string is not stored; the task holds it until ``join_meeting`` returns."""
        if self._closed:  # the broker is stopping: the next start's recover() ends the row
            log.warning("meeting room %s: not joining, the broker is stopping", room_id)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._finish(room_id, "the meeting bridge is not running")
            return
        stop = asyncio.Event()
        self._stops[room_id] = stop
        self._tasks[room_id] = loop.create_task(self._run(room_id, url, stop))

    def stop(self, room_id: int, reason: str) -> None:
        """Ask the call's task to leave. With no task, the row ends now."""
        self._reasons[room_id] = reason
        ev = self._stops.get(room_id)
        if ev is None:
            self._finish(room_id, None)
            return
        ev.set()

    async def shutdown(self) -> None:
        """Broker stop: every open call leaves, then its client closes. A call still running after
        LEAVE_WAIT_S has its end and its notice written here, once, while the store is open. Then the bridge
        closes: nothing here uses the store again (``_closed``), and what is left (those calls, their speech,
        a snapshot or a share) is cancelled and given at most CANCEL_JOIN_S to leave the meeting. However long
        it takes to unwind, it can't reach the store after the store closes (#1036)."""
        for room_id, ev in list(self._stops.items()):
            self._reasons.setdefault(room_id, "the broker stopped")
            ev.set()
        calls = list(self._tasks.values())
        if calls:
            await asyncio.wait(calls, timeout=LEAVE_WAIT_S)
        # a call still here has not run its own _finish: _run takes its task out first, with no await between
        rest: list[asyncio.Task[None]] = []
        for room_id, task in list(self._tasks.items()):
            live = self._live.pop(room_id, None)  # from here the bar names no speaker and no share for it
            if live is not None:
                live.turns.clear_pending()
                if live.worker is not None:
                    rest.append(live.worker)
            self._finish(room_id, None)
            rest.append(task)
        self._closed = True
        rest.extend(self._side)  # a snapshot or a share still on its way is not worth waiting for
        for task in rest:
            task.cancel()
        if rest:
            # a hard bound: what is still unwinding then (joinly, the MCP library) touches no store
            _, stuck = await asyncio.wait(rest, timeout=CANCEL_JOIN_S)
            if stuck:
                log.warning(
                    "meeting: %d task(s) still ending at the stop, with the store left alone", len(stuck)
                )

    async def _run(self, room_id: int, url: str, stop: asyncio.Event) -> None:
        errors: list[str] = []
        try:
            await self._session(room_id, url, stop, errors)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("meeting room %s ended on an error", room_id)
            if not errors:
                errors.append("the call dropped")
        finally:
            self._tasks.pop(room_id, None)
            self._stops.pop(room_id, None)
            self._finish(room_id, errors[0] if errors else None)

    async def _session(self, room_id: int, url: str, stop: asyncio.Event, errors: list[str]) -> None:
        names = self.state.store.active_names(room_id)
        cfg = self.state.cfg.meeting
        captions = cfg.mode == "captions"
        header = joinly.settings_header(
            hotwords=hotwords(names),
            model=cfg.stt_model,
            voice=cfg.tts_voice,
            participant=PARTICIPANT,
            transcriber=cfg.mode,
        )
        client, handler = joinly.open_client(cfg.joinly_url, header)
        try:
            await client.__aenter__()
        except Exception:
            # a joinly without the captions patch refuses the settings it does not know: that is not "the
            # call dropped", and the room is told what to do
            if captions:
                errors.append(joinly.captions_unpatched_notice())
            raise
        try:
            try:
                if not await joinly.subscribe(client):
                    log.warning("meeting room %s: transcript subscribe failed", room_id)
                try:
                    await client.call_tool(
                        "join_meeting",
                        {"meeting_url": url, "participant_name": PARTICIPANT},
                        timeout=JOIN_TIMEOUT_S,
                    )
                except Exception:
                    errors.append("couldn't join the call")
                    return
                if captions:
                    reason = await joinly.captions_reason(client)
                    if reason is not None:
                        errors.append(joinly.captions_notice(reason))
                        return
                # asked before the call is marked live: the bar must never say live while a command that needs
                # ``_live`` (a snapshot, a voice) still finds no call to act on
                takes_voice = await joinly.takes_voice(client)
                self._mark_live(room_id, captions)
                live = self._live[room_id] = _Live(client, voices=takes_voice)
                try:
                    await self._listen(live, handler, room_id, stop, errors, captions)
                finally:
                    self._live.pop(room_id, None)
                    await self._stop_speech(live)
                    await self._end_share(live)  # leaving ends a share; the call may be over already
            finally:
                await self._leave(client, room_id)
        finally:
            with contextlib.suppress(Exception):
                closing = client.__aexit__(None, None, None)
                await asyncio.wait_for(closing, CANCELLED_WAIT_S if _cancelled() else None)

    async def _leave(self, client: Any, room_id: int) -> None:
        limit = CANCELLED_WAIT_S if _cancelled() else LEAVE_TIMEOUT_S + 3
        try:
            await asyncio.wait_for(
                client.call_tool("leave_meeting", {}, timeout=min(LEAVE_TIMEOUT_S, limit)), timeout=limit
            )
        except Exception:
            log.warning("meeting room %s: leave_meeting failed", room_id)

    def _mark_live(self, room_id: int, captions: bool = False) -> None:
        if self._closed:  # the stop has written this call's end
            return
        row = self.state.store.open_meeting(room_id)
        if row is None:
            return
        self.state.store.set_meeting_live(row.id)
        self._publish(room_id)
        label = PLATFORM_LABEL.get(row.platform, "call")
        self._tell(room_id, f'Transcribing a {label} call as "{PARTICIPANT}".')
        if captions:
            self._tell(room_id, joinly.CAPTIONS_ON_NOTICE)

    async def _listen(
        self,
        live: _Live,
        handler: joinly.Updates,
        room_id: int,
        stop: asyncio.Event,
        errors: list[str],
        captions: bool = False,
    ) -> None:
        client = live.client
        seen: set[tuple[Any, ...]] = set()
        asm = assembler_for(captions)
        queue: deque[Line] = deque()
        warned = False
        last = 0.0
        while not stop.is_set():
            handler.updated.clear()
            try:
                contents = await client.read_resource(RESOURCE)
            except Exception:
                errors.append("the call dropped")
                return
            now = time.monotonic()
            for seg in joinly.segments(contents):
                key = (seg.start, seg.end, seg.text, seg.speaker, seg.role)
                if key in seen:
                    continue
                seen.add(key)
                if seg.role != "participant":
                    continue
                live.turns.hear(self.state.clock.now())
                live.changed.set()
                for line in asm.add(seg, now):
                    warned = self._enqueue(queue, line, room_id, warned)
            for line in asm.poll(now):
                warned = self._enqueue(queue, line, room_id, warned)
            if queue and (not last or now - last >= LINE_GAP_S):
                await self._post_line(room_id, queue.popleft(), live)
                last = time.monotonic()
            timeout = POLL_S if not queue else min(POLL_S, LINE_GAP_S)
            due = asm.due_in(time.monotonic())
            if due is not None:  # the open line is posted when its wall wait ends, not when the sleep does
                timeout = min(timeout, max(due, MIN_WAIT_S))
            await joinly.wait_for(handler, stop, timeout)
        for line in asm.flush():
            queue.append(line)
        while queue:
            await self._post_line(room_id, queue.popleft(), live, ending=True)

    def _enqueue(self, queue: deque[Line], line: Line, room_id: int, warned: bool) -> bool:
        return ingest.enqueue(queue, line, warned, lambda: self._tell(room_id, ingest.OVERFLOW_NOTICE))

    async def _post_line(self, room_id: int, line: Line, live: _Live, *, ending: bool = False) -> None:
        if self._closed:  # a line still in flight when the stop wrote the call's end is not posted
            return
        row = self.state.store.open_meeting(room_id)
        if row is None:
            return
        incoming = ingest.receive(self.state, row, line)
        if incoming is None:
            return
        if incoming.prepared.mentions and says_screen(incoming.prepared.text) and not ending:
            # The picture comes first so the agent this line wakes gets both. A failed picture
            # never holds the line back; the checked line and its call stay together while it waits.
            await self._screen_for_line(room_id, live)
            if self._closed:
                return
        incoming.post(self.state)

    # ------------------------------------------------------------------ voice (§52)
    def voice(self, room_id: int) -> bool:
        """Whether this room's call speaks agents' ``@call`` lines. Off until a person turns it on."""
        return room_id in self._voice

    def set_voice(self, room_id: int, on: bool) -> bool:
        """Turn voice on or off for this room's call. True when that changed it. Turning it off
        drops the lines still waiting; the one being spoken finishes."""
        if on == (room_id in self._voice):
            return False
        if on:
            self._voice.add(room_id)
        else:
            self._voice.discard(room_id)
            live = self._live.get(room_id)
            if live is not None:
                live.turns.clear_pending()
                live.changed.set()
        return True

    def person_posted(self, room_id: int) -> None:
        """A person wrote in the room: the run of agent lines on the call ends (§52.2)."""
        live = self._live.get(room_id)
        if live is not None:
            live.turns.person_posted()

    def speak(
        self, room_id: int, text: str, *, membership_id: int | None = None, answering: bool = False
    ) -> None:
        """Offer one line to the call without delaying its room post (§52.2). ``answering``: the broker
        knows this agent's last batch put a question to it; the line is never parsed for that."""
        if room_id not in self._voice:
            return
        live = self._live.get(room_id)
        body = call_text(text)
        if live is None or body is None:
            return
        line = call_line(body)
        if not line:
            return
        voice = voice_of(self.state.store, membership_id) if live.voices else None
        if not live.turns.offer(
            line, self.state.clock.now(), membership_id, answering=answering, voice=voice
        ):
            self.state.service.call_voice_notice(room_id, live.turns.refusal_notice, membership_id)
            return
        live.changed.set()
        if live.worker is None or live.worker.done():
            try:
                live.worker = asyncio.get_running_loop().create_task(self._speak(room_id, live))
            except RuntimeError:
                live.turns.clear_pending()

    async def _speak(self, room_id: int, live: _Live) -> None:
        """Wait for a speech gap and the interval; reserve the slot until speak_text finishes."""
        while live.turns.pending is not None:
            now = self.state.clock.now()
            stale = live.turns.expire(now)
            if stale is not None:
                if not self._closed:
                    self.state.service.call_voice_notice(room_id, STALE_NOTICE, stale.membership_id)
                return
            line = live.turns.take(now)
            if line is None:
                live.changed.clear()
                pending = live.turns.pending
                at = live.turns.ready_at()
                if pending is None or at is None:
                    return  # cleared meanwhile (voice off, call over): nothing left to wait for
                delay = min(at, pending.queued_at + STALE_S) - now
                try:
                    await asyncio.wait_for(live.changed.wait(), max(0.001, delay))
                except TimeoutError:
                    pass
                continue
            try:
                await self._note_if_muted(room_id, live)
                voice = line.voice

                async def one(sentence: str, voice: str | None = voice) -> str:
                    args: dict[str, str] = {"text": sentence}
                    if voice is not None:
                        args["voice"] = voice  # the patched joinly reads it (deploy/joinly, §52.5)
                    return joinly.reply(
                        await live.client.call_tool("speak_text", args, timeout=SPEAK_TIMEOUT_S)
                    )

                # the bar names the agent from here until speak_text returns, however it returns (§52.13)
                self._set_speaking(room_id, live, line.membership_id)
                # a sentence at a time, so the first plays early (#761); voice off drops the rest
                said = await joinly.speak_by_sentence(one, line.text, lambda: room_id in self._voice)
                if self._closed:
                    return  # the stop has written the call's end: nothing more is said in the room
                if line.voice is not None and voices.NOT_FOUND in said and line.voice not in live.missing:
                    live.missing.add(line.voice)  # once a call for each voice: the room is told, not nagged
                    self._tell(
                        room_id, voices.missing_notice(self.state.store, line.membership_id, line.voice)
                    )
                if said.startswith(INTERRUPTED):
                    self._tell(room_id, "Someone spoke over the line in the call, so it stopped early.")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("meeting room %s: speak_text failed", room_id)
                self._tell(room_id, "Couldn't speak in the call.")
            finally:
                live.turns.finish(line.id)
                self._set_speaking(room_id, live, None)

    def speaking(self, room_id: int) -> str | None:
        """The screen name of the agent whose line is with the call in this room, or None (§52.13). Looked
        up for each frame, so a member that has left (``left_at`` set) names nobody, however long its line
        waited or plays; a lookup that fails names nobody too."""
        live = self._live.get(room_id)
        if live is None or live.speaker is None:
            return None
        try:
            member = self.state.store.get_membership(live.speaker)
        except Exception:  # the bar is a courtesy: a failed lookup names nobody, and never stops a frame
            log.warning("meeting room %s: could not look up who is speaking", room_id)
            return None
        return member.screen_name if member is not None and member.active else None

    def member_left(self, membership_id: int) -> None:
        """A membership ended (leave, removal, a session gone): if its line is with the call, the bar is sent
        again, now naming nobody (§52.13). The line itself goes on; only the name goes."""
        for room_id, live in list(self._live.items()):
            if live.speaker == membership_id:
                self._publish_speaking(room_id)

    def _set_speaking(self, room_id: int, live: _Live, membership_id: int | None) -> None:
        """Live state only: the room's settings frame says it, and nothing is stored. A frame goes out only
        when it changed, so a line with no known speaker sends none. The name is looked up as the frame is
        made (``speaking``), under the frame's guard: a lookup that fails names nobody, and the line is still
        spoken."""
        if live.speaker == membership_id:
            return
        live.speaker = membership_id
        self._publish_speaking(room_id)

    def _publish_speaking(self, room_id: int) -> None:
        try:
            self._publish(room_id)
        except Exception:  # the bar is a courtesy: it must never stop a line or its slot being freed
            log.warning("meeting room %s: could not publish who is speaking", room_id)

    async def _note_if_muted(self, room_id: int, live: _Live) -> None:
        """Once per call, when voice is on and the bot's own button says it is muted (#853).

        Unknown (no tool, no button, an error) is not a mute: the line is still spoken, and the next
        line asks again until the room has been told. The check does not click the button."""
        if live.mute_told or room_id not in self._voice:
            return
        try:
            if live.reads_mute is None:
                live.reads_mute = await joinly.has_tool(live.client, "mute_status")
            if not live.reads_mute:
                return
            result = await asyncio.wait_for(
                live.client.call_tool("mute_status", {}, timeout=MUTE_TIMEOUT_S),
                MUTE_TIMEOUT_S + 1,
            )
            claimed = joinly.mute_claimed(result)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("meeting room %s: mute status failed", room_id)
            return
        if claimed is True:
            live.mute_told = True
            self._tell(room_id, MUTE_NOTICE)

    async def _stop_speech(self, live: _Live) -> None:
        live.turns.clear_pending()
        worker = live.worker
        if worker is not None and not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    # ---------------------------------------------------------------- unmute (§52.12)
    def request_unmute(self, room_id: int) -> str | None:
        """A person asks the server's bot to unmute itself, once. None when that is under way; the room
        hears how it went. Otherwise why not, as a sentence for them. Only a person's command reaches here."""
        live = self._live.get(room_id)
        if live is None:
            return "The bot is not in the call yet."
        if live.unmute_busy:
            return "An unmute is already under way. Try again in a moment."
        try:
            task = asyncio.get_running_loop().create_task(self._unmute(room_id, live))
        except RuntimeError:
            return "The meeting bridge is not running."
        live.unmute_busy = True
        self._side.add(task)
        task.add_done_callback(self._side.discard)
        return None

    async def _unmute(self, room_id: int, live: _Live) -> None:
        """Call ``unmute_yourself`` once. joinly's own words are not repeated in the room."""
        notice = "Couldn't unmute the bot in the call."
        try:
            if not await joinly.has_tool(live.client, "unmute_yourself"):
                notice = "This meeting server cannot unmute."
            else:
                await asyncio.wait_for(
                    live.client.call_tool("unmute_yourself", {}, timeout=UNMUTE_TIMEOUT_S),
                    UNMUTE_TIMEOUT_S + 2,
                )
                notice = "The bot unmuted itself in the call."
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("meeting room %s: unmute_yourself failed", room_id)
            notice = "Couldn't unmute the bot in the call."
        finally:
            live.unmute_busy = False
        self._tell(room_id, notice)

    # --------------------------------------------------------------- snapshot (§52)
    def request_snapshot(self, room_id: int, asker: Asker) -> str | None:
        """A person asks for a picture of the call. None when it is under way: it is posted in the room
        as that person's message when it arrives. Otherwise why not, as a sentence for them."""
        live = self._live.get(room_id)
        if live is None:
            return "The bot is not in the call yet."
        why = self._gate(live)
        if why is not None:
            return why
        try:
            task = asyncio.get_running_loop().create_task(self._snapshot(room_id, live, asker))
        except RuntimeError:
            return "The meeting bridge is not running."
        self._side.add(task)
        task.add_done_callback(self._side.discard)
        return None

    def _gate(self, live: _Live) -> str | None:
        """At most one snapshot every ``SNAPSHOT_GAP_S`` in a call, from any of the three ways to ask."""
        now = self.state.clock.now()
        if live.last_snapshot is not None and now - live.last_snapshot < SNAPSHOT_GAP_S:
            return f"A snapshot was taken less than {SNAPSHOT_GAP_S:.0f} seconds ago. Try again in a moment."
        live.last_snapshot = now
        return None

    async def _screen_for_line(self, room_id: int, live: _Live) -> None:
        why = self._gate(live)
        if why is not None:
            self._tell(room_id, why)
            return
        await self._snapshot(room_id, live, None)

    async def _snapshot(self, room_id: int, live: _Live, asker: Asker | None) -> None:
        """Ask joinly for the picture, keep it as a room file and post it. ``asker`` is the person
        who asked, or None when a line on the call did: then the file and its message are from the
        call. Any failure is one sentence in the room."""
        att = self.state.attachments
        try:
            if att is None:
                raise NoFrame("This broker keeps no files.")
            result = await asyncio.wait_for(
                live.client.call_tool("get_video_snapshot", {}, timeout=SNAPSHOT_TIMEOUT_S),
                SNAPSHOT_TIMEOUT_S + 2,
            )
            data, _kind = frame_from(result, att.max_bytes)
            if self._closed:  # the stop has written the call's end: no file and no card
                return
            post_snapshot(self.state, room_id, asker, data)
        except NoFrame as e:
            self._tell(room_id, str(e))
        except Exception:
            log.warning("meeting room %s: snapshot failed", room_id)
            self._tell(room_id, "Couldn't get a snapshot of the call.")

    # ------------------------------------------------------- share a picture (§52.9)
    def sharing(self, room_id: int) -> bool:
        """Whether a picture is being shown in this room's call (for the bar)."""
        live = self._live.get(room_id)
        return live is not None and live.sharing is not None

    def request_share(self, room_id: int, data: bytes, name: str, asker: Asker) -> str | None:
        """A person asks for ``data`` (a PNG or JPEG the command already checked) to be shown in the call.
        None when it is under way; the room hears how it went. Otherwise why not, as a sentence for them.
        Only a person's command reaches here: no call line, no agent message and no tool does."""
        live = self._live.get(room_id)
        if live is None:
            return "The bot is not in the call yet."
        if live.sharing is not None or live.share_busy:
            return share.BUSY
        try:
            task = asyncio.get_running_loop().create_task(self._share(room_id, live, data, name, asker))
        except RuntimeError:
            return "The meeting bridge is not running."
        live.share_busy = True
        self._side.add(task)
        task.add_done_callback(self._side.discard)
        return None

    def request_stop_share(self, room_id: int) -> str | None:
        """A person ends the share. None when it is under way, else why not."""
        live = self._live.get(room_id)
        if live is None:
            return "The bot is not in the call yet."
        if live.sharing is None:
            return share.NOT_SHARING
        if live.share_busy:
            return "A share is starting or stopping. Try again in a moment."
        try:
            task = asyncio.get_running_loop().create_task(self._unshare(room_id, live))
        except RuntimeError:
            return "The meeting bridge is not running."
        live.share_busy = True
        self._side.add(task)
        task.add_done_callback(self._side.discard)
        return None

    async def _share(self, room_id: int, live: _Live, data: bytes, name: str, asker: Asker) -> None:
        notice: str
        try:
            if not await joinly.has_tool(live.client, "share_image"):
                notice = (
                    "This meeting server cannot share a picture: it needs the joinly patch of"
                    " deploy/joinly (DEPLOY.md)."
                )
            else:
                await asyncio.wait_for(
                    live.client.call_tool(
                        "share_image", {"image": share.encode(data)}, timeout=SHARE_TIMEOUT_S
                    ),
                    SHARE_TIMEOUT_S + 3,
                )
                live.sharing = name
                notice = f"{asker.name} is sharing {name} in the call. /meeting share stop ends it."
        except asyncio.CancelledError:
            raise
        except Exception as e:
            notice = self._share_failure(str(e))
            log.warning("meeting room %s: share_image failed", room_id)
        finally:
            live.share_busy = False
        self._publish(room_id)
        self._tell(room_id, notice)

    @staticmethod
    def _share_failure(text: str) -> str:
        """The sentence for a share that did not start. joinly's own words are matched, never repeated."""
        if share.host_refused(text):
            return share.NOT_ALLOWED
        if "only supported in a zoom call" in text.lower():
            return "Sharing a picture works only in a Zoom call."
        return "Couldn't share the picture in the call."

    async def _unshare(self, room_id: int, live: _Live) -> None:
        notice = "The bot stopped sharing."
        try:
            await asyncio.wait_for(
                live.client.call_tool("stop_share_image", {}, timeout=SHARE_TIMEOUT_S), SHARE_TIMEOUT_S + 3
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("meeting room %s: stop_share_image failed", room_id)
            notice = "Couldn't stop the share from here. Stop it in Zoom if it is still showing."
        finally:
            live.sharing = None  # the bar must not say sharing for a share the bot no longer holds
            live.share_busy = False
        self._publish(room_id)
        self._tell(room_id, notice)

    async def _end_share(self, live: _Live) -> None:
        """Leaving or a call that is ending: stop a picture that is showing, once, without a word to the room
        (the call's own notice says it is over). The call may be gone already, so any failure is quiet."""
        if live.sharing is None:
            return
        live.sharing = None
        limit = CANCELLED_WAIT_S if _cancelled() else LEAVE_TIMEOUT_S + 3
        try:
            await asyncio.wait_for(
                live.client.call_tool("stop_share_image", {}, timeout=min(LEAVE_TIMEOUT_S, limit)), limit
            )
        except Exception:
            log.debug("meeting: stop_share_image on leaving failed")

    def _tell(self, room_id: int, text: str) -> None:
        """A notice in the room, unless the stop has closed the bridge: the store may be closed by then."""
        if not self._closed:
            self.state.service.notice_in(room_id, text)

    def _publish(self, room_id: int) -> None:
        """The room's settings frame (the bar), unless the stop has closed the bridge."""
        if not self._closed:
            self.state.service.publish_settings(room_id)

    def _finish(self, room_id: int, error: str | None) -> None:
        if self._closed:  # the stop wrote this call's end already, and the store may be closed (#1036)
            return
        # a call does not outlive the process, and its voice (and its talker) does not outlive the call
        self._voice.discard(room_id)
        if self.state.talker is not None:
            self.state.talker.call_ended(room_id)
        try:
            row = self.state.store.open_meeting(room_id)
            if row is not None:
                self.state.store.end_meeting(row.id, error)
            self.state.service.publish_settings(room_id)
            note = self._notice(room_id, error)
            if note:
                self.state.service.notice_in(room_id, note)
        except Exception:
            log.warning("meeting room %s: could not record the end", room_id)

    def _notice(self, room_id: int, error: str | None) -> str | None:
        reason = self._reasons.pop(room_id, None)
        if reason == "leave":
            return None
        if error:
            return f"The call ended: {error}."
        if reason == "the room closed":
            return "The call ended because the room closed."
        if reason == "the broker stopped":
            return "The call ended because the broker stopped."
        return None
