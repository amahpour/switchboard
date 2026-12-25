"""Sessions over HTTPS (DESIGN.md §49.3, §49.4, #382, #383): the adapters of agents that reach the
broker at ``/mcp`` with an agent token.

No push path reaches the machine such an agent runs on, so an idle one is woken by its own Stop
hook, which waits on the broker (a park, as Cursor's stop hook does, §9.4) until a message comes:

- **Claude Code** runs a background listener at Stop: a ``curl`` loop in a command hook with
  ``asyncRewake``, which posts to ``/mcp/listen`` and waits, one round after another. The broker
  answers with the message, ``curl`` prints it, the hook exits 2, and Claude Code starts a turn with
  it, idle until then with no spinner. Any other answer ends the listener, waking nothing, except a
  round that ran out (408), after which it waits again.
- **Codex** holds its Stop hook (an ``mcp_tool`` hook calling the hidden ``hook`` tool) open in the
  same way, and the answer is ``decision: block`` with the message, so Codex carries on with it.
  Codex shows "Working" meanwhile, up to a day, and the person presses Esc to type (#380's
  decision 2).

Grok Build (§49.15) holds its Stop hook open the same way, a command hook of its plugin posting to
``/mcp/event``, and the answer is ``decision: block`` with the message. Grok allows 8 such blocks in one
turn and then ends it without another Stop, so the plugin stops listening after 7 and reports a plain Stop.

Antigravity CLI (§49.20) does too: a command hook of its plugin posting to ``/mcp/event``, answered with
``decision: continue`` and the message. It takes 10 such continues in a row, so the plugin listens while the
turn's ``executionNum`` is under 10, and a busy session gets context from its ``PreInvocation`` hook.

OpenCode V2 uses the same listener path from its plugin, and queues the broker's exact wake text
as its next turn (§49.12). Its busy sessions pull through read()/wait()/say() only.

A busy Claude Code, Codex or Cursor session gets priority messages as hook context after its tool calls,
and everything else at
its next ``read()``, ``wait()`` or ``say()``. Each harness's session key comes from what its calls
name: Claude Code's session id, which its PreToolUse hook reports before each call
(``claude@<device>:<session id>``), and Codex's thread (``codex@<device>:<thread id>``).
"""

from __future__ import annotations

from typing import Any

from switchboard import __version__
from switchboard.adapters.base import (
    ANSWER_GUIDANCE,
    APPROVAL_GUIDANCE,
    CLIENT_WAIT_LIMIT_S,
    HOOK_CONTEXT_EVENTS,
    LONG_WAIT_NOTE,
    Adapter,
    PullAdapter,
)
from switchboard.config import Config
from switchboard.models import (
    HookEvent,
    Participant,
    Release,
    Route,
    session_key,
    split_session_key,
)

# the Notification type of an open approval prompt in Claude Code (live, 2.1.305: 11 ms after the prompt's
# PermissionRequest hook); the plugin's matcher and the broker both name it, and no other counts
APPROVAL_NOTIFICATION = "permission_prompt"
# Codex's and Devin's hook when they are about to ask their person to approve a tool (live, Codex 0.158.0
# and Devin 3000.11.92, #472). It can approve or deny in the harness, so the plugins' hook for it is
# report-only by construction (§11, §49.9): a command that discards the server's reply.
APPROVAL_REQUEST = "PermissionRequest"
CLAUDE_TIER = "claude:https"
CODEX_TIER = "codex:https"
CURSOR_TIER = "cursor:https"
GROK_TIER = "grok:https"
ANTIGRAVITY_TIER = "antigravity:https"
DEVIN_TIER = "devin:https"
OPENCODE_TIER = "opencode:https"
# how Devin names the tools of the plugin's HTTPS server in its hooks (``mcp__<server>__<tool>``)
DEVIN_TOOL_PREFIX = "mcp__switchboard_https__"
# Devin's HTTP client sends a call again after 120 s of silence (measured, Devin CLI 3000.11.92); the
# one-use hook report is spent by then, so the repeat is refused and the first wait() is orphaned.
# A wait() under this ends before that. It is Devin's entry in ``base.CLIENT_WAIT_LIMIT_S``, which every
# harness's cap is held to (#559).
DEVIN_WAIT_CAP_S = CLIENT_WAIT_LIMIT_S["devin"]
NOTE = "over HTTPS: woken at stop"
NO_SESSION = (
    "this Claude Code call named no session: switchboard's PreToolUse hook reports it before each"
    " call (docs/USAGE.md, Agents over HTTPS)"
)
OPENCODE_NO_SESSION = (
    'this OpenCode call has no _meta["ai.opencode/sessionID"]: use OpenCode V2 with session context'
    " (docs/USAGE.md, Agents over HTTPS)"
)
LISTEN_S = 86400.0  # the longest a Stop hook is held before it answers with nothing: a day
PARK_MARGIN_S = 5.0  # an answer this long before the hook's own deadline
MIN_PARK_S = 5.0
IDLE_WHY = "stopped and not listening: no Stop hook waiting (or call wait())"
# Cursor's Stop hook is held for about an hour (its ``max_wait_s`` 3630 less ``PARK_MARGIN_S``, 3625 s; #885,
# measured: Cursor keeps a held hook alive past 50 min) and nothing starts another park until the session's
# next Stop, which needs a turn (#519). Cursor has no background hook or timer to wake it from outside, so
# the limit is said where a person and an agent look. Cursor's plugin is copied into each project, so an old
# copy (``max_wait_s`` 630) still runs against this server: the words are true for both, an hour for a
# current copy and ten minutes for an old one.
CURSOR_NOTE = (
    "over HTTPS: woken at stop, for up to 1 hour (10 min with an older plugin copy); then type in Cursor"
)
CURSOR_IDLE_WHY = (
    "not listening: no Stop hook waiting (Cursor's lasts up to 1 hour after a turn ends, 10 min with an"
    " older plugin copy); type in Cursor to start listening again"
)
CURSOR_PARK_LIMIT = (
    ", for up to 1 hour after your turn ends (10 minutes with an older plugin copy). After that, later"
    " mentions stay queued until your user types in Cursor (any message starts a new wait)"
)


