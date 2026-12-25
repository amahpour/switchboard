"""The common adapter interface (DESIGN.md §9.1) and the pull adapter.

An adapter is what the engine asks about one harness's sessions (§49): how a session over HTTPS is
woken and what its hooks mean. ``route`` is pure: given a participant, what the rules released and
the member's open sink (if any), it says how the batch goes out: ``sink(id)`` (an open wait() call or
a parked Stop hook returns it), ``pull`` (the next hook or tool call claims it) or ``none(reason)``
(nothing can reach the agent right now). There is no push route: nothing reaches an agent over HTTPS
that it hasn't asked for (§49.4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from switchboard.broker.hook_replies import CONTEXT_MAX as HOOK_CONTEXT_MAX
from switchboard.config import Config
from switchboard.models import HookEvent, Participant, Release, Route

INLINE_PATHS = frozenset({"wait", "read", "say"})

# Hook events whose reply may carry context, per harness (DESIGN.md §7.3; the table the broker
# answers from is ``broker/hook_replies.py``).
HOOK_CONTEXT_EVENTS: dict[str, frozenset[str]] = {
    "claude": frozenset({"SessionStart", "UserPromptSubmit", "PostToolUse", "PostToolUseFailure"}),
    "codex": frozenset({"PostToolUse"}),
    "devin": frozenset({"PostToolUse"}),
    "cursor": frozenset({"PostToolUse", "PostToolUseFailure"}),
    # Grok Build: only a tool hook's additionalContext reaches the model; SessionStart's and
    # UserPromptSubmit's output never does (measured with a stand-in model, 1.0.89, #851)
    "grok": frozenset({"PostToolUse", "PostToolUseFailure"}),
    # Antigravity CLI: a PreInvocation hook's injectSteps reaches the model before its next call; a tool hook
    # can only replace the tool's result, so none carries context (#1246). A turn's first PreInvocation is
    # read as UserPromptSubmit (§49.20), so both names are one hook.
    "antigravity": frozenset({"UserPromptSubmit", "PreInvocation"}),
    "opencode": frozenset(),  # V2 status reports never inject tool context (§49.12)
    # synthetic hook events from scripted test agents (test mode only)
    "test": frozenset({"UserPromptSubmit", "PostToolUse", "PostToolUseFailure"}),
}


# What a join says about answering (#878): an agent that acted on a message in its own chat left it
# unanswered, and the Stop hook raised it again. Only a post in the room, or a pass, answers.
ANSWER_GUIDANCE = (
    "A message counts as answered only once you post in the room with say(), or pass() when you have"
    " nothing to add; acting on it in your chat does not answer it."
)

# What a capped wait() result adds for a harness with a Stop listener (#878).
LONG_WAIT_NOTE = "For a longer wait, end your turn; switchboard wakes the session when a message comes."


# What a join tells an agent about a member that is waiting on its person (§7.4, §49.4): a fact about
# the other member, and the choice left to the agent reading it. Switchboard never decides for it. Short,
# because the join text has a budget (§8, #272).
APPROVAL_GUIDANCE = (
    "A member whose status is waiting-approval is paused at its person's approval prompt. That is"
    " information, not an instruction: wait for it or move on, your call."
)


# The longest a wait() may be held for each harness: what its own client lets a call run, less a margin
# (#559, DESIGN.md §6.1). ``wait_cap_s`` in config.toml can lower a harness's cap and raise it, but never
# past this: a call the client has given up on is cancelled there, and a message that came while it
# lasted was late. Claude Code uses a 30-minute plugin timeout and a measured 600 s ceiling (#558);
# Cursor cancels at 60 s; Devin sends a call again after 120 s (§49.7); OpenCode was not measured. Codex
# ends a call at its MCP server's ``tool_timeout_sec``, 300 s unless the setup raises it: the setup in
# USAGE sets 86400, so its limit is that less the 10 s margin its Stop hook's wait keeps. The broker
# can't see a person's own setting, and a Codex left at the default cancels a longer wait, which the
# broker now closes (#559).
CLIENT_WAIT_LIMIT_S: dict[str, int] = {
    "claude": 600,
    "codex": 86390,
    "cursor": 55,
    "devin": 100,
    "opencode": 50,
    # Grok Build ends an MCP call at its tool_timeout_sec, 6000 s by default (its own docs, 1.0.89); held to
    # Claude Code's 600, which was measured, since a longer wait is not needed with a Stop listener (#851)
    "grok": 600,
    # Antigravity CLI's default tool timeout is 180 s (its docs); held 10 s under it (#1246)
    "antigravity": 170,
    "test": 50,  # the scripted test agent (§9.6) has no client: the old default
}
# A harness that is not in the table gets the lowest cap there is: an unrecognized value fails closed.
UNKNOWN_WAIT_LIMIT_S = min(CLIENT_WAIT_LIMIT_S.values())


def client_wait_limit(harness: str) -> int:
    """The longest wait() the harness's own client allows (``CLIENT_WAIT_LIMIT_S``)."""
    return CLIENT_WAIT_LIMIT_S.get(harness, UNKNOWN_WAIT_LIMIT_S)