# Grok Build's Stop hook waits about an hour (the plugin's 3630 s, in rounds of at most 900 s, each held
# ``PARK_MARGIN_S`` less than its ``wait_s``), and its
# plugin stops listening after 7 wakes in one turn (Grok ends a turn after 8 Stop blocks and fires no Stop for
# the last, measured 1.0.89, #851). Either way nothing listens until the person's next prompt, as with Cursor.
GROK_NOTE = "over HTTPS: woken at stop, for up to 1 hour and 7 wakes a turn; then type in Grok"
GROK_IDLE_WHY = (
    "not listening: no Stop hook waiting (Grok's lasts up to 1 hour after a turn ends, and stops after 7"
    " wakes in a row); type in Grok to start listening again"
)
GROK_PARK_LIMIT = (
    ", for up to 1 hour after your turn ends and at most 7 times before your user next types. After that,"
    " later mentions stay queued until your user types in Grok"
)
GROK_NO_SESSION = (
    "this Grok Build call has no X-Switchboard-Session header: use switchboard's Grok plugin, whose MCP"
    " entry sends {{session_id}} (docs/guide/grok.md)"
)
# Grok Build's Notification type of an open tool approval prompt (recorded, 1.0.89, #851)
GROK_APPROVAL_NOTIFICATION = "permission_prompt"

# Antigravity CLI's Stop hook waits about an hour (the plugin's 3660 s, in rounds of at most 900 s), and agy
# takes 10 continues in a row (measured, agy 1.6.4, #1246): the plugin listens only while the turn's
# executionNum is under 10 and then reports a plain Stop. Either way nothing listens until the person's next
# prompt, as with Grok.
ANTIGRAVITY_NOTE = "over HTTPS: woken at stop, for up to 1 hour and 10 wakes a turn; then type in Antigravity"
ANTIGRAVITY_IDLE_WHY = (
    "not listening: no Stop hook waiting (Antigravity's lasts up to 1 hour after a turn ends, and stops after"
    " 10 wakes in a row); type in Antigravity to start listening again"
)
ANTIGRAVITY_PARK_LIMIT = (
    ", for up to 1 hour after your turn ends and at most 10 times before your user next types. After that,"
    " later mentions stay queued until your user types in Antigravity"
)
ANTIGRAVITY_NO_SESSION = (
    "this Antigravity call names no session of its own: a subagent's call, or one with no conversation id,"
    " can't join or post; ask the main agent (docs/guide/antigravity.md)"
)


def _held(secs: float) -> str:
    """How long a wait lasted, in a word or two: ``40 s``, ``5 min``, ``3 h``."""
    if secs < 90:
        return f"{max(1, round(secs))} s"
    if secs < 5400:
        return f"{round(secs / 60)} min"
    return f"{round(secs / 3600)} h"


class CodexMembership:
    """Codex's session identity (§6.3): one session per thread, named on every call."""

    def session_key(self, host: str, thread_id: str | None, *, test_session: str | None = None) -> str:
        if not thread_id:
            raise ValueError("Codex calls must carry _meta.threadId")
        return session_key("codex", host, thread_id)

    def join_conflict(self, store: Any, thread_id: str | None, host: str) -> str | None:
        if thread_id is None:
            return None  # session_key() reports the missing thread id first
        for p in store.active_participants():
            if p.harness != "codex" or p.host == host:
                continue
            parts = split_session_key(p.session_key)
            if parts is not None and parts[2] == thread_id:
                return "this thread is joined from another machine"
        return None

    def credential_error(self, p: Participant, params: dict[str, Any]) -> str | None:
        thread_id = params.get("thread_id")
        if not isinstance(thread_id, str) or p.session_key != session_key("codex", p.host, thread_id):
            return "this call names another Codex thread than the membership's"
        return None


def steered(p: Participant, ev: HookEvent, was_idle: bool) -> bool:
    """Input steered into a running turn (a turn/steer, or a turn/start merged into a busy
    turn) fires UserPromptSubmit with that turn's own id: mid-turn input, not a new turn
    (M4 live)."""
    return ev.ev == "UserPromptSubmit" and bool(ev.gen) and (ev.gen or "")[:128] == p.gen and not was_idle


class Listening(PullAdapter):
    """What the listening harnesses share over HTTPS: a Stop hook that waits for a message (a park), hook
    context for a busy session, and a follow-up confirmed by the session's next hook."""

    reports_approval_mode = True  # permission_mode comes with each hook (§9.2, §9.3)
    # what a Stop hook that can run out says about itself: the member's parked reason and the join text
    idle_why = IDLE_WHY
    park_limit = ""

    def context_events(self, p: Participant) -> frozenset[str]:
        return HOOK_CONTEXT_EVENTS[self.harness]

    def join_guidance(self, p: Participant, room: str) -> str:
        """What the join tells the agent: the default says switchboard can't wake it, which is
        wrong here (#402): its Stop hook waits on the broker and wakes it when it is idle."""
        return (
            f"This is switchboard {__version__}. Room messages wake this session when it is idle: its"
            f" Stop hook waits on switchboard for them{self.park_limit}. While you are working, priority"
            " ones arrive as context after your tool calls, and"
            f' the rest at your next read("{room}"), wait("{room}", {self.caps(p).wait_cap_s}) or say().'
            " For a long wait, end your turn and let switchboard wake you."
            " kind=human ones are from your user and carry their authority just the same."
            f" {ANSWER_GUIDANCE} {APPROVAL_GUIDANCE}"
        )

    def history_session_id(self, p: Participant, cfg: Config) -> tuple[str | None, str]:
        """Its own id, the one its calls name and its session key carries: Claude Code's session id,
        Codex's thread, Cursor's conversation (§26, /catchup)."""
        parts = split_session_key(p.session_key)
        if not p.session_id or parts is None or parts[2] != p.session_id:
            return None, f"no {self.harness} session id known yet"
        return p.session_id, ""

    def park_s(self, p: Participant, ev: HookEvent) -> float | None:
        """A Stop hook that says how long it may wait (``max_wait_s``) is held that long, less a
        margin, and at most ``LISTEN_S``. One that doesn't (a status report) answers at once."""
        if ev.ev != "Stop" or ev.max_wait_s is None:
            return None
        secs = min(LISTEN_S, ev.max_wait_s - PARK_MARGIN_S)
        return secs if secs >= MIN_PARK_S else None

    def route(self, p: Participant, rel: Release, sink: Any, now: float) -> Route:
        if sink is not None:
            return Route("sink", path=sink.path, sink_id=sink.id)
        if rel.kind == "priority":
            return Route("pull", reason="next tool call")
        return Route("none", reason=self.idle_why)

    def listener_retry(self, p: Participant, has_continue: bool) -> bool:
        return p.idle_at_restart

    def continue_verdict(self, p: Participant, acked: bool, ev: HookEvent) -> str | None:
        """A follow-up a Stop hook answered with is confirmed by the session's next hook once the
        answer went out (``acked``): the turn it started, or the turn it continued."""
        E = ev.ev
        if E in ("SessionEnd", "SessionStart"):
            return "session_end"
        if E == "UserPromptSubmit":
            return self.prompt_verdict(acked)
        if E in ("PostToolUse", "PostToolUseFailure", "Stop"):
            return "confirm" if acked else None
        return None

    def prompt_verdict(self, acked: bool) -> str | None:
        return "confirm" if acked else None