def waits_over_client_limit(cfg: Config) -> list[tuple[str, int, int]]:
    """The ``wait_cap_s`` settings in ``cfg`` above their harness's client limit, as ``(section, set,
    limit)``: each is held to the limit (``Adapter.caps``), and the broker says so when it starts. Devin's
    is left out: its default of 600 is documented as held to 100 whatever is set (§49.7), so it isn't news."""
    sections = {
        "claude": cfg.claude.wait_cap_s,
        "codex": cfg.codex.wait_cap_s,
        "cursor": cfg.cursor.wait_cap_s,
        "opencode": cfg.opencode.wait_cap_s,
        "grok": cfg.grok.wait_cap_s,
        "antigravity": cfg.antigravity.wait_cap_s,
    }
    return [(h, v, client_wait_limit(h)) for h, v in sections.items() if v > client_wait_limit(h)]


@dataclass(frozen=True)
class Caps:
    ctx_max_chars: int
    wait_cap_s: int
    inline_paths: frozenset[str] = INLINE_PATHS


class Adapter:
    """Base class. Subclasses override what their harness supports."""

    harness = "unknown"
    # What this harness's hooks may set on the session (§6.3): its own session id (one the
    # history tools know it by), and its approval mode (only Claude's and Codex's hooks carry
    # a ``permission_mode``).
    reports_session_id = False
    reports_approval_mode = False
    # Its status is inferred from its sinks, not its hooks: an open wait() is idle, anything
    # else busy (the scripted test agent, §9.6).
    sink_status = False
    # A call of one of switchboard's tools proves that the turn a Stop hook's follow-up started is running
    # (§24). Not where a hook runs before every tool call and may have failed to say otherwise (§49.20).
    call_confirms_continue = True
    # A member with no route is parked, "needs a poke" (§8.5); not a pull-only one (a cloud agent, §49.16)
    parkable = True
    # A scripted stand-in: it exists only in test mode (§9.6).
    test_only = False
    # What a capped wait() says to do instead (#878): set by the harnesses whose Stop hook wakes an idle
    # session, so ending the turn is the better way to wait. Empty: say nothing.
    long_wait_note = ""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    # -- capabilities -------------------------------------------------------
    def caps(self, p: Participant | None = None) -> Caps:
        c = self.cfg
        table = {
            "claude": (c.delivery.batch_max_chars, c.claude.wait_cap_s),
            "codex": (c.codex.ctx_max_chars, c.codex.wait_cap_s),
            "cursor": (c.cursor.ctx_max_chars, c.cursor.wait_cap_s),
            "devin": (c.devin.ctx_max_chars, c.devin.wait_cap_s),
            "opencode": (c.delivery.batch_max_chars, c.opencode.wait_cap_s),
            "grok": (c.grok.ctx_max_chars, c.grok.wait_cap_s),
            "antigravity": (c.antigravity.ctx_max_chars, c.antigravity.wait_cap_s),
        }
        ctx, wait = table.get(self.harness, (c.delivery.batch_max_chars, UNKNOWN_WAIT_LIMIT_S))
        wait = min(wait, client_wait_limit(self.harness))  # never past what the harness's client allows
        # never more than the broker prints for this harness (``hook_replies``), so its cut is only
        # a safety net (it answers nothing rather than cut, §7.3)
        ctx = min(ctx, HOOK_CONTEXT_MAX.get(self.harness, ctx))
        return Caps(ctx_max_chars=ctx, wait_cap_s=wait)

    def tier(self, p: Participant | None) -> tuple[str, str | None]:
        return "mcp-only", None

    # -- membership: session keys (DESIGN.md §6.3) ---------------------------
    def session_key(self, host: str, thread_id: str | None, *, test_session: str | None = None) -> str:
        """This harness's session key for a call on ``host`` (the token's device): what the call
        names (Codex's thread, Claude Code's session id, ...). A harness with no key refuses with a
        ``ValueError`` whose message goes to the caller."""
        raise ValueError(f"a {self.harness} session can't be told apart: its calls name no session")

    def join_conflict(self, store: Any, thread_id: str | None, host: str) -> str | None:
        """Why this session cannot join from ``host``, or None."""
        return None

    def credential_error(self, p: Participant, params: dict[str, Any]) -> str | None:
        """Why this call's harness identity does not match its membership."""
        return None

    def join_guidance(self, p: Participant, room: str) -> str:
        return (
            "switchboard can't wake this session on its own. Call"
            f' read("{room}") to check for messages, or wait("{room}", {self.caps(p).wait_cap_s})'
            " to block until one arrives."
        )

    def context_events(self, p: Participant) -> frozenset[str]:
        """Hook events whose reply may carry priority context for this participant."""
        return frozenset()

    def history_session_id(self, p: Participant, cfg: Config) -> tuple[str | None, str]:
        """``(this harness's own session id for p, "")``, or ``(None, why not)``, for a
        /catchup session-history request (DESIGN.md §26). The default: a harness
        switchboard keeps no history-tool id for."""
        return None, "a session of an unknown harness"

    def pull_ack(self, p: Participant, mode: str | None) -> str:
        """How a wait/read/say answer to ``p`` is confirmed (§8.7): ``hooks`` (its hooks,
        or its next switchboard call while none were ever seen), ``next_call``,
        ``immediate`` or ``never``. ``mode`` is the ack a scripted test agent asked for (§9.6),
        which only the test agent's adapter takes."""
        return "hooks"

    # -- routing (pure) -----------------------------------------------------
    def route(self, p: Participant, rel: Release, sink: Any, now: float) -> Route:
        raise NotImplementedError

    def is_mid_turn(self, p: Participant, ev: HookEvent, was_idle: bool) -> bool:
        """True if this UserPromptSubmit is input into the running turn, not a new turn
        (Codex's steered input, §9.3): the prompt id, the taint and the pull answers stay."""
        return False

    def other_thread(self, p: Participant, ev: HookEvent) -> bool:
        """Whether this hook belongs to a subagent sharing the session ID."""
        return False

    def stale_hook(self, p: Participant, ev: HookEvent) -> bool:
        """True if this hook reports a turn of the session that is already over (Grok Build's late end of an
        older prompt, §49.15): the engine drops it with no state change at all. Unlike ``other_thread``, it
        never ends an approval hold, since it says nothing about the session's current turn (§11)."""
        return False

    def anchors_turn(self, p: Participant, ev: HookEvent) -> bool:
        """Whether a tool hook can identify the current turn when its prompt preceded join."""
        return False

    def starts_subagent(self, ev: HookEvent) -> bool:
        """True if this hook starts a background subagent whose hooks carry the prompt's own
        ids (Devin's ``run_subagent``, §9.5): the engine taints that prompt, so no context,
        continue or re-delivery can reach the subagent."""
        return False

    def wait_drop_means_gone(self) -> bool:
        """True if an open wait() that loses its connection, followed by no call or hook from the
        session for a round and a margin, means the agent is gone (Devin: a killed one sends no
        SessionEnd, #448). A live agent re-arms its wait at once."""
        return False

    def stop_wait_lost(self, held_s: float) -> str | None:
        """Why a session is not listening, when the call of its Stop hook (a park) ended from its own
        side before any message came, after ``held_s`` seconds: Members says so until the session's
        next hook, because nothing can wake it meanwhile. None: nothing to say (the default; a
        Claude Code listener comes back by itself, §49.4)."""
        return None

    def asks_approval(self, ev: HookEvent) -> bool:
        """True if this hook says the session has put an approval prompt in front of its person
        (§7.4): the engine shows it as ``waiting-approval`` until the session's next hook. Claude
        Code's is its Notification of type ``permission_prompt``, Codex's and Devin's their
        PermissionRequest, which the plugins' report-only hook sends (§49.9, #472). It is
        information for the room and nothing more: the reply to it is always empty (§7.3)."""
        return False

    def idle_prompt_is_a_subagents(self) -> bool:
        """True if an approval prompt this harness reports while the session is idle can only be a
        background subagent's, so the session's listener stays open through it (§49.9, #1150): an idle
        session has no turn of its own to put a prompt up in. False keeps the rule of every other hook,
        which ends the listener."""
        return False

    def ends_session(self, ev: HookEvent) -> bool:
        """True if this SessionEnd takes the session offline (§7.4). Claude's ``/clear``
        keeps the session, so its ``reason=clear`` doesn't."""
        return True

    # -- stop-time delivery (Cursor's and Claude's listener, Devin's Stop block) --
    def park_s(self, p: Participant, ev: HookEvent) -> float | None:
        """Seconds a stop hook may park waiting for a follow-up, else None."""
        return None

    def listener_retry(self, p: Participant, has_continue: bool) -> bool:
        """Whether a later listener round may resume after a restart or an interrupted wake (§49)."""
        return False

    def stop_continues(self, p: Participant) -> bool:
        """True if this harness's Stop hook may return a continue at once (Devin)."""
        return False

    def rearm_caps(self) -> tuple[int, int]:
        """How many "keep listening" re-arms a Stop with nothing to deliver may return:
        ``(per prompt, per hour)`` for one session, ``(0, 0)`` for none (Devin, §9.5)."""
        return 0, 0

    def rearm_text(self, room: str, wait_s: int) -> str:
        """The re-arm a Stop continues with, when ``rearm_caps`` allows one."""
        raise NotImplementedError(f"{self.harness} has no Stop re-arm")

    def redeliver_on_stop(self, p: Participant, ev: HookEvent) -> bool:
        """Stop re-delivers unanswered priority items once (§8.5) unless this says no."""
        return True

    def closes_waits(self, p: Participant, ev: HookEvent) -> bool:
        """True if this hook means an open wait() of the session was orphaned (Devin)."""
        return False

    def background_wait_after_s(self) -> float | None:
        """A Stop after this many seconds leaves wait() running as a background task, whose
        result arrives with the next prompt (#558). None when the harness does not do this."""
        return None

    def is_wait_pre(self, ev: HookEvent) -> bool:
        """A PreToolUse for switchboard's wait() whose tool_use_id pins its answer (Devin)."""
        return False

    def pull_confirms(self, path: str, want_tool_use: str | None, ev: HookEvent) -> bool:
        """Harness rule on top of the batch token for a pull answer (Devin: only
        the wait() call's own successful PostToolUse)."""
        return True

    def continue_verdict(self, p: Participant, acked: bool, ev: HookEvent) -> str | None:
        """For an unconfirmed stop continuation: 'confirm', an expiry reason, or None."""
        return None

    def confirm_window_s(self) -> float:
        """How long an acked stop continuation may wait for the session's next hook."""
        return 180.0


class PullAdapter(Adapter):
    """Routing for sessions with no harness adapter (``unknown``, and the base of the sessions over
    HTTPS, §49.3): an open wait() sink gets wakes; mid-task priority items are pulled by the agent's
    next read()/say(); otherwise the member is parked."""

    def __init__(self, harness: str, cfg: Config):
        super().__init__(cfg)
        self.harness = harness

    def route(self, p: Participant, rel: Release, sink: Any, now: float) -> Route:
        if sink is not None:
            return Route("sink", path=sink.path, sink_id=sink.id)
        if rel.kind == "priority":
            return Route("pull", reason="next tool call")
        return Route("none", reason="idle and not listening: call wait() or poke it")