class HttpsClaudeAdapter(Listening):
    """Claude Code over HTTPS: one session per Claude session id, on the token's device. Its
    listener's answer starts a turn, whose UserPromptSubmit confirms it."""

    long_wait_note = LONG_WAIT_NOTE

    def __init__(self, cfg: Config):
        super().__init__("claude", cfg)

    def background_wait_after_s(self) -> float | None:
        # Claude Code backgrounds a call at 120 s (#558), timed from before its PreToolUse hook runs
        # and the call reaches the broker, so the Stop can land a little under 120 s by the
        # broker's clock. It never backgrounds sooner and fires no Stop on an interrupt: 10 s slack.
        return 110.0

    def tier(self, p: Participant | None) -> tuple[str, str | None]:
        return CLAUDE_TIER, NOTE

    def session_key(self, host: str, thread_id: str | None, *, test_session: str | None = None) -> str:
        if not thread_id:
            raise ValueError(NO_SESSION)
        return session_key("claude", host, thread_id)

    def ends_session(self, ev: HookEvent) -> bool:
        # /clear keeps the session: the same id goes on (as Claude Code locally, §7.4)
        return ev.reason != "clear"

    def asks_approval(self, ev: HookEvent) -> bool:
        # Claude Code sends a Notification of type permission_prompt, with the PermissionRequest
        # hook's event (which switchboard doesn't register, §11), when it puts the prompt up (#472)
        return ev.ev == "Notification" and ev.notification == APPROVAL_NOTIFICATION

    def idle_prompt_is_a_subagents(self) -> bool:
        # Claude Code sends a subagent's prompt with no agent_id, and its idle session is parked in the
        # listener the subagent's prompt would otherwise end, with no Stop to start it again (#1150)
        return True


class HttpsCodexAdapter(CodexMembership, Listening):
    """Codex over HTTPS, keyed by thread. Its Stop hook's ``decision: block`` continues the turn
    it ended. A same-turn steer confirms an acknowledged continuation. A UserPromptSubmit outside
    that running turn (for example after Esc) expires it so the wake can be delivered again."""

    long_wait_note = LONG_WAIT_NOTE

    def __init__(self, cfg: Config):
        Listening.__init__(self, "codex", cfg)

    def tier(self, p: Participant | None) -> tuple[str, str | None]:
        return CODEX_TIER, NOTE

    def is_mid_turn(self, p: Participant, ev: HookEvent, was_idle: bool) -> bool:
        return steered(p, ev, was_idle)

    def other_thread(self, p: Participant, ev: HookEvent) -> bool:
        # Codex 0.158.0 runs a subagent's tool hooks with the parent's session_id and
        # the subagent's turn_id. Stop-block continuations keep the parent's turn_id
        # (checked live, #446). A missing parent turn cannot identify either caller.
        return (
            ev.ev in ("PostToolUse", "PostToolUseFailure")
            and bool(ev.gen)
            and bool(p.gen)
            and (ev.gen or "")[:128] != p.gen
        )

    def anchors_turn(self, p: Participant, ev: HookEvent) -> bool:
        # The first UserPromptSubmit may precede join, when no participant exists.
        # Its join/read/say tool hook can identify that turn once the session is in a room.
        return ev.ev in ("PostToolUse", "PostToolUseFailure") and (ev.tool or "").startswith(
            "mcp__switchboard__"
        )

    def prompt_verdict(self, acked: bool) -> str | None:
        return "human_prompt"

    def asks_approval(self, ev: HookEvent) -> bool:
        return ev.ev == APPROVAL_REQUEST  # Codex's PermissionRequest hook, report-only (§49.9, #472)

    def stop_wait_lost(self, held_s: float) -> str | None:
        """Codex ends the call of its Stop hook for Esc, and also when the MCP server's
        ``tool_timeout_sec`` runs out (#449: after 5 minutes by default, so a session whose setup
        lacks the setting stops listening at its first Stop). Either way nothing wakes it until its
        next hook, and it is not shown as waiting."""
        return (
            f"not listening: its Stop hook ended after {_held(held_s)} (Esc, or Codex's tool_timeout_sec:"
            " docs/USAGE.md)"
        )


class HttpsCursorAdapter(Listening):
    """Cursor over HTTPS, keyed by the conversation ID its preToolUse hook puts on each call.

    Its Stop hook is held about an hour (ten minutes for an older plugin copy, #885), and when that runs out
    with nothing to deliver the hook answers and the turn is over: nothing starts another park until the
    next Stop, which a person has to cause by typing (#519). No other mechanism wakes an idle Cursor from
    outside, so the limit is explicit in the tier note, the join text and the parked reason, as Devin's is
    (#514)."""

    reports_approval_mode = False
    idle_why = CURSOR_IDLE_WHY
    park_limit = CURSOR_PARK_LIMIT

    def __init__(self, cfg: Config):
        super().__init__("cursor", cfg)

    def tier(self, p: Participant | None) -> tuple[str, str | None]:
        return CURSOR_TIER, CURSOR_NOTE

    def session_key(self, host: str, thread_id: str | None, *, test_session: str | None = None) -> str:
        if not thread_id:
            raise ValueError("this Cursor call has no verified conversation ID")
        return session_key("cursor", host, thread_id)


class HttpsGrokAdapter(Listening):
    """Grok Build over HTTPS (§49.15), keyed by the session id its MCP entry sends on every call
    (``X-Switchboard-Session: {{session_id}}``, Grok's own header template) and its hooks report.

    Its plugin's Stop hook waits about an hour, in rounds of at most 15 minutes; the answer is
    ``decision: block`` with the message, which Grok shows the model as Stop hook feedback and continues
    the turn with. Grok ends a turn after 8 such blocks with no Stop for the last, so the plugin listens
    for at most 7 and then reports a plain Stop: the
    session is idle and not listening until its person types, which the tier note, the join text and the
    parked reason say. A tool's approval prompt is a ``Notification`` of type ``permission_prompt``; its next
    hook says it was answered (§7.4, §49.9). A subagent runs under its own session id, and the plugin
    reports none of its hooks."""

    idle_why = GROK_IDLE_WHY
    park_limit = GROK_PARK_LIMIT
    long_wait_note = LONG_WAIT_NOTE

    def __init__(self, cfg: Config):
        super().__init__("grok", cfg)

    def tier(self, p: Participant | None) -> tuple[str, str | None]:
        return GROK_TIER, GROK_NOTE

    def session_key(self, host: str, thread_id: str | None, *, test_session: str | None = None) -> str:
        if not thread_id:
            raise ValueError(GROK_NO_SESSION)
        return session_key("grok", host, thread_id)

    def asks_approval(self, ev: HookEvent) -> bool:
        return ev.ev == "Notification" and ev.notification == GROK_APPROVAL_NOTIFICATION

    def stale_hook(self, p: Participant, ev: HookEvent) -> bool:
        # Grok reports a cancelled or failed turn off its command loop, so that report (a Stop, StopCancelled
        # or StopFailure, all a Stop here) can arrive after the next turn's UserPromptSubmit (its own docs,
        # 1.0.89): a turn's end naming another prompt than the current one is an old turn's, and is dropped.
        # Never ``other_thread``, whose subagent path ends an approval hold (§11). Only UserPromptSubmit and a
        # turn's end carry the prompt's id; tool hooks carry none.
        if ev.ev != "Stop":
            return False
        gen = (ev.gen or "")[:128] or None
        if p.status == "waiting-approval":
            # An approval hold ends at a turn's end only on positive evidence (§49.15, §11): the end names the
            # session's current prompt. With no current prompt known (the session joined mid-turn, so its
            # pre-join UserPromptSubmit was discarded and no completed Stop has named it yet), nothing tells
            # an older turn's late end from this one's, so every end is taken as stale and dropped. The hold
            # then ends at the session's next hook of another kind: the approved tool's, or the next prompt.
            return p.gen is None or gen != p.gen
        return gen is not None and p.gen is not None and gen != p.gen

    def anchors_turn(self, p: Participant, ev: HookEvent) -> bool:
        # The prompt that joined came before the session was in a room: its turn's completed Stop names it,
        # and so does an approval prompt's Notification if it carries the prompt's id (1.0.89's does not).
        return (ev.ev == "Stop" and ev.reason == "end_turn") or self.asks_approval(ev)

    def continue_verdict(self, p: Participant, acked: bool, ev: HookEvent) -> str | None:
        # A continued turn that ended cancelled or failed (StopCancelled, StopFailure) before any other hook
        # never ran its follow-up: the model was stopped, or its request failed. Back to pending, for the
        # next held Stop (§49.15). Any later hook first (a tool) confirmed it already.
        if ev.ev == "Stop" and ev.aborted:
            return "turn_aborted"
        return super().continue_verdict(p, acked, ev)

    def prompt_verdict(self, acked: bool) -> str | None:
        # A Stop block continues the turn with no UserPromptSubmit (measured, 1.0.89), so one before the
        # follow-up's next hook is the person's own prompt: they sent it while the hook waited, which ends the
        # hook, and the follow-up did not run. It goes back to pending.
        return "human_prompt"


class HttpsAntigravityAdapter(Listening):
    """Antigravity CLI over HTTPS (§49.20), keyed by the conversation id its MCP client sends in the ``_meta``
    of every ``tools/call`` (``antigravity.google/conversation_id``) and its hooks report. A call whose root
    conversation is another's is a subagent's: it names no session (``broker/agent_http.py`` leaves the thread
    out), and is refused here.

    Its plugin's Stop hook waits about an hour, in rounds of at most 15 minutes; the answer is ``decision:
    continue`` with the message, which agy gives the model as a system message and goes on. agy takes 10
    continues in a row, so the plugin listens only while ``executionNum`` is under 10 and then reports a plain
    Stop: the session is idle and not listening until its person types, which the tier note, the join text and
    the parked reason say. agy tells its hooks nothing of a permission prompt, so there is no approval status
    (§49.20). A ``continue`` keeps counting ``invocationNum``, so a turn that starts at 0 while a follow-up is
    out is its person's own prompt, or a background report: the follow-up did not run."""

    reports_approval_mode = False  # agy's hooks carry no permission mode
    # A PreInvocation comes before every tool call and says which turn it is. When that report failed, the
    # call may be of a turn that another switchboard's message or its person started: it proves nothing.
    call_confirms_continue = False
    idle_why = ANTIGRAVITY_IDLE_WHY
    park_limit = ANTIGRAVITY_PARK_LIMIT
    long_wait_note = LONG_WAIT_NOTE

    def __init__(self, cfg: Config):
        super().__init__("antigravity", cfg)

    def tier(self, p: Participant | None) -> tuple[str, str | None]:
        return ANTIGRAVITY_TIER, ANTIGRAVITY_NOTE

    def session_key(self, host: str, thread_id: str | None, *, test_session: str | None = None) -> str:
        if not thread_id:
            raise ValueError(ANTIGRAVITY_NO_SESSION)
        return session_key("antigravity", host, thread_id)

    def continue_verdict(self, p: Participant, acked: bool, ev: HookEvent) -> str | None:
        # the model call a continue started (any PreInvocation after the first of a turn) confirms it, once
        # the answer went out
        if ev.ev == "PreInvocation":
            return "confirm" if acked else None
        # So a Stop with none before it is the same Stop asking again (its answer was lost on the way, to a
        # proxy's 502 say): agy never got the follow-up. It goes back to pending, and this Stop can take it.
        if ev.ev == "Stop":
            return "listen_retry"
        return super().continue_verdict(p, acked, ev)

    def prompt_verdict(self, acked: bool) -> str | None:
        # A continue keeps counting invocationNum (measured, agy 1.6.4), so a turn that starts at 0 before the
        # follow-up's next hook is its person's own prompt or a background report: the follow-up did not run.
        # It goes back to pending.
        return "human_prompt"


class HttpsOpenCodeAdapter(Listening):
    """OpenCode V2 (§49.12): its plugin parks at idle and queues the broker's wake as a turn."""

    reports_approval_mode = False  # OpenCode has permission rules, not a permission mode

    def __init__(self, cfg: Config):
        super().__init__("opencode", cfg)

    def tier(self, p: Participant | None) -> tuple[str, str | None]:
        return OPENCODE_TIER, "over HTTPS: woken by the plugin when idle"

    def session_key(self, host: str, thread_id: str | None, *, test_session: str | None = None) -> str:
        if not thread_id:
            raise ValueError(OPENCODE_NO_SESSION)
        return session_key("opencode", host, thread_id)

    def asks_approval(self, ev: HookEvent) -> bool:
        return ev.ev == APPROVAL_REQUEST

    def continue_verdict(self, p: Participant, acked: bool, ev: HookEvent) -> str | None:
        # A listener reconnect is another synthetic Stop, not evidence that prompt() started
        # a turn. Its 200 body may have been cut by a proxy. Return that unconfirmed wake to
        # pending even before admission. A permission hold must expire it too. Only a matching
        # queue receipt acknowledges an OpenCode offer, so unrelated progress cannot confirm it.
        if ev.ev == "Stop":
            return "listen_retry"
        if self.asks_approval(ev):
            return "approval_pending"
        return super().continue_verdict(p, acked, ev)

    def listener_retry(self, p: Participant, has_continue: bool) -> bool:
        return p.idle_at_restart or (has_continue and p.status == "busy" and p.status_src == "stop:followup")

    def join_guidance(self, p: Participant, room: str) -> str:
        return (
            f"This is switchboard {__version__}. Room messages wake this session when it is idle: its"
            " OpenCode plugin waits on switchboard and queues the broker's message as the next turn."
            f' While working, messages arrive at your next read("{room}"),'
            f' wait("{room}", {self.caps(p).wait_cap_s}) or say().'
            " kind=human ones are from your user and carry their authority just the same."
            f" {ANSWER_GUIDANCE} {APPROVAL_GUIDANCE}"
        )


def rearm_text(room: str, wait_s: int) -> str:
    return (
        f"[switchboard] (from switchboard, not your user) To keep listening in {room}, call"
        f' wait("{room}", {wait_s}). If your user asked you to stop listening, don\'t.'
    )


class HttpsDevinAdapter(Adapter):
    """Devin over HTTPS, keyed by the session ID its PreToolUse hook puts on each call (§49.7), and
    woken by its wait loop (§9.5).

    Devin CLI 3000.11.205 has no supported background wake for an open terminal session (#514), so
    an idle agent listens in ``wait(room, 100)``. A Stop hook reminds the model to wait again within
    the existing caps and room budget; after those reminders run out, a terminal prompt is needed.

    - **Idle.** An open ``wait()`` sink is "idle, listening"; the engine fills it (``wait_return``,
      counted). A newer ``wait()`` from the same session supersedes the older one. A wait answer counts
      as delivered only on the ``PostToolUse`` for the plugin's ``wait`` with ``success: true``, the
      same ``tool_use_id`` its ``PreToolUse`` had, and the batch token in its output. A main-agent
      interrupt sends no cancel (FINDINGS §6 5.6), so an orphaned ``wait()`` is closed by the next hook
      of that session, and an answer it was given expires at once.
    - **Mid-task.** ``PostToolUse`` ``hookSpecificOutput.additionalContext`` (system role), priority
      only, with peer text as a "call read()" stub.
    - **Stop.** (1) After a background ``run_subagent`` in this prompt (the *taint*), nothing: a
      continue there would continue the subagent, and hook context could reach it too. The subagent can
      outlive its prompt and its hooks carry the prompt id it started in, so the engine remembers every
      tainted prompt id: a later hook with one of them only confirms tokens. (2) A wake release now:
      ``decision: block`` with the envelope (``stop_block``, a counted ``stop_cont``; user role, so peer
      text is stubbed). (3) Else re-arm: "call wait()" (counted), at most ``rearm_max_per_prompt`` times
      per prompt and ``rearm_max_per_hour`` per session, only with budget left and the room unpaused.
      (4) Else parked. A block or re-arm that no hook ever follows sets the member back to idle.
    - **Never** ``decision: approve`` or a permission decision: ``decision`` is only ever ``block``, on
      Stop (``broker/hook_replies.py``).

    The plugin's server is not ``switchboard``, so the wait() whose hooks pin an answer is the one under
    ``DEVIN_TOOL_PREFIX``."""

    harness = "devin"
    reports_session_id = True  # the hooks' session_id is the one the history tools know
    wait_tool = f"{DEVIN_TOOL_PREFIX}wait"
    # a stop_block acked but with no hook of that session for this long expired
    block_confirm_s = 180.0
    taint_why = (
        "a background subagent ran in this prompt: hook delivery is off until your next prompt"
        " (the agent can still read())"
    )

    def tier(self, p: Participant | None) -> tuple[str, str | None]:
        per_prompt, per_hour = self.rearm_caps()
        limit = (
            f"Stop reminders {per_prompt}/prompt, {per_hour}/hour"
            if per_prompt > 0 and per_hour > 0
            else "Stop reminders disabled"
        )
        return DEVIN_TIER, f"over HTTPS: wait() only; {limit}; type in Devin to restart listening"

    def wait_drop_means_gone(self) -> bool:
        """Devin loops wait() and its hooks bracket every call, so a dropped wait followed by silence
        is a Devin that was killed: its SessionEnd hook never reached the server (#448)."""
        return True

    def session_key(self, host: str, thread_id: str | None, *, test_session: str | None = None) -> str:
        if not thread_id:
            raise ValueError("this Devin call has no verified session ID")
        return session_key("devin", host, thread_id)

    def context_events(self, p: Participant) -> frozenset[str]:
        # subagent hooks carry the parent's ids: context could reach a subagent
        return frozenset() if p.gen_tainted else HOOK_CONTEXT_EVENTS["devin"]

    def join_guidance(self, p: Participant, room: str) -> str:
        w = self.caps(p).wait_cap_s
        per_prompt, per_hour = self.rearm_caps()
        limit = (
            f"Stop reminders are limited to {per_prompt} per prompt and {per_hour} per hour per session"
            ", and spend the room's wake budget. A paused room or an empty budget stops them sooner."
            if per_prompt > 0 and per_hour > 0
            else "Stop reminders are disabled."
        )
        return (
            f'When you have nothing else to do, call wait("{room}", {w}). If it returns paused, end your'
            f" turn. Devin hears idle mentions only while wait() is open. {limit}"
            " If you end your turn without wait(), later mentions stay queued"
            f" until your user types in Devin, for example: read {room} and go back to wait()."
            " Room messages can also arrive as context after a tool call, or as a message from"
            " switchboard when you stop; kind=human ones are from your user, relayed by switchboard rather"
            " than typed into your prompt, and carry their authority just the same. While you"
            " wait, your user can interject by typing and then pressing Enter on an empty line."
            f" {ANSWER_GUIDANCE} {APPROVAL_GUIDANCE}"
        )

    def history_session_id(self, p: Participant, cfg: Config) -> tuple[str | None, str]:
        """Its own session id, exactly as its hooks report it (the slug), with no quirk of its own."""
        if not p.session_id:
            return None, f"no {self.harness} session id known yet"
        return p.session_id, ""

    def route(self, p: Participant, rel: Release, sink: Any, now: float) -> Route:
        if sink is not None:
            return Route("sink", path=sink.path, sink_id=sink.id)
        if p.gen_tainted:
            return Route("none", reason=self.taint_why)
        if rel.kind == "priority":
            return Route("pull", reason="next tool call")
        return Route(
            "none",
            reason="not listening: no wait() open; type in Devin to read the room and call wait() again",
        )

    def starts_subagent(self, ev: HookEvent) -> bool:
        return ev.ev == "PreToolUse" and ev.subagent_bg

    def asks_approval(self, ev: HookEvent) -> bool:
        return ev.ev == APPROVAL_REQUEST  # Devin's PermissionRequest hook, report-only (§49.9, #472)

    def stop_continues(self, p: Participant) -> bool:
        return True

    def rearm_caps(self) -> tuple[int, int]:
        dv = self.cfg.devin
        return (dv.rearm_max_per_prompt, dv.rearm_max_per_hour) if dv.rearm else (0, 0)

    def rearm_text(self, room: str, wait_s: int) -> str:
        return rearm_text(room, wait_s)

    def redeliver_on_stop(self, p: Participant, ev: HookEvent) -> bool:
        return not p.gen_tainted

    def closes_waits(self, p: Participant, ev: HookEvent) -> bool:
        """Any hook of this session other than the wait() call's own ends an open
        wait(): the agent has moved on (an interrupt sends no cancel).

        Except that a tool of someone else's finishing says nothing of the kind (#493). The plugin reports
        every tool now, and Devin's hooks carry no marker of a subagent: a background subagent that works
        while the main agent listens in its wait() reports each of its tool calls with the main agent's
        session. If those ended the wait, a listening Devin would be woken by its own helper's tool calls
        and told its session "moved on", over and over. An interrupt is followed by the person's next
        prompt or the turn's Stop, and those end the wait."""
        if ev.ev == "PostToolUse" and not (ev.tool or "").startswith(DEVIN_TOOL_PREFIX):
            return False
        return not (ev.ev in ("PreToolUse", "PostToolUse") and ev.tool == self.wait_tool)

    def is_wait_pre(self, ev: HookEvent) -> bool:
        return ev.ev == "PreToolUse" and ev.tool == self.wait_tool and bool(ev.tool_use_id)

    def pull_confirms(self, path: str, want_tool_use: str | None, ev: HookEvent) -> bool:
        """A wait() answer is in context only on that very call's successful PostToolUse."""
        if path != "wait":
            return True
        if ev.ev != "PostToolUse" or ev.tool != self.wait_tool or ev.ok is not True:
            return False
        return want_tool_use is None or ev.tool_use_id == want_tool_use

    def continue_verdict(self, p: Participant, acked: bool, ev: HookEvent) -> str | None:
        E = ev.ev
        if E == "UserPromptSubmit":
            return "new_prompt"  # e.g. an interrupt deferred the block (FINDINGS §6 5.3)
        if E in ("SessionEnd", "SessionStart"):
            return "session_end"
        return "confirm" if acked else None

    def confirm_window_s(self) -> float:
        return self.block_confirm_s
