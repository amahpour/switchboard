"""Agents over HTTPS (DESIGN.md §49.2, §49.3, #382): switchboard's agent tools at ``/mcp``.

The broker serves the stdio server's own tools (``mcp/server.py``'s ``build_server``) over
Streamable HTTP, to an agent that presents an agent token (§49.1), so nothing of switchboard's
runs on the agent's machine.

- **In front of /mcp** stands ``AgentAuth``. A request with an ``Origin`` is refused: agents send
  none, and a browser always does. One without a live agent token gets 401. An MCP session
  (``Mcp-Session-Id``, Codex's 2025-06-18 handshake) belongs to the token that opened it. A
  token's last use is written at most once a minute.
- **Who is calling** (``HttpTools.prime``): the token's person and device, the device being the
  host of its agents' sessions (§27.6). The harness is the client's own claim, from its
  ``clientInfo`` (Codex, Claude Code, OpenCode, Cursor, Devin or Grok Build). The session is the
  harness's own. Codex names its thread on every call (``_meta.threadId``), OpenCode its session
  (``_meta["ai.opencode/sessionID"]``, §49.12), Grok Build its session in a header its MCP entry fills
  from its own ``{{session_id}}`` template (§49.15; Cursor's build of Grok leaves it unfilled, so its
  calls are matched to its hook's reports, as Cursor's are). Claude Code names
  the call (``_meta["claudecode/toolUseId"]``), and its PreToolUse hook, a call of the hidden
  ``hook`` tool just before, reports which session made that call (``HookUses``). Cursor's
  command hook injects a checked conversation ID into its call's arguments. Any other client
  is told it isn't supported yet, since its calls couldn't be told apart.
- **The hook tool** is left out of ``tools/list``, so the model never sees it, and a hook
  calls it anyway. Each event reports the session's status (§49.4); its answer is written here
  (#380's decision 5), only in the hook script's own shapes (§7.3) plus Codex's Stop
  ``decision: block``, and is ``{}`` when there is nothing to say. After a tool call there are two
  kinds of report (#422): a switchboard tool's own, which carries its result (its batch tokens
  confirm an answer), and any other tool's, which carries no result at all, only that the session
  made a call, so a busy session hears its priority messages after every tool call.
- **A wait() whose client hung up** is closed at once (#559). The MCP library cancels a tool call when a
  2026-07-28 request's stream closes, and when a 2025 session posts ``notifications/cancelled``, but not
  when a 2025 client closes the stream and says nothing; ``HttpTools`` watches the wait's own request.
- **The listener** (``/mcp/listen``): Claude Code's Stop hook and OpenCode's idle plugin post their
  session id there and wait, round after round, for the broker's wake text (§49.4, §49.12).
- **OpenCode status** (``/mcp/status``, §49.12): a POST-only report route with fixed fields and events,
  the same agent token, no MCP client in the plugin, and no context or permission decision in its reply.
- **A listener key** (§49.11, #488) is what that hook, and ``/mcp/session``, present when the agent
  signed in through the browser and no token is within a script's reach: a bearer for those two routes
  and for one session, claimed over the signed-in connection and never accepted anywhere else.
- **No credentials.** A session's memberships are read from the store on every call, so a broker
  restart drops nobody. A call names its membership (``m:<id>``), and ``AgentService`` checks it
  against the caller's own session.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any

from fastmcp import Context
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from mcp.types import ImageContent, TextContent, ToolAnnotations
from pydantic import WithJsonSchema
from starlette.routing import Route

from switchboard import plugin_versions, store_engine
from switchboard.adapters import cloud
from switchboard.adapters.https import DEVIN_TOOL_PREFIX
from switchboard.broker import agent_tokens, cloud_agents, listener_keys
from switchboard.broker.agents import AgentConn
from switchboard.broker.hook_replies import (
    FIELD_SCAN_MAX,
    MAX_TOKENS,
    TOKEN_RE,
    clip,
    model_name,
    reply_for,
)
from switchboard.broker.oauth import challenge
from switchboard.broker.restarts import RESTART_MESSAGE, RETRY_AFTER_S
from switchboard.broker.service import ServiceError
from switchboard.envelope import clean
from switchboard.mcp.server import (
    CLIENT_INFO_META_KEY,
    RO,
    RW,
    TOOL_NAMES,
    build_server,
    dumps,
    err,
    post_message,
    request_meta,
)
from switchboard.models import AgentTokenRow, InvalidName, canonical_event, normalize_room

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import FastAPI

    from switchboard.broker.app import BrokerState

log = logging.getLogger("switchboard.agent_http")

PATH = "/mcp"
# the clients whose sessions a call over HTTPS can name, by their clientInfo name (§49.3)
CLIENTS = {
    "codex-mcp-client": "codex",
    "claude-code": "claude",
    "Cursor": "cursor",
    "rmcp": "devin",  # Devin's Rust transport; a matching input hook is still required
    "opencode": "opencode",
    "antigravity-client": "antigravity",  # Antigravity CLI's own MCP client (recorded, agy 1.6.4, #1246)
}
# Grok Build names its MCP client after the server: ``grok-shell-<server name>`` (recorded, 1.0.89, #851)
CLIENT_PREFIXES = {"grok-shell-": "grok"}
UNSUPPORTED = (
    "switchboard over HTTPS works with Codex, Claude Code, OpenCode, Cursor, Devin, Grok Build and"
    " Antigravity"
)
HUNG_UP = "the client closed the request before the wait ended"  # nobody reads it: the line is gone (#559)
# the scripted test agent (§9.6): a client of this name on a test-mode broker, naming its session and
# how its answers are confirmed in two headers. A broker that isn't in test mode never serves it.
TEST_CLIENT = "switchboard-test-agent"
TEST_SESSION_HEADER = b"x-switchboard-test-session"
TEST_ACK_HEADER = b"x-switchboard-test-ack"
HOOK_TOOL = "hook"  # called by a harness's hooks, never listed for the model
# what a hook's input template may name: the hook tool's parameters (the plugins' hooks use these)
HOOK_FIELDS = (
    "event",
    "session_id",
    "tool_use_id",
    "tool_name",
    "turn_id",
    "prompt_id",
    "permission_mode",
    "model",
    "source",
    "reason",
    "stop_hook_active",
    "tool_response",
    "wait_s",
    "agent_id",
    "notification_type",
)
# a tool of switchboard's own server, by the name a harness gives it: Codex and a hand-made Claude
# Code server say ``mcp__switchboard__<tool>``, Claude Code's plugin
# ``mcp__plugin_switchboard_switchboard__<tool>`` (the plugin's second and third switchboards,
# ``switchboard-2`` and ``switchboard-3``, the same with that in place of the last ``switchboard``, §49.18),
# Devin ``mcp__switchboard_https__<tool>``, Cursor
# ``MCP:switchboard_<tool>`` and Grok Build ``switchboard__<tool>`` (its plugin's server is ``switchboard``)
OWN_TOOL_RE = re.compile(
    r"mcp__(?:plugin_switchboard_switchboard(?:-[23])?|switchboard)__|mcp__switchboard_https__"
    r"|MCP:switchboard_|switchboard__"
)
LISTEN_PATH = "/mcp/listen"  # Claude Code's and OpenCode's listeners wait here (§49.4, §49.12)
SESSION_PATH = "/mcp/session"  # Claude Code's SessionStart and SessionEnd, as command hooks (§49.4)
SESSION_EVENTS = frozenset({"SessionStart", "SessionEnd"})  # Claude Code runs no mcp_tool hook at these
SESSION_FIELDS = ("event", "session_id", "source", "reason", "permission_mode")  # all /mcp/session reads
SESSION_BODY_MAX = 2048
PLUGIN_RAW_MAX = 64  # the plugin-version header, cut here before it is kept; parsed strictly later (§49.13)
LISTENER_META_MAX = 8192  # inspect only a bounded handshake; the MCP body's own limits remain unchanged
INPUT_SESSION = "switchboard_session_id"
INPUT_USE = "switchboard_tool_use_id"
NO_SESSION_HOOK = "this call has no matching session hook"
GROK_GUIDE = "https://amahpour.github.io/switchboard/guide/grok/#if-something-goes-wrong"
# Cursor's own build of Grok (§49.15): why a call of it is refused, and what to do
GROK_NO_REPORT = (
    f"{NO_SESSION_HOOK}: update switchboard's Grok plugin, check that its hooks are on and Python 3 is"
    f" installed, and answer an approval prompt within 2 minutes; then call again ({GROK_GUIDE})"
)
# added to a Cursor client's refusal when it sends ``X-Switchboard-Session``, which Cursor's own plugin never
# does: switchboard's Grok plugin from before it named itself, run by Cursor's build of Grok
GROK_OLD_PLUGIN = (
    ": if this is Grok, switchboard's Grok plugin is out of date; update it, restart Grok and join again"
    f" ({GROK_GUIDE})"
)
PRETOOL_PATH = "/mcp/pretool"
EVENT_PATH = "/mcp/event"
STATUS_PATH = "/mcp/status"  # OpenCode V2's report-only plugin (§49.12)
OPENCODE_SESSION_KEY = "ai.opencode/sessionID"
# Antigravity CLI names its conversation, and the root of it, in each tools/call's _meta (§49.20): a
# subagent's call has a conversation of its own and its parent's root
ANTIGRAVITY_SESSION_KEY = "antigravity.google/conversation_id"
ANTIGRAVITY_ROOT_KEY = "antigravity.google/root_conversation_id"
# What Antigravity's plugin reports at /mcp/event (§49.20), by agy's own name for each event. A PreInvocation
# is read by its ``invocation_num``: 0 starts a turn (UserPromptSubmit), any other number goes on with it
# (PreInvocation, an event of its own). Nothing else is taken.
ANTIGRAVITY_EVENTS = frozenset({"SessionStart", "PreInvocation", "PostToolUse", "Stop"})
# This route speaks HTTP, never MCP. Each new method/event and field is enumerated, with no fallback.
OPENCODE_STATUS_EVENTS = {
    "session.execution.started": "UserPromptSubmit",
    "session.execution.succeeded": "Stop",
    "session.execution.failed": "Stop",
    "session.execution.interrupted": "Stop",
    "session.deleted": "SessionEnd",
    "location.shutdown": "SessionEnd",
    "permission.asked": "PermissionRequest",
    "permission.cleared": "PreToolUse",  # the plugin checked permission.list: no request remains
    "tool.execute.before": "PreToolUse",
    "tool.execute.after": "PostToolUse",
    "tool.execute.failed": "PostToolUseFailure",
}
OPENCODE_WAKE_EVENTS = frozenset({"wake.queued", "wake.dropped"})
# What Grok Build's plugin reports at /mcp/event (§49.15), by the name Grok gives each event
# (``hook_event_name``), and the event the broker reads it as. Nothing else is taken. A turn that ended
# cancelled or failed is a Stop that is never held (only Grok's own Stop may wait for a message), marked
# ``aborted`` so a follow-up it ended goes back to pending (§49.15).
GROK_EVENTS = {
    "SessionStart": "SessionStart",
    "UserPromptSubmit": "UserPromptSubmit",
    "PostToolUse": "PostToolUse",
    "PostToolUseFailure": "PostToolUseFailure",
    "Notification": "Notification",
    "Stop": "Stop",
    "StopCancelled": "Stop",
    "StopFailure": "Stop",
    "SessionEnd": "SessionEnd",
}
OPENCODE_STATUS_FIELDS = frozenset(
    {"event", "session_id", "tool_name", "tool_use_id", "tool_response", "batch_id", "ack"}
)
HARNESS_HEADER = b"x-switchboard-harness"  # absent means Claude, as before; OpenCode says so explicitly
TOKEN_HEADER = b"x-switchboard-token"  # where the plugin sends a typed token: not Authorization (§49.5, #488)
# the listener's session id, the only thing it sends; and Grok Build's session on every MCP call (§49.15)
SESSION_HEADER = b"x-switchboard-session"
# what switchboard's Grok plugin says it is, on its MCP entry: read for a ``Cursor`` client only (§49.15)
GROK_BUILD_HEADER = b"x-switchboard-harness"
WAIT_HEADER = b"x-switchboard-wait"  # how long one round of the listener waits
AGAIN_HEADER = b"x-switchboard-again"  # "1" on the listener's later rounds: only an idle session waits on
RESUME_IDLE_HEADER = b"x-switchboard-resume-idle"  # Claude listener revocable by local hooks
WAIT_MAX_S = 86400.0  # the longest any one wait is held (a Codex Stop hook may ask for a day)
LISTEN_AGAIN = frozenset({"timeout", "paused"})  # a round that ended so: the listener waits again (408)
# the states of a session whose turn is running or that has ended: a listener that reconnects (a later
# round) is refused only then (#436). Any other state, idle or not yet reported, is still listening.
MOVED_ON = {
    "busy": "a turn is running",
    "waiting-approval": "a turn is waiting on an approval",
    "offline": "the session ended",
}
TOOL_USE_KEY = "claudecode/toolUseId"  # the call's id in Claude Code's _meta
USES_MAX = 4096  # tool calls whose session a hook reported, remembered at once
USES_TTL_S = 120.0  # how long such a report is kept
HOOK_WAIT_S = 2.0  # how long a Claude Code call waits for its PreToolUse report
ID_MAX = 128  # a session id or a tool call's id, as a harness sends it
SESSIONS_MAX = 4096  # MCP sessions remembered, each with the token that opened it
# A session the broker opened for a token before it restarted is opened again for that token when its client
# keeps the ID (Cursor does, #823): what opened it is kept for the token's newest, a month from when it was
# opened or last opened again; a revoked token's go at once.
REOPEN_KEEP = 100
REOPEN_IDLE_S = 30 * 86400.0
# how long a broker stop waits for the SessionEnds a DELETE left running before it cancels them (#1020)
ENDING_WAIT_S = 5.0
# The library's answers to a DELETE that mean its session is gone (§49.2): 200, it ended it
# (`_handle_delete_request`); 404, it no longer has it (unknown, expired or already terminated). 202 and 204
# are a session ended in other words. Every other status left the session alive, and the broker keeps it.
DELETE_GONE = frozenset({200, 202, 204, 404})
REOPEN_ID = "switchboard-reopen"  # the JSON-RPC id of the initialize the broker sends for the client
SESSION_ID_RE = re.compile(r"[\x21-\x7e]{1,128}")  # an MCP session ID: visible ASCII, cut here
PROTOCOL_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
REOPEN_REPLY_MAX = 65536  # the library's answer to that initialize is read only this far
CLIENT_TEXT_MAX = 80  # a client's name or version, as kept (``mcp_sessions``' CHECK)
TOUCH_S = 60.0  # a token's last use is written at most this often
# the AgentService method behind each of the tools' calls (the socket's method table, §5.2)
METHODS = {
    "agent.join": "join",
    "agent.leave": "leave",
    "agent.who": "who",
    "agent.rooms": "rooms",
    "agent.say": "say",
    "agent.review": "review",
    "agent.board": "board",
    "agent.command": "command",
    "agent.claim": "claim",
    "agent.read": "read",
    "agent.open_file": "open_file",
    "agent.wait": "wait",
    "agent.pass": "pass_",
    "agent.away": "away",
    "agent.status": "status",
}

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass(eq=False)
class HttpConn:
    """One call over HTTPS, as ``AgentService`` sees a connection (§49.3): the token's device is
    its host, and nothing about it is a process. A fresh one per call, so its id keys only that
    call's own ``wait()``."""

    id: int
    host: str
    agent: AgentConn
    closed: bool = False


@dataclass(frozen=True)
class Caller:
    token: AgentTokenRow
    harness: str
    thread: str | None
    conn: HttpConn
    key: str | None = None  # the sha256 of the listener key its connection carries, if it does (§49.11)
    mcp_session: str | None = None  # a cloud agent's: the MCP session ID its connection is (#1064)


@dataclass
class McpSession:
    """One token's transport session and the Codex threads seen on its tool calls."""

    token_id: int
    generation: int
    threads: set[str] = field(default_factory=set)
    # the MCP library's ID for it, when that isn't the one its client sends: a session opened again after a
    # restart (#823), whose client keeps the ID it had
    inner: str | None = None
    # a cloud token's connection (#1064): the name it last joined as, which its calls act as until it joins as
    # another. In memory only: a restart forgets it, and the connection joins again or is its token's one
    # agent
    cloud_name: str | None = None


def client_info(ctx: Context | None) -> dict[str, str]:
    """The client's name and version, as it says (a claim, cut to 80 characters): from this
    request's ``_meta`` (2026-07-28), else from its session's ``initialize`` (2025-06-18)."""
    raw: Any = request_meta(ctx).get(CLIENT_INFO_META_KEY)
    if not isinstance(raw, dict) and ctx is not None:
        try:
            params = ctx.session.client_params
        except Exception:  # no session behind this context
            params = None
        info = getattr(params, "client_info", None) or getattr(params, "clientInfo", None)
        if info is not None and hasattr(info, "model_dump"):
            raw = info.model_dump(by_alias=True, exclude_none=True)
    if not isinstance(raw, dict):
        return {}
    return {k: str(v)[:80] for k, v in raw.items() if k in ("name", "version")}


def _listener_harness(raw: bytes) -> str:
    """The existing initialize/discover client metadata, under an already checked agent token. An
    unclassified key opens nothing; names and JSON shapes we do not recognize stay unknown (§49.11)."""
    if len(raw) > LISTENER_META_MAX:
        return "unknown"
    try:
        message = json.loads(raw)
    except ValueError:
        return "unknown"
    params = message.get("params") if isinstance(message, dict) else None
    if not isinstance(params, dict):
        return "unknown"
    info = params.get("clientInfo")
    if not isinstance(info, dict):
        meta = params.get("_meta")
        info = meta.get(CLIENT_INFO_META_KEY) if isinstance(meta, dict) else None
    name = info.get("name") if isinstance(info, dict) else None
    harness = harness_of(name[:80]) if isinstance(name, str) else None
    return harness if harness is not None and harness in ("claude", "codex") else "unknown"


def _opening(raw: bytes) -> tuple[str, str, str] | None:
    """The client's name and version, and the protocol it asks for, from an ``initialize`` (2025-era MCP) of a
    bounded size: what the broker needs to open the same session again after a restart (#823). Each is the
    client's own claim, made printable and cut (``_client_text``); anything else is None, and so is a name
    whose cleaned form is classified otherwise than the raw one (a reopened session is classified from it)."""
    if len(raw) > LISTENER_META_MAX:
        return None
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(message, dict) or message.get("method") != "initialize":
        return None
    params = message.get("params")
    info = params.get("clientInfo") if isinstance(params, dict) else None
    if not isinstance(info, dict) or not isinstance(info.get("name"), str):
        return None
    name = _client_text(info["name"])
    if not name:  # nothing printable: nothing to open again as
        return None
    if _classified(name) != _classified(info["name"][:80]):
        # the session was classified from the raw name (``prime``, ``InputIdentity``): one whose cleaned
        # form reads as another client would reopen as someone else, so it is not kept at all (#903, F12)
        return None
    protocol = params.get("protocolVersion") if isinstance(params, dict) else None
    if not isinstance(protocol, str) or not PROTOCOL_RE.fullmatch(protocol):
        return None
    version = info.get("version")
    return name, _client_text(version) if isinstance(version, str) else "", protocol


def _classified(name: str) -> str | None:
    """What a session's client name decides (``prime``'s harness and ``InputIdentity``'s Cursor tools, from
    the name as ``client_info`` cuts it): the name itself when it is one the broker knows, else None."""
    return name if harness_of(name) is not None or name == TEST_CLIENT else None


def harness_of(name: str) -> str | None:
    """The harness a client's name says it is (a claim): an exact name of ``CLIENTS``, or a name that starts
    with one of ``CLIENT_PREFIXES`` and has more after it. None for any other name."""
    if name in CLIENTS:
        return CLIENTS[name]
    for prefix, harness in CLIENT_PREFIXES.items():
        if name.startswith(prefix) and len(name) > len(prefix):
            return harness
    return None


def _client_text(text: str) -> str:
    """A client's name or version as it is kept: control and format characters dropped (``envelope.clean``,
    so a NUL can't cut what SQLite measures), whitespace runs made one space, cut to ``CLIENT_TEXT_MAX``."""
    return " ".join(clean(text[: CLIENT_TEXT_MAX * 4]).split())[:CLIENT_TEXT_MAX]


def _negotiated(body: bytes | None) -> str | None:
    """The protocol version the MCP library answered the broker's own ``initialize`` with (§49.2): from a JSON
    body or the first SSE event that has data, read only within ``REOPEN_REPLY_MAX``. None if it can't be
    read, or isn't a version."""
    if body is None or len(body) > REOPEN_REPLY_MAX:
        return None
    text = body.decode("utf-8", "replace")
    if not text.lstrip().startswith("{"):
        data: list[str] = []
        for line in text.splitlines():
            if line.startswith("data:"):
                data.append(line[5:].removeprefix(" "))
            elif not line.strip() and any(d.strip() for d in data):
                break  # the end of the first event with data
            elif not line.strip():
                data = []
        text = "\n".join(data)
    try:
        message = json.loads(text)
    except ValueError:
        return None
    result = message.get("result") if isinstance(message, dict) and message.get("id") == REOPEN_ID else None
    protocol = result.get("protocolVersion") if isinstance(result, dict) else None
    return protocol if isinstance(protocol, str) and PROTOCOL_RE.fullmatch(protocol) else None


def _sid_hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("latin-1")).hexdigest()


def _with_session(headers: list[tuple[bytes, bytes]], session_id: str | None) -> list[tuple[bytes, bytes]]:
    """``headers`` with its ``Mcp-Session-Id`` replaced by ``session_id`` (removed for None)."""
    out = [(k, v) for k, v in headers if k.lower() != b"mcp-session-id"]
    return out if session_id is None else [*out, (b"mcp-session-id", session_id.encode("latin-1"))]


def _id(value: Any) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= ID_MAX else None


def _flag(value: Any) -> bool | None:
    """A boolean a hook's input template filled in: ``true``/``false`` as text, or a JSON bool."""
    if isinstance(value, bool):
        return value
    return {"true": True, "false": False}.get(value) if isinstance(value, str) else None


def from_subagent(fields: dict[str, Any]) -> bool:
    """True for a hook that Claude Code ran inside a subagent (#446): its ``agent_id`` is set (the
    plugin fills it from the hook's input, where a subagent's tool calls carry one and the session's
    own calls carry none, so it is empty). Any value but nothing counts, whatever its length or type:
    a value that isn't recognized is a subagent's, never the session's own (fails closed). Only
    ``agent_id`` says so: ``agent_type`` is also set on the main thread of a session started with
    ``claude --agent``."""
    value = fields.get("agent_id")
    return value.strip() != "" if isinstance(value, str) else value not in (None, False)


def _antigravity_event(event: Any, invocation_num: Any) -> str | None:
    """The event the broker reads an Antigravity report as (§49.20), or None when it is none of them: its own
    name for each, a PreInvocation by its ``invocation_num`` (0 begins a turn, an int above 0 goes on with it;
    a missing, negative or odd number, a bool too, is no event)."""
    if event not in ANTIGRAVITY_EVENTS:
        return None
    if event != "PreInvocation":
        return event
    if not isinstance(invocation_num, int) or isinstance(invocation_num, bool) or invocation_num < 0:
        return None
    return "UserPromptSubmit" if invocation_num == 0 else "PreInvocation"


def hook_params(event: str, fields: dict[str, Any], now: float) -> dict[str, Any]:
    """What a hook over HTTPS relays, as the hook script's own params (§7.2 step 4): the fields
    its input template names, cut and checked, and the batch tokens in a switchboard tool's own
    result (only a switchboard tool's report carries a result, so nothing else of the session is read).
    ``wait_s``, a number the hook config itself sets, lets a Stop hook wait that long."""
    ev = event.lower()
    ok = False if ev == "posttoolusefailure" else (True if ev == "posttooluse" else None)
    toks: list[list[Any]] = []
    raw = fields.get("tool_response")
    result = raw if isinstance(raw, str) else json.dumps(raw, default=str) if raw else ""
    for m in TOKEN_RE.finditer(result[:FIELD_SCAN_MAX]):
        if [int(m.group(1)), m.group(2)] not in toks and len(toks) < MAX_TOKENS:
            toks.append([int(m.group(1)), m.group(2)])
    wait = fields.get("wait_s")
    try:
        wait_s = float(wait) if wait not in (None, "") and not isinstance(wait, bool) else None
    except (TypeError, ValueError):
        wait_s = None
    p: dict[str, Any] = {
        "sid": _id(fields.get("session_id")),
        "gen": _id(fields.get("turn_id")) or _id(fields.get("prompt_id")),
        "tool": _id(fields.get("tool_name")),
        "tool_use_id": _id(fields.get("tool_use_id")),
        "ok": ok,
        "stop_hook_active": _flag(fields.get("stop_hook_active")),
        "source": clip(fields.get("source"), 32),
        "reason": clip(fields.get("reason"), 64),
        "permission_mode": clip(fields.get("permission_mode"), 32),
        "ntype": clip(fields.get("notification_type"), 32),
        "model": model_name(fields.get("model")),
        "tokens": toks,
        "t": now,
        "max_wait_s": min(wait_s, WAIT_MAX_S) if wait_s is not None and wait_s > 0 else None,
    }
    return {k: v for k, v in p.items() if v is not None and v != []}


def second_report(event: str, fields: dict[str, Any]) -> bool:
    """True for the report that comes with no result after a switchboard tool's own call: the plugins
    send one for every other tool (#422, #493), and Codex's and Devin's matchers can't leave switchboard's
    tools out (no look-around), so their groups for every tool report those calls too. The first group's
    report, which carries the result, does everything this one would, so this one is dropped: without that
    it could take the context the other was about to carry, or report the call twice. ``tool_response`` is
    ``None`` only when the hook sent none; a result that happens to be empty is still a result."""
    return (
        event == "PostToolUse"
        and fields.get("tool_response") is None
        and OWN_TOOL_RE.match(str(fields.get("tool_name") or "")) is not None
    )


class HookUses:
    """Which Claude Code session made each call (§49.3): its PreToolUse hook reports the call's id
    with the session's, just before the call itself arrives (5 ms before, in #380's spike). Kept
    per token, so one device's reports never name another's sessions, for a couple of minutes,
    and at most ``USES_MAX`` of them."""

    def __init__(self, clock: Any) -> None:
        self.clock = clock
        self.uses: OrderedDict[tuple[int, str], tuple[str, float]] = OrderedDict()
        self.arrived = asyncio.Event()

    def report(self, token_id: int, tool_use_id: str, session_id: str) -> None:
        now = self.clock.now()
        self.uses[(token_id, tool_use_id)] = (session_id, now)
        self.uses.move_to_end((token_id, tool_use_id))
        while self.uses and (
            len(self.uses) > USES_MAX or next(iter(self.uses.values()))[1] < now - USES_TTL_S
        ):
            self.uses.popitem(last=False)
        arrived, self.arrived = self.arrived, asyncio.Event()
        arrived.set()

    def get(self, token_id: int, tool_use_id: str) -> str | None:
        got = self.uses.get((token_id, tool_use_id))
        return got[0] if got is not None and got[1] >= self.clock.now() - USES_TTL_S else None

    async def session(self, token_id: int, tool_use_id: str) -> str | None:
        """The session that made this call, waiting a moment (``HOOK_WAIT_S``) for its hook's
        report if it hasn't come yet: the two requests can arrive in either order."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HOOK_WAIT_S
        while True:
            got = self.get(token_id, tool_use_id)
            if got is not None:
                return got
            left = deadline - loop.time()
            if left <= 0:
                return None
            try:
                await asyncio.wait_for(self.arrived.wait(), left)
            except TimeoutError:
                return None


class InputUses:
    """A command hook's report, paired with IDs injected into that same tool call's input."""

    def __init__(self, clock: Any) -> None:
        self.clock = clock
        self.uses: OrderedDict[tuple[int, str], tuple[str, str, str, float]] = OrderedDict()

    def report(self, token_id: int, harness: str, sid: str, use: str, tool: str) -> None:
        now = self.clock.now()
        self.uses[(token_id, use)] = (harness, sid, tool, now)
        self.uses.move_to_end((token_id, use))
        while self.uses and (
            len(self.uses) > USES_MAX or next(iter(self.uses.values()))[3] < now - USES_TTL_S
        ):
            self.uses.popitem(last=False)

    def take(self, token_id: int, harness: str, sid: str, use: str, tool: str) -> bool:
        got = self.uses.pop((token_id, use), None)
        return bool(
            got is not None and got[:3] == (harness, sid, tool) and got[3] >= self.clock.now() - USES_TTL_S
        )


class HttpTools:
    """``build_server``'s backend inside the broker (``mcp.server.ToolBackend``), one for every
    agent over HTTPS. Each tool call's caller is worked out by ``prime``, from the request the call
    came on, and kept in a context variable for the rest of that call."""

    def __init__(self, state: "BrokerState") -> None:
        self.state = state
        self._caller: ContextVar[Caller | None] = ContextVar("switchboard_http_caller", default=None)
        self._ids = itertools.count(1 << 48)  # connection ids apart from the socket's
        self.uses = HookUses(state.clock)
        self.input_uses = InputUses(state.clock)
        self.input_session: ContextVar[str | None] = ContextVar("switchboard_input_session", default=None)
        # a cloud call's own ``screen_name``, cut and normalized, taken out of its arguments by
        # ``InputIdentity`` (#1068): None when the call carried none, "" when it carried one that is no name
        self.cloud_screen_name: ContextVar[str | None] = ContextVar(
            "switchboard_cloud_screen_name", default=None
        )
        self.session_auth: AgentAuth | None = None

    @property
    def harness(self) -> str | None:
        c = self._caller.get()
        return c.harness if c is not None else None

    @property
    def creds(self) -> dict[tuple[str | None, str], str]:
        """The caller's memberships, from the store: ``(thread id, room) -> "m:<id>"``. A fresh
        dict each time, so what a tool writes into it goes nowhere, and nothing needs to."""
        c = self._served()
        if c is None:
            return {}
        try:
            rooms = self.state.agents.http_rooms(c.conn, c.thread)
        except ServiceError:
            return {}
        return {(c.thread, room.name): f"m:{m.id}" for room, m in rooms}

    def _served(self) -> Caller | None:
        c = self._caller.get()
        if c is not None and c.harness == cloud_agents.HARNESS:
            # a cloud agent (§49.16): served only while the admin switch is on, checked on every call
            if not cloud_agents.enabled(self.state.store):
                return None
            name = cloud.name_of_thread(c.thread)
            if name is not None and (waker := getattr(self.state, "waker", None)) is not None:
                waker.called(c.token.id, name)  # a run its routine started is still working (§49.17)
            return c
        served = {*CLIENTS.values(), *CLIENT_PREFIXES.values(), "test"}
        return c if c is not None and c.harness in served else None

    def refused(self) -> str:
        """Why the caller isn't served (``_served`` is None): a cloud token while cloud agents are off, or a
        client that is none of the six harnesses."""
        c = self._caller.get()
        if c is not None and c.harness == cloud_agents.HARNESS:
            return cloud_agents.OFF
        if cloud_agents.enabled(self.state.store):
            return f"{UNSUPPORTED}. A cloud agent needs a cloud agent's token: {cloud_agents.NOT_CLOUD}"
        return UNSUPPORTED

    async def prime(self, ctx: Context | None) -> None:
        try:
            scope: Scope = dict(get_http_request().scope)
            token = scope.get("state", {}).get("agent_token")
        except RuntimeError:  # not over HTTP at all
            scope = {}
            token = None
        if not isinstance(token, AgentTokenRow):
            self._caller.set(None)
            return
        info = client_info(ctx)
        test: dict[str, str] | None = None
        if token.is_cloud:
            # A cloud agent's token is only ever a cloud agent, whatever its client says it is (§49.16), and
            # no header or key it sends is read. Which of the token's agents the call is (#1064, #1068): the
            # name the call itself passes, when it is one of the token's agents now (any other name is none,
            # never a fallback), else the name its MCP connection last joined as, else the token's one agent
            # when it has exactly one, else none, and the call is refused (``cloud_unnamed``).
            sid = scope.get("state", {}).get("mcp_session_id")
            sid = sid if isinstance(sid, str) else None
            conn = self.conn_for(token, cloud_agents.HARNESS, info, plugin=None)
            name = self._cloud_name(token, sid)
            thread = cloud.thread(token.id, name) if name is not None else None
            self._caller.set(Caller(token, cloud_agents.HARNESS, thread, conn, mcp_session=sid))
            return
        if self.state.test_mode and info.get("name") == TEST_CLIENT:
            harness = "test"
            test = {
                "session": _header(scope, TEST_SESSION_HEADER) or "",
                "ack": _header(scope, TEST_ACK_HEADER) or "",
            }
        else:
            harness = harness_of(info.get("name", "")) or "unknown"
        unified = _cursor_build_of_grok(scope, info)
        if unified:
            harness = "grok"
        plugin = (_header(scope, plugin_versions.HEADER) or "")[:PLUGIN_RAW_MAX]
        conn = self.conn_for(token, harness, info, test=test, plugin=plugin)
        if harness == "test":
            thread = None
        elif harness in ("cursor", "devin") or unified:
            # the session is the one the call's matched hook report named (``InputIdentity``): Cursor's
            # build of Grok sends ``{{session_id}}`` unfilled, so its header is never read (§49.15)
            thread = self.input_session.get()
        elif harness == "claude":
            use = _id(request_meta(ctx).get(TOOL_USE_KEY))
            thread = await self.uses.session(token.id, use) if use is not None else None
        elif harness == "opencode":
            thread = _id(request_meta(ctx).get(OPENCODE_SESSION_KEY))
        elif harness == "antigravity":
            # A claim of the client like OpenCode's (§49.20): the conversation, cut and checked. A call whose
            # root conversation is there and is not the same one is a subagent's, and names no session.
            meta = request_meta(ctx)
            thread = _id(meta.get(ANTIGRAVITY_SESSION_KEY))
            root = meta.get(ANTIGRAVITY_ROOT_KEY)
            if root is not None and _id(root) != thread:
                thread = None
        elif harness == "grok":
            # Grok Build fills this header from its own {{session_id}} template on every request (§49.15): the
            # session id its hooks report too. A claim of the client, under the token's device, as Codex's is.
            thread = _id(_header(scope, SESSION_HEADER))
        else:
            thread = self._thread_of(ctx)
        key = scope.get("state", {}).get("listener_key")
        self._caller.set(Caller(token, harness, thread, conn, key if isinstance(key, str) else None))
        if harness in ("claude", "codex") and isinstance(key, str):
            self.state.listener_keys.claim(token, key, harness=harness)
        if harness == "codex" and thread is not None and isinstance(key, str):
            self.state.listener_keys.name_codex_session(token, key, thread)
        if harness == "codex" and thread is not None and self.session_auth is not None:
            sid = scope.get("state", {}).get(
                "mcp_session_id"
            )  # the client's ID (AgentAuth), not the library's
            if sid is not None and scope.get("method") == "POST":
                self.session_auth.record_thread(sid, token.id, thread)

    def conn_for(
        self,
        token: AgentTokenRow,
        harness: str,
        info: dict[str, str] | None = None,
        *,
        test: dict[str, str] | None = None,
        plugin: str | None = None,
    ) -> HttpConn:
        """A connection for one call of ``harness`` on the token's device (§49.3). A scripted test
        agent (``test``: its session key and ack mode, from its headers, §9.6) has no device: its
        sessions are on the empty host, as the local test agent's always were."""
        host = "" if harness == "test" else token.device
        agent = AgentConn(
            harness=harness,
            host=host,
            client_info=info or {},
            test_session=(test or {}).get("session"),
            ack_mode=(test or {}).get("ack"),
            plugin_header=plugin,
        )
        return HttpConn(next(self._ids), host, agent)

    def _cloud_name(self, token: AgentTokenRow, sid: str | None) -> str | None:
        """The agent a cloud token's call is (#1064, #1068): the name the call passes, if it is one of the
        token's agents now (a name it doesn't have is None, and never falls back, so the call is refused and
        changes nothing); else the name its connection joined as; else the token's one agent; else None.
        Claude's connector may keep no MCP session, so a call has to be able to name its agent. That adds no
        power: any connection of the token can already become any of its agents by joining with the name."""
        agents = self.state.store.cloud_agents_of(cloud.token_prefix(token.device, token.id))
        said = self.cloud_screen_name.get()
        if said is not None:
            return said if any(a["name"] == said for a in agents) else None
        auth = self.session_auth
        session = auth.sessions.get(sid) if auth is not None and sid is not None else None
        if session is not None and session.token_id == token.id and session.cloud_name is not None:
            return session.cloud_name
        return agents[0]["name"] if len(agents) == 1 else None

    def unnamed_reply(self) -> str:
        """The refusal of a cloud call that names no agent of its token: its own agents, and what to do."""
        c = self._caller.get()
        agents = (
            [
                a["name"]
                for a in self.state.store.cloud_agents_of(cloud.token_prefix(c.token.device, c.token.id))
            ]
            if c is not None
            else []
        )
        return cloud_agents.unnamed(agents, self.cloud_screen_name.get())

    def cloud_unnamed(self) -> bool:
        """The caller is a cloud token's connection that hasn't said which of the token's agents it is."""
        c = self._caller.get()
        return c is not None and c.harness == cloud_agents.HARNESS and c.thread is None

    def _cloud_join(self, c: Caller, params: dict[str, Any]) -> dict[str, Any]:
        """A cloud agent's join names the agent (#1064): its session is the token and the screen name it
        joins as. A name that isn't one is left to ``join`` to refuse."""
        raw = params.get("screen_name")
        name = raw.strip().lower().lstrip("@") if isinstance(raw, str) else ""
        out = {k: v for k, v in params.items() if k != "thread_id"}
        try:
            out["thread_id"] = cloud.thread(c.token.id, name)
        except ValueError:
            pass
        return out

    def _cloud_joined(self, c: Caller, res: dict[str, Any]) -> None:
        """This connection is the agent it joined as now, until it joins as another (#1064)."""
        name = res.get("screen_name")
        auth = self.session_auth
        if not isinstance(name, str) or c.mcp_session is None or auth is None:
            return
        session = auth.sessions.get(c.mcp_session)
        if session is not None and session.token_id == c.token.id:
            session.cloud_name = name

    async def on_hook(self, fields: dict[str, Any]) -> str:
        """A harness's hook, by its token (``prime`` ran): Claude Code's PreToolUse names the
        session of the call it precedes; every other event goes to the session it names (§49.4),
        and the answer is the hook's reply, checked (``reply_for``)."""
        c = self._served()
        if c is not None and c.harness == cloud_agents.HARNESS:
            # a cloud agent has no hooks (§49.16): nothing it reports here is taken, and nothing is answered
            raise ToolError("a cloud agent has no hooks")
        if c is None or c.harness in ("opencode", "grok", "antigravity"):
            # none reports through this tool: OpenCode posts to /mcp/status, the command hooks of Grok Build
            # and Antigravity to /mcp/event (§49.15, §49.20), so a call of it from any is the model's, and
            # does nothing
            return "{}"
        event, sid = str(fields.get("event") or ""), _id(fields.get("session_id"))
        if c.harness == "claude" and c.key is not None and sid:
            # the signed-in connection that carries a listener key's hash says which session the key is for
            self.state.listener_keys.name_session(c.token, c.key, sid)
        if event == "PermissionRequest":
            # A PermissionRequest hook's output is a permission decision in Codex and Devin, and an
            # mcp_tool hook's output is this reply (live, Codex 0.158.0: an "allow" in it approved the
            # call). So the reply is the one thing that must not be able to decide, and this door is shut:
            # the only way to report a prompt is a command hook that discards the reply (/mcp/event, §49.9).
            return json.dumps({"out": None, "batch_id": None}) if c.harness == "test" else "{}"
        if event == "PreToolUse":
            use = _id(fields.get("tool_use_id"))
            if c.harness == "claude" and sid and use:
                self.uses.report(c.token.id, use, sid)
            return "{}"
        if from_subagent(fields):
            # A subagent's tool calls run the session's hooks with the session's id (#446). It is
            # not in the room, so nothing is delivered to it, and nothing it did settles anything for
            # the session: no confirmation, no status. The messages wait for the session's own hook.
            # The one thing a tool that ran in it says is that an approval prompt was answered (#472).
            if event in ("PostToolUse", "PostToolUseFailure"):
                svc: Any = self.state.agents  # an HttpConn stands in for the socket's Conn
                svc.subagent_tool_ran(c.conn, sid)
            return "{}"
        if second_report(event, fields):
            return "{}"
        params = hook_params(event, fields, self.state.clock.now())
        agents: Any = self.state.agents  # an HttpConn stands in for the socket's Conn
        try:
            hung_up, res = await self._unless_hung_up(agents.http_hook(c.conn, c.harness, event, params))
        except asyncio.CancelledError:
            # the hook went away (Codex: Esc while its Stop hook waited): so does its park
            agents.run(self.state.engine.close_conn_sinks(c.conn.id))
            raise
        if hung_up:
            # The client closed the hook's request and sent no cancel (#576): a 2025 client that does that has
            # dropped the line, to the MCP library, and the call ran on. A Stop hook's park would wait to its
            # own timeout with nobody to answer, so it goes now, as a cancelled one does. Nobody reads this.
            log.info("a %s client closed its %s hook's request: its park is closed", c.harness, event)
            agents.run(self.state.engine.close_conn_sinks(c.conn.id))
            return "{}"
        if res.get("ended") == "restarting":
            # MCP already sent its SSE headers: an HTTP status cannot be replaced mid-stream.
            # A tool error ends the hook without inventing a hook-output shape (§7.3).
            raise ToolError(RESTART_MESSAGE)
        if c.harness == "test":
            # the scripted test agent (§9.6; a test-mode broker only) reads the engine's own answer,
            # not a shape of the table, so a test sees the text and the batch it was given
            out = res.get("out")
            if isinstance(out, dict) and res.get("batch_id") is not None:
                agents.hook_ack(c.conn, {"batch_id": res.get("batch_id"), "ack": res.get("ack")})
            return json.dumps({"out": out, "batch_id": res.get("batch_id")})
        reply = reply_for(c.harness, event, res.get("out"))
        if reply is None:
            return "{}"
        agents.hook_ack(c.conn, {"batch_id": res.get("batch_id"), "ack": res.get("ack")})
        return json.dumps(reply)

    def thread_id(self, ctx: Context | None) -> str | None:
        """The caller's session within its MCP connection: a Codex thread, or the Claude Code
        session its PreToolUse hook reported for this call (``prime`` worked it out)."""
        c = self._caller.get()
        return c.thread if c is not None else self._thread_of(ctx)

    @staticmethod
    def _thread_of(ctx: Context | None) -> str | None:
        """Codex: ``_meta.threadId`` of this call (one MCP session serves many threads)."""
        return _id(request_meta(ctx).get("threadId"))

    def wait_cap(self) -> int:
        """The caller's harness cap on ``wait()``: the one its adapter applies (``[claude] wait_cap_s`` and
        the like, §9.1), so a config value raises the tool's cap as well as lowers it (#547)."""
        return self.state.engine.adapter_for(self.harness or "unknown").caps().wait_cap_s

    def wait_cap_note(self) -> str:
        """What a capped ``wait()`` tells the caller to do for a longer wait: its adapter's line (#878)."""
        return self.state.engine.adapter_for(self.harness or "unknown").long_wait_note

    async def call(self, method: str, params: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        c = self._caller.get()
        if c is None:
            return {"ok": False, "error": "no agent token on this call", "code": "unauthorized"}
        if self._served() is None:
            return {"ok": False, "error": self.refused(), "code": "unsupported"}
        name = METHODS.get(method)
        if name is None:
            return {"ok": False, "error": f"unknown method {method}", "code": "bad_request"}
        tool = "share" if method == "agent.say" and "attachment" in params else name
        if tool in cloud_agents.CLOUD_ONLY and not c.token.is_cloud:
            return {"ok": False, "error": cloud_agents.CLOUD_ONLY[tool], "code": "forbidden"}
        if c.harness == cloud_agents.HARNESS:
            if method == "agent.join":
                params = self._cloud_join(c, params)
            elif c.thread is None and method != "agent.rooms":
                return {"ok": False, "error": self.unnamed_reply(), "code": "not_member"}
        try:
            res = getattr(self.state.agents, name)(c.conn, params)
            if asyncio.iscoroutine(res):
                if method == "agent.wait":
                    res = await self._wait_unless_hung_up(c, params, res, timeout)
                    if res is None:
                        return {"ok": False, "error": HUNG_UP, "code": "cancelled"}
                else:
                    res = await asyncio.wait_for(res, timeout)
        except ServiceError as e:
            return {"ok": False, "error": e.message, "code": e.code}
        except TimeoutError:
            return {"ok": False, "error": "switchboard took too long to answer", "code": "timeout"}
        if res.get("status") == "restarting":
            return {
                "ok": False,
                "code": "restarting",
                "error": RESTART_MESSAGE,
                "retry_after_s": RETRY_AFTER_S,
            }
        if method == "agent.join" and c.harness == cloud_agents.HARNESS:
            self._cloud_joined(c, res)
        return {"ok": True, **res}

    @staticmethod
    async def _hung_up() -> None:
        """Return when the client closes the request this call came on; never, for a call that did not
        come over HTTP. The same ``receive`` the response's own disconnect watch reads: uvicorn answers
        every ``receive`` with ``http.disconnect`` once the connection is gone (#559)."""
        try:
            receive = get_http_request().receive
        except RuntimeError:  # not over HTTP at all
            await asyncio.Event().wait()
        while True:
            if (await receive())["type"] == "http.disconnect":
                return

    async def _unless_hung_up(self, work: Awaitable[Any]) -> tuple[bool, Any]:
        """``(False, answer)`` of ``work``, or ``(True, None)`` if the client hung up on the call first
        (#559, #576): then ``work`` is cancelled and finished, so it lets go of its sink's future before the
        caller closes the sink, and an error that came with the hang-up is read, so it is not logged as lost.

        The MCP library cancels a tool call in two cases: a 2026-07-28 request (Claude Code, Devin) whose
        response stream closes, and a 2025 session (Codex, Cursor, OpenCode) that posts
        ``notifications/cancelled``. It does not for a 2025 client that closes the stream and sends nothing:
        that is a dropped line to it, not a cancel, and the call ran on to its own timeout. So the request is
        watched here as well. A client that stops waiting but keeps its stream open and reading can't be told
        from one that is still waiting.
        """
        answer = asyncio.ensure_future(work)
        gone = asyncio.ensure_future(self._hung_up())
        hung_up = False
        try:
            await asyncio.wait({answer, gone}, return_when=asyncio.FIRST_COMPLETED)
            hung_up = gone.done()
        finally:
            gone.cancel()
            if not answer.done():
                answer.cancel()
        if not hung_up:
            return False, await answer
        await asyncio.gather(answer, return_exceptions=True)
        return True, None

    async def _wait_unless_hung_up(
        self, c: Caller, params: dict[str, Any], waiting: Coroutine[Any, Any, dict[str, Any]], timeout: float
    ) -> dict[str, Any] | None:
        """``agent.wait``'s answer, or None if the client hung up on the call first (#559). A message that
        arrived after the hang-up went to a wait nobody could read, and came back 10 s later as
        ``no_confirm``. So a wait whose request is gone is taken back at once with ``unwait``, as a cancelled
        one is, and what it was given goes back to pending."""
        hung_up, res = await self._unless_hung_up(asyncio.wait_for(waiting, timeout))
        if not hung_up:
            return res
        log.info("a %s client closed its wait() request: the wait is closed", c.harness)
        self.unwait({**params})
        return None

    async def find_cred(self, room: str, tid: str | None) -> tuple[str, str] | str:
        """The caller's membership in ``room``, as ``(canonical room, "m:<id>")``, or an error
        for the tool's result."""
        try:
            name = normalize_room(room)
        except InvalidName as e:
            return err(str(e), "bad_request")
        c = self._served()
        if c is None:
            return err(self.refused() if self._caller.get() is not None else "no agent token", "unsupported")
        if self.cloud_unnamed():
            return err(self.unnamed_reply(), "not_member")
        try:
            got = self.state.agents.http_room(c.conn, name, tid)
        except ServiceError as e:
            return err(e.message, e.code)
        if got is None:
            return err(f'you are not in {name}: call join("{name}", your_screen_name) first', "not_member")
        r, m = got
        return r.name, f"m:{m.id}"

    def base(self, cred: str, tid: str | None) -> dict[str, Any]:
        p: dict[str, Any] = {"cred": cred}
        if tid:
            p["thread_id"] = tid
        return p

    def unwait(self, params: dict[str, Any]) -> None:
        c = self._served()
        if c is None:
            return
        agents: Any = self.state.agents  # an HttpConn stands in for the socket's Conn
        try:
            agents.unwait(c.conn, params)
        except ServiceError:
            pass  # the membership or the wait ended meanwhile


async def _reply(send: Send, status: int, data: dict[str, Any], *extra: tuple[bytes, bytes]) -> None:
    body = json.dumps(data).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
                *extra,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _header(scope: Scope, name: bytes) -> str | None:
    for k, v in scope.get("headers", []):
        if k.lower() == name:
            return str(v.decode("latin-1"))
    return None


def _cursor_build_of_grok(scope: Scope, info: dict[str, str]) -> bool:
    """Cursor's own build of Grok (§49.15): its MCP client is ``Cursor``, and switchboard's Grok plugin says
    so in ``X-Switchboard-Harness: grok``. The header is a claim like the client's name: that exact value,
    for that exact client, and it changes nothing for any other."""
    return info.get("name") == "Cursor" and _header(scope, GROK_BUILD_HEADER) == "grok"


def _input_harness(scope: Scope, info: dict[str, str]) -> str | None:
    """The harness of a client whose calls name no session, so each needs its hook's report (``InputUses``):
    Cursor, Cursor's build of Grok, or Devin; None for any other client."""
    if _cursor_build_of_grok(scope, info):
        return "grok"
    return {"Cursor": "cursor", "rmcp": "devin"}.get(info.get("name", ""))


def _plugin_raw(scope: Scope) -> str | None:
    """The plugin-version header of a hook or listener request, cut, or None when it carried none: a
    request without it says nothing about the plugin (§49.13)."""
    raw = _header(scope, plugin_versions.HEADER)
    return raw[:PLUGIN_RAW_MAX] if raw is not None else None


@dataclass(frozen=True)
class Door:
    """Who is at ``/mcp/listen`` or ``/mcp/session``: the token (a key's own token, when it came in with a
    listener key) and the key itself, or None for a token."""

    row: AgentTokenRow
    key: str | None = None


class AgentAuth:
    """In front of ``/mcp`` (§49.2): no browser, a live agent token, and an MCP session used only
    with the token that opened it."""

    def __init__(
        self, app: Callable[[Scope, Receive, Send], Awaitable[None]], state: "BrokerState", tools: HttpTools
    ):
        self.app = app
        self.state = state
        self.tools = tools
        self._session_numbers = itertools.count(1)
        self.sessions: OrderedDict[str, McpSession] = OrderedDict()  # Mcp-Session-Id -> owner, threads
        self.latest: dict[tuple[int, str], str] = {}  # token and thread -> latest serving MCP session
        self.touched: dict[int, float] = {}  # token id -> when its last use was written
        self._reopening = asyncio.Lock()  # one session is opened again at a time: the same ID, once
        self._ending: set[asyncio.Future[None]] = set()  # SessionEnds of a DELETE that stopped unanswered

    def token(self, scope: Scope, *, cloud: bool = False) -> AgentTokenRow | None:
        """The live agent token this request carries: ``Authorization: Bearer sbat_…`` (a hand-made server,
        a browser sign-in), else ``X-Switchboard-Token`` (the plugin's typed token: Claude Code starts no
        browser sign-in for a server with an Authorization header, even an empty one, §49.5). The first
        that is live wins, and a listener key (``sbl_``) is neither. A cloud agent's token (§49.16) counts
        only where ``cloud`` says so, which is ``/mcp`` alone: every hook route, the listener and a hosted
        call take it for no token at all."""
        scheme, _, value = (_header(scope, b"authorization") or "").partition(" ")
        for given in (
            value.strip() if scheme.lower() == "bearer" else "",
            (_header(scope, TOKEN_HEADER) or "").strip(),
        ):
            if agent_tokens.TOKEN_RE.fullmatch(given):
                row = self.state.store.agent_token_by_hash(agent_tokens.token_hash(given))
                if row is not None:
                    return row if cloud or not row.is_cloud else None
        return None

    async def door(self, scope: Scope, send: Send, message: str) -> "Door | None":
        """Who is at ``/mcp/listen`` or ``/mcp/session`` (§49.4, §49.11): an agent token, or a listener
        key, which is only ever taken here, as ``Authorization: Bearer sbl_…``. A refusal is answered here
        (401: ``unauthorized`` for a token, ``unknown_key`` or ``revoked`` for a key) and returns None."""
        scheme, _, value = (_header(scope, b"authorization") or "").partition(" ")
        value = value.strip()
        if scheme.lower() == "bearer" and value.startswith(listener_keys.PREFIX):
            got = self.state.listener_keys.check(value, None)
            # a cloud agent's token never claims a key (§49.16), so a key of one is refused as unknown
            if got.token is None or got.token.is_cloud:
                why = got.why or "unknown_key"
                await _reply(send, 401, {"error": why, "message": "the listener key was not accepted"})
                return None
            self.touch(got.token)
            return Door(got.token, value)
        row = self.token(scope)
        if row is None:
            await _reply(send, 401, {"error": "unauthorized", "message": message})
            return None
        self.touch(row)
        return Door(row)

    async def other_session(
        self, door: "Door", session_id: str | None, send: Send, *, harness: str = "claude"
    ) -> bool:
        """A key is for one session: True, after answering 403 ``wrong_session``, when this one is another
        (or none). A token is for any of its device's sessions."""
        if door.key is None:
            return False
        if session_id is None:
            await _reply(send, 400, {"error": "bad_request", "message": "a session id is needed"})
            return True
        if self.state.listener_keys.check(door.key, session_id, harness=harness).token is None:
            await _reply(
                send, 403, {"error": "wrong_session", "message": "the listener key is for another session"}
            )
            return True
        return False

    def touch(self, row: AgentTokenRow) -> None:
        now = self.state.clock.now()
        if now - self.touched.get(row.id, float("-inf")) >= TOUCH_S:
            self.touched[row.id] = now
            self.state.store.agent_token_used(row.id)

    def bind(self, session_id: str, token_id: int, inner: str | None = None) -> McpSession:
        if session_id not in self.sessions:
            self.sessions[session_id] = McpSession(token_id, next(self._session_numbers), inner=inner)
        session = self.sessions[session_id]
        self.sessions.move_to_end(session_id)
        while len(self.sessions) > SESSIONS_MAX:
            self.forget(next(iter(self.sessions)))
        return session

    def forget(self, session_id: str, *, ending: bool = False) -> McpSession | None:
        """Forget a session. ``ending`` (its client's DELETE) leaves the threads it served last pointing at it
        in ``latest`` until ``_end_served`` decides, thread by thread, whether it is still the newest."""
        session = self.sessions.pop(session_id, None)
        if session is not None and not ending:
            for thread in session.threads:
                key = (session.token_id, thread)
                if self.latest.get(key) == session_id:
                    del self.latest[key]
        return session

    def record_thread(self, session_id: str, token_id: int, thread: str) -> None:
        """Remember only a checked call on this token's known transport session."""
        session = self.sessions.get(session_id)
        if session is not None and session.token_id == token_id:
            session.threads.add(thread)
            key = (token_id, thread)
            previous = self.latest.get(key)
            newer = self.sessions.get(previous) if previous is not None else None
            if newer is None or session.generation >= newer.generation:
                self.latest[key] = session_id

    async def reopen(self, scope: Scope, row: AgentTokenRow, sid: str) -> McpSession | None:
        """Open again, for this token, a session the broker opened for it before a restart (§49.2, #823).

        Session IDs live in the MCP library's memory, so after a restart every ID answers 404, and a client
        must initialize a new session. Cursor never does: it keeps the ID and every switchboard tool fails
        until it restarts. So the broker keeps which client opened each session (``mcp_sessions``, by the
        ID's sha256) and, when one of the same token's IDs comes back unknown, initializes a session itself
        as that client did, with nothing else. The client keeps its ID: the broker maps it to the new one.
        Another token's ID, one the client deleted, one past its month, or one the broker never opened stays
        unknown (404). The library may answer with another protocol than the one asked for: the session uses
        the one it answered. A reopen that fails, or whose record went while it ran (the client's DELETE, a
        revoked token), ends the library session it started, so none is left that nothing can reach: whatever
        way it leaves after the library named that session (a refusal, an error, a cancellation, a database
        error), only the bind keeps it."""
        if not SESSION_ID_RE.fullmatch(sid):
            return None
        async with self._reopening:
            session = self.sessions.get(sid)
            if session is not None:  # opened again by a request that came at the same moment
                return session if session.token_id == row.id else None
            opened = self.state.store.mcp_session(row.id, _sid_hash(sid), REOPEN_IDLE_S)
            if opened is None:
                return None
            asked = _header(scope, b"mcp-protocol-version")
            protocol = asked if asked is not None and PROTOCOL_RE.fullmatch(asked) else opened.protocol
            params = {
                "protocolVersion": protocol,
                "capabilities": {},
                "clientInfo": {"name": opened.client_name, "version": opened.client_version},
            }
            initialize = {"jsonrpc": "2.0", "id": REOPEN_ID, "method": "initialize", "params": params}
            status, inner, body = await self._inner(scope, initialize, None, None)
            if inner is None:
                log.warning("could not open an MCP session again after a restart (status %s)", status)
                return None
            # From here the library holds a session nothing else can reach: every way out but the bind ends
            # it, an exception or a cancellation included (#903, F9)
            negotiated: str | None = None
            bound: McpSession | None = None
            try:
                negotiated = _negotiated(body) if status == 200 else None
                if negotiated is None:
                    log.warning("could not open an MCP session again after a restart (status %s)", status)
                    return None
                done = {"jsonrpc": "2.0", "method": "notifications/initialized"}
                status, _, _ = await self._inner(scope, done, inner, negotiated)
                if status != 202:
                    log.warning("could not open an MCP session again after a restart (status %s)", status)
                    return None
                # read again, with no await before the bind: a DELETE or a revoke while the handshake ran wins
                if not self.state.store.mcp_session_reopened(row.id, opened.sid_hash, negotiated):
                    log.info("an MCP session was ended while it was being opened again")
                    return None
                log.info("opened an MCP session again after a restart")
                bound = self.bind(sid, row.id, inner)
                return bound
            finally:
                if bound is None:
                    # on its own task, so a cancellation of this request can't stop it half way; the
                    # cancellation goes on to the caller once the DELETE is done
                    await asyncio.shield(self._end(scope, inner, negotiated))

    async def _end(self, scope: Scope, inner: str, protocol: str | None) -> None:
        """End a library session the broker opened and won't use (an MCP DELETE): nothing could reach it. It
        never raises: an error ending it is logged by its type, and never hides the one the request had."""
        try:
            status, _, _ = await self._inner(scope, None, inner, protocol)
        except Exception as e:
            log.warning("could not end an MCP session the broker opened (%s)", type(e).__name__)
            return
        if status not in (200, 202, 204, 404):
            log.warning("could not end an MCP session the broker opened (status %s)", status)

    async def _inner(
        self, scope: Scope, message: dict[str, Any] | None, session_id: str | None, protocol: str | None
    ) -> tuple[int | None, str | None, bytes | None]:
        """Send one JSON-RPC message to the MCP endpoint as the request in ``scope`` would (its host, its
        token in the request state), or a DELETE of ``session_id`` for None, and return the answer's status,
        the session ID it names and its body (None past ``REOPEN_REPLY_MAX``)."""
        body = json.dumps(message).encode() if message is not None else b""
        own = {b"mcp-session-id", b"mcp-protocol-version", b"mcp-method", b"last-event-id"}
        own |= {b"content-length", b"content-type", b"accept"}
        headers = [(k, v) for k, v in scope.get("headers", []) if k.lower() not in own]
        headers += [
            (b"accept", b"application/json, text/event-stream"),
            (b"content-length", str(len(body)).encode()),
        ]
        if message is not None:
            headers.append((b"content-type", b"application/json"))
        if protocol is not None:
            headers.append((b"mcp-protocol-version", protocol.encode()))
        inner_scope = {
            **scope,
            "method": "POST" if message is not None else "DELETE",
            "query_string": b"",
            "headers": _with_session(headers, session_id),
        }
        finished = asyncio.Event()
        delivered = False
        status: int | None = None
        named: str | None = None
        answer: bytes | None = b""

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await finished.wait()  # a stream that watches for the client hanging up sees it only now
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status, named, answer
            if message["type"] == "http.response.start":
                status = message["status"]
                named = next(
                    (
                        v.decode("latin-1")
                        for k, v in message.get("headers", [])
                        if k.lower() == b"mcp-session-id"
                    ),
                    None,
                )
            elif message["type"] == "http.response.body":
                if answer is not None:
                    answer += message.get("body", b"")
                    if len(answer) > REOPEN_REPLY_MAX:
                        answer = None  # read no further: the answer is too long to be one
                if not message.get("more_body", False):
                    finished.set()

        try:
            await self.app(inner_scope, receive, send)
        finally:
            finished.set()
        return status, named, answer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if _header(scope, b"origin") is not None:
            await _reply(
                send, 403, {"error": "forbidden", "message": "agents only: a browser can't call /mcp"}
            )
            return
        row = self.token(scope, cloud=True)
        if row is None:
            await _reply(
                send,
                401,
                {
                    "error": "unauthorized",
                    "message": "an agent token is needed: make one in Settings → Agents, or sign in"
                    " from the agent (OAuth)",
                },
                (b"www-authenticate", challenge(self.state)),
            )
            return
        sid = _header(scope, b"mcp-session-id")
        session = self.sessions.get(sid) if sid is not None else None
        method = scope.get("method")
        if sid is not None and (
            (session is not None and session.token_id != row.id) or (method == "DELETE" and session is None)
        ):
            # another token's session: as if it didn't exist (the client starts a new one)
            if session is None and SESSION_ID_RE.fullmatch(sid):
                self.state.store.mcp_session_forget(row.id, _sid_hash(sid))  # its client ended it
            await _reply(send, 404, {"error": "not_found", "message": "no such MCP session"})
            return
        self.touch(row)
        scope.setdefault("state", {})["agent_token"] = row
        if sid is not None and session is None and method in ("POST", "GET"):
            session = await self.reopen(scope, row, sid)
        if sid is not None and session is None:
            # Fail closed (§49.2): an ID this token didn't open and the broker can't open again for it never
            # reaches the library, which knows sessions by its own IDs and not by token. A reopened session's
            # library ID is no key here, so it is unknown too: a client reaches one only through its own ID.
            await _reply(send, 404, {"error": "not_found", "message": "no such MCP session"})
            return
        if sid is not None:
            scope["state"]["mcp_session_id"] = sid  # the ID the client knows, whatever the library's is
        inner = session.inner if session is not None else None
        if inner is not None:
            scope = {**scope, "headers": _with_session(list(scope.get("headers", [])), inner)}
        # a cloud agent's token never claims a listener key (§49.16): it has no listener to hold one
        h = listener_keys.ListenerKeys.hash_in(_header(scope, listener_keys.HEADER))
        h = None if row.is_cloud else h
        if h is not None:
            # the signed-in connection carries the sha256 of the key its machine made: the key is its token's
            self.state.listener_keys.claim(row, h, harness="unknown")
            scope["state"]["listener_key"] = h

        captured = b""
        # a request with no session may be an initialize: what it says is kept, to open it again (#823)
        opens = sid is None and method == "POST"
        inspect_client = h is not None or opens
        opening: tuple[str, str, str] | None = None

        async def receive_claim() -> dict[str, Any]:
            nonlocal captured, inspect_client, opening
            message = await receive()
            if inspect_client and message["type"] == "http.request":
                body = message.get("body", b"")
                if len(captured) + len(body) > LISTENER_META_MAX:
                    captured, inspect_client = b"", False
                else:
                    captured += body
                    if not message.get("more_body"):
                        kind = _listener_harness(captured)
                        if h is not None and kind != "unknown":
                            self.state.listener_keys.claim(row, h, harness=kind)
                        if opens:
                            opening = _opening(captured)
                        captured, inspect_client = b"", False
            return message

        response_status: int | None = None

        async def send_binding(message: dict[str, Any]) -> None:
            nonlocal response_status
            if message["type"] == "http.response.start":
                response_status = message["status"]
                headers = list(message.get("headers", []))
                for k, v in headers:
                    if k.lower() != b"mcp-session-id":
                        continue
                    named = v.decode("latin-1")
                    if sid is not None and inner is not None and named == inner:
                        # a session opened again answers with the ID its client knows
                        message = {**message, "headers": _with_session(headers, sid)}
                        self.bind(sid, row.id)
                    else:
                        self.bind(named, row.id)
                        if opening is not None and response_status == 200 and SESSION_ID_RE.fullmatch(named):
                            try:
                                self.state.store.mcp_session_opened(
                                    row.id, _sid_hash(named), *opening, REOPEN_KEEP, REOPEN_IDLE_S
                                )
                            except store_engine.DB_ERRORS as e:
                                # the record only helps a restart: it never fails the client's own initialize
                                log.warning(
                                    "could not keep what opened an MCP session (%s)", type(e).__name__
                                )
            await send(message)

        if sid is None or method != "DELETE" or session is None:
            await self.app(scope, receive_claim if inspect_client else receive, send_binding)
            return
        # The client's DELETE of a session this token owns ends it for the broker only when the library says
        # the session is gone. When the library answered, its status says so: it ended it, or no longer has
        # it (its idle expiry, #903 F10); any other answer (a 405 from its stateless handler for a
        # non-handshake protocol, a 400, 406, 5xx) left the live transport alone. When it sent no status (an
        # exception, a cancellation), its own state says so: the pinned SDK marks the transport terminated
        # before it awaits the streams' cleanup and only then sends its 200, so a DELETE stopped in between
        # has already ended the session. Anything else, or a state that can't be read, keeps the ID and its
        # record. A resumed thread can use a newer MCP session before this old DELETE arrives, or while its
        # SessionEnds wait their turn: only the session that served a thread most recently may take it
        # offline, checked for each thread as its SessionEnd runs (``_end_served``).
        ending: asyncio.Future[None] | None = None
        try:
            await self.app(scope, receive_claim if inspect_client else receive, send_binding)
        finally:
            if response_status is None:
                gone = self._library_ended(inner if inner is not None else sid)
            else:
                gone = response_status in DELETE_GONE
            if gone:
                self.forget(sid, ending=True)
                self.state.store.mcp_session_forget(row.id, _sid_hash(sid))
                # the SessionEnds run on a task of their own: the request may be unwinding (cancelled)
                ending = asyncio.ensure_future(self._end_served(row, sid, sorted(session.threads)))
                self._ending.add(ending)
                ending.add_done_callback(self._ending.discard)
        if ending is not None:
            await asyncio.shield(ending)

    async def join_ending(self, timeout: float | None = None) -> None:
        """Broker stop: wait for the SessionEnds a DELETE left running, up to ``timeout``, then cancel the
        rest and wait for them, before the store closes (#1020)."""
        pending = [f for f in self._ending if not f.done()]
        if not pending:
            return
        timeout = ENDING_WAIT_S if timeout is None else timeout
        _, late = await asyncio.wait(pending, timeout=timeout)
        for f in late:
            f.cancel()
        if late:
            await asyncio.wait(late, timeout=timeout)

    def _library_ended(self, library_id: str) -> bool:
        """Whether the MCP library ended this session (§49.2): its manager no longer holds the ID, or holds a
        transport it marked terminated. Read from the library's own state, private to the pinned SDK, so a
        shape it doesn't have (another app in front, a newer SDK) is unknown and answers no: the session is
        kept, never forgotten on a guess."""
        manager = getattr(self.app, "session_manager", None)
        held = getattr(manager, "_server_instances", None)
        if not isinstance(held, dict):
            return False
        transport = held.get(library_id)
        if transport is None:
            return True
        return getattr(transport, "is_terminated", None) is True

    async def _end_served(self, row: AgentTokenRow, sid: str, threads: list[str]) -> None:
        """Report SessionEnd for each thread the deleted session ``sid`` still served last (§49.2, #903 F10).
        Which threads is decided as each one's turn comes, not when the DELETE ended: a newer session that
        served the thread in between owns it, and it stays online. The check and the engine's taking it
        offline have no await between them (``http_hook`` reaches the engine before its first)."""
        pending = list(threads)
        try:
            while pending:
                thread = pending.pop(0)
                key = (row.id, thread)
                if self.latest.get(key) != sid:
                    continue  # a newer session served it since, or another DELETE ended it
                del self.latest[key]
                conn = self.tools.conn_for(row, "codex")
                await self.state.agents.http_hook(
                    conn, "codex", "SessionEnd", {"sid": thread, "t": self.state.clock.now()}
                )
        finally:
            for thread in pending:  # stopped part way: leave no thread pointing at a forgotten session
                if self.latest.get((row.id, thread)) == sid:
                    del self.latest[(row.id, thread)]


class SessionHook:
    """``/mcp/session`` (§49.4): Claude Code's SessionStart and SessionEnd, which it won't run as
    ``mcp_tool`` hooks (it has no MCP connection then), sent by the plugin's ``bin/session``, a
    command hook. It posts a small JSON object with only ``SESSION_FIELDS`` and is handled exactly
    as the hook tool handles the same event: a SessionEnd takes the session offline, and a
    SessionStart after ``/clear`` or a compaction may answer with context, in the checked shape.
    Anything else is refused. The answer is always 200 with a JSON object (``{}`` for nothing),
    which the script prints for Claude Code."""

    def __init__(self, auth: AgentAuth, tools: HttpTools) -> None:
        self.auth = auth
        self.tools = tools

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await _reply(send, 405, {"error": "method", "message": "POST only"})
            return
        if _header(scope, b"origin") is not None:
            await _reply(send, 403, {"error": "forbidden", "message": "agents only"})
            return
        door = await self.auth.door(scope, send, "an agent token is needed")
        if door is None:
            return
        row = door.row
        raw = b""
        while True:
            msg = await receive()
            raw += msg.get("body", b"")
            if len(raw) > SESSION_BODY_MAX:
                await _reply(send, 413, {"error": "too_large", "message": "too large"})
                return
            if not msg.get("more_body"):
                break
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict) or body.get("event") not in SESSION_EVENTS:
            await _reply(send, 400, {"error": "bad_request", "message": "SessionStart or SessionEnd"})
            return
        fields = {k: body[k] for k in SESSION_FIELDS if isinstance(body.get(k), str)}
        if await self.auth.other_session(door, _id(fields.get("session_id")), send):
            return
        event = fields["event"]
        state = self.tools.state
        agents: Any = state.agents  # an HttpConn stands in for the socket's Conn
        conn = self.tools.conn_for(row, "claude")
        res = await agents.http_hook(conn, "claude", event, hook_params(event, fields, state.clock.now()))
        reply = reply_for("claude", event, res.get("out"))
        if reply is None:
            await _reply(send, 200, {})
            return
        await _reply(send, 200, reply)  # sent first: a batch is acknowledged once its answer went out
        agents.hook_ack(conn, {"batch_id": res.get("batch_id"), "ack": res.get("ack")})


class CommandHook:
    """A command hook reports its own session; PreToolUse also binds its call's injected IDs."""

    def __init__(self, auth: AgentAuth, tools: HttpTools) -> None:
        self.auth, self.tools = auth, tools

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await _reply(send, 405, {"error": "method"})
            return
        if _header(scope, b"origin") is not None:
            await _reply(send, 403, {"error": "forbidden"})
            return
        row = self.auth.token(scope)
        if row is None:
            await _reply(send, 401, {"error": "unauthorized"})
            return
        raw = b""
        while True:
            msg = await receive()
            raw += msg.get("body", b"")
            if len(raw) > 4096:
                await _reply(send, 413, {"error": "too_large"})
                return
            if not msg.get("more_body"):
                break
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if not isinstance(body, dict) or body.get("harness") not in (
            "cursor",
            "devin",
            "codex",
            "grok",
            "antigravity",
        ):
            await _reply(send, 400, {"error": "bad_request"})
            return
        harness = body["harness"]
        sid = _id(body.get("session_id"))
        event = body.get("event")
        if sid is None or not isinstance(event, str):
            await _reply(send, 400, {"error": "bad_request"})
            return
        if harness in ("codex", "antigravity") and scope.get("path") != EVENT_PATH:
            # Codex's one command hook reports at /mcp/event, and nowhere else; so does every one of
            # Antigravity's, whose MCP calls name their session themselves (§49.20)
            await _reply(send, 400, {"error": "bad_request"})
            return
        self.auth.touch(row)
        if scope.get("path") == PRETOOL_PATH:
            use, tool = _id(body.get("tool_use_id")), _id(body.get("tool_name"))
            names = {f"switchboard_{name}" for name in TOOL_NAMES} if harness == "cursor" else set(TOOL_NAMES)
            expected = "preToolUse" if harness == "cursor" else "PreToolUse"
            if event != expected or use is None or tool not in names:
                await _reply(send, 400, {"error": "bad_request"})
                return
            self.tools.input_uses.report(row.id, harness, sid, use, tool)
            if harness == "devin":
                conn = self.tools.conn_for(row, harness, plugin=_plugin_raw(scope))
                await self.tools.state.agents.http_hook(
                    conn,
                    harness,
                    event,
                    hook_params(
                        event,
                        # named as Devin's PostToolUse names it, which its wait loop compares (§9.5)
                        {"session_id": sid, "tool_use_id": use, "tool_name": DEVIN_TOOL_PREFIX + tool},
                        self.tools.state.clock.now(),
                    ),
                )
            await _reply(send, 200, {})
            return
        aborted = False
        if harness == "grok":
            if event not in GROK_EVENTS:
                await _reply(send, 400, {"error": "bad_request"})
                return
            if GROK_EVENTS[event] == "Stop" and event != "Stop":
                body = {k: v for k, v in body.items() if k != "wait_s"}  # a cancelled turn is never held
                aborted = True  # and stays a cancel or a failure up to its verdict (§49.15)
            event = GROK_EVENTS[event]
        if harness == "antigravity":
            event = _antigravity_event(event, body.get("invocation_num"))
            if event is None:
                await _reply(send, 400, {"error": "bad_request"})
                return
        ev = canonical_event(event)
        allowed = {
            "cursor": ("SessionStart", "PostToolUse", "PostToolUseFailure", "Stop", "SessionEnd"),
            "devin": (
                "SessionStart",
                "UserPromptSubmit",
                "PostToolUse",
                "PermissionRequest",
                "Stop",
                "SessionEnd",
            ),
            "codex": ("PermissionRequest",),  # its one command hook: the report-only one (§49.9)
            "grok": tuple(dict.fromkeys(GROK_EVENTS.values())),
            "antigravity": ("SessionStart", "UserPromptSubmit", "PreInvocation", "PostToolUse", "Stop"),
        }[harness]
        if ev not in allowed:
            await _reply(send, 400, {"error": "bad_request"})
            return
        if ev == "PermissionRequest":
            # A report that the session's person has an approval prompt open (#472, §49.9). It reads the
            # session id and nothing else of the body (not the tool, its input or the rest of the hook's
            # payload, which the plugin's script doesn't send either), and the reply is always empty: the
            # hook's command discards it, and the server never writes a decision (§11).
            conn = self.tools.conn_for(row, harness, plugin=_plugin_raw(scope))
            await self.tools.state.agents.http_hook(
                conn, harness, ev, hook_params(ev, {"session_id": sid}, self.tools.state.clock.now())
            )
            await _reply(send, 200, {})
            return
        fields = {k: v for k, v in body.items() if k in HOOK_FIELDS}
        fields["session_id"] = sid
        if second_report(ev, fields):
            # the plugin's script reports no switchboard tool a second time either (#493); this is for a
            # project whose hooks were merged by hand, so a call is never reported twice
            await _reply(send, 200, {})
            return
        agents: Any = self.tools.state.agents
        conn = self.tools.conn_for(row, harness, plugin=_plugin_raw(scope))
        params = hook_params(event, fields, self.tools.state.clock.now())
        if aborted:
            params["aborted"] = True

        async def gone() -> None:
            # the hook's process went away while its Stop was held (Grok dropped it, Cursor quit): so does the
            # park, at once, so no message is handed to a request nobody reads (as the listener's route)
            while (await receive())["type"] != "http.disconnect":
                pass
            agents.run(self.tools.state.engine.close_conn_sinks(conn.id))

        watch = asyncio.create_task(gone())
        try:
            res = await agents.http_hook(conn, harness, ev, params)
        finally:
            watch.cancel()
        if res.get("ended") == "restarting":
            await _reply(
                send,
                503,
                {"error": "restarting", "message": RESTART_MESSAGE},
                (b"retry-after", str(RETRY_AFTER_S).encode()),
            )
            return
        reply = reply_for(harness, event, res.get("out")) or {}
        ended = res.get("ended")
        extra: tuple[tuple[bytes, bytes], ...] = ()
        if not reply and isinstance(ended, str):
            # A held Stop that brought nothing says whether its round ran out, by the listener's own rule (its
            # 408): Grok's hook parks again only then, never after a newer Stop or another hook of the
            # session ended the park early (§49.15). The body stays the hook table's.
            extra = ((b"x-switchboard-park", b"again" if ended in LISTEN_AGAIN else b"ended"),)
        await _reply(send, 200, reply, *extra)
        if reply:
            agents.hook_ack(conn, {"batch_id": res.get("batch_id"), "ack": res.get("ack")})


class OpenCodeStatus:
    """OpenCode V2's POST-only status reports (§49.12), under the agent token's device.

    Replies are always empty: neither tool context nor a permission decision. An approval hold
    survives every ordinary status report, until the plugin explicitly reports no pending request.
    """

    def __init__(self, auth: AgentAuth, tools: HttpTools) -> None:
        self.auth, self.tools = auth, tools

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await _reply(send, 405, {"error": "method"})
            return
        if _header(scope, b"origin") is not None:
            await _reply(send, 403, {"error": "forbidden"})
            return
        row = self.auth.token(scope)  # listener keys and web cookies never open this route
        if row is None:
            await _reply(send, 401, {"error": "unauthorized"})
            return
        raw = bytearray()
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            raw.extend(msg.get("body", b""))
            if len(raw) > 4096:
                await _reply(send, 413, {"error": "too_large"})
                return
            if not msg.get("more_body"):
                break
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if not isinstance(body, dict) or body.keys() - OPENCODE_STATUS_FIELDS:
            await _reply(send, 400, {"error": "bad_request"})
            return
        event, sid = body.get("event"), _id(body.get("session_id"))
        if isinstance(event, str) and event in OPENCODE_WAKE_EVENTS:
            # These are receipts for this exact listener offer, never generic status or model text.
            if (
                set(body) != {"event", "session_id", "batch_id", "ack"}
                or sid is None
                or type(body.get("batch_id")) is not int
                or not 0 < body["batch_id"] < 10**12
                or not isinstance(body.get("ack"), str)
                or not re.fullmatch(r"[0-9a-f]{32}", body["ack"])
            ):
                await _reply(send, 400, {"error": "bad_request"})
                return
            self.auth.touch(row)
            conn = self.tools.conn_for(row, "opencode", plugin=_plugin_raw(scope))
            self.tools.state.agents.http_continue(
                conn, sid, body["batch_id"], body["ack"], queued=event == "wake.queued"
            )
            await _reply(send, 200, {})
            return
        if (
            not isinstance(event, str)
            or event not in OPENCODE_STATUS_EVENTS
            or bool(body.keys() & {"batch_id", "ack"})
            or sid is None
            or any(k in body and _id(body[k]) is None for k in ("tool_name", "tool_use_id"))
            or ("tool_response" in body and not isinstance(body["tool_response"], str))
        ):
            await _reply(send, 400, {"error": "bad_request"})
            return
        fields = {k: body[k] for k in OPENCODE_STATUS_FIELDS if k in body}
        if "tool_response" in fields:
            # Only the batch tokens of switchboard's own successful call may be confirmed.
            own = fields.get("tool_name") in {f"switchboard_{name}" for name in TOOL_NAMES}
            tokens = TOKEN_RE.findall(fields["tool_response"])
            if not own or event != "tool.execute.after" or len(tokens) > MAX_TOKENS:
                await _reply(send, 400, {"error": "bad_request"})
                return
            if fields["tool_response"] != " ".join(f"yk:b{bid}.{mac}" for bid, mac in tokens):
                await _reply(send, 400, {"error": "bad_request"})
                return
        self.auth.touch(row)
        conn = self.tools.conn_for(row, "opencode", plugin=_plugin_raw(scope))
        agents = self.tools.state.agents
        p = agents.http_session(conn, sid)
        ev = OPENCODE_STATUS_EVENTS[event]
        if (
            p is not None
            and p.status == "waiting-approval"
            and event != "permission.cleared"
            and ev != "SessionEnd"
        ):
            await _reply(send, 200, {})
            return
        await agents.http_hook(conn, "opencode", ev, hook_params(ev, fields, self.tools.state.clock.now()))
        await _reply(send, 200, {})


class Listener:
    """``/mcp/listen`` (§49.4): Claude Code's Stop hook, a ``curl`` loop with ``asyncRewake``, posts
    here with nothing but its session id and waits, round after round. The answer is the message
    that wakes it (200, its text); 408 when a round ran out with nothing, so the listener waits
    again; or another refusal (409 and the rest), which ends the listener and wakes nothing. A later
    listener of the session, or any other hook of it, ends this one, and so does ``curl`` going away.
    A later round (``X-Switchboard-Again: 1``) is the same listener coming back after a proxy cut its
    wait, so it is refused (409) only when the session has moved on (``MOVED_ON``: a turn started, or
    the session ended) and waits in any other state. A refusal ends the listener for good, so a state
    that merely isn't "idle" must not cause one (#436). At startup, a session that was idle is offline
    until its listener returns. Each refusal is logged at warning level."""

    def __init__(self, auth: AgentAuth, tools: HttpTools) -> None:
        self.auth = auth
        self.tools = tools

    @staticmethod
    async def _ended(send: Send, agents: Any, conn: HttpConn, sid: str) -> bool:
        """410 with the line that tells a session it was ended by someone else (``http_ended``),
        as plain text the listener prints once; False when there is no such line."""
        try:
            why = agents.http_ended(conn, sid)
        except ServiceError:
            why = None
        if not why:
            return False
        body = why.encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 410,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
        return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await _reply(send, 405, {"error": "method", "message": "POST only"})
            return
        if _header(scope, b"origin") is not None:
            await _reply(send, 403, {"error": "forbidden", "message": "agents only: a browser can't listen"})
            return
        door = await self.auth.door(scope, send, "an agent token is needed")
        if door is None:
            return
        row = door.row
        harness = _header(scope, HARNESS_HEADER) or "claude"
        if harness not in ("claude", "opencode") or (harness == "opencode" and door.key is not None):
            await _reply(send, 400, {"error": "bad_request"})
            return
        sid = _id(_header(scope, SESSION_HEADER))
        if sid is None:
            await _reply(send, 400, {"error": "bad_request", "message": "X-Switchboard-Session is needed"})
            return
        if await self.auth.other_session(door, sid, send):
            return
        try:
            wait = float(_header(scope, WAIT_HEADER) or 900)
        except ValueError:
            wait = 900.0
        state = self.tools.state
        agents: Any = state.agents  # an HttpConn stands in for the socket's Conn
        conn = self.tools.conn_for(row, harness, plugin=_plugin_raw(scope))
        again = _header(scope, AGAIN_HEADER) == "1"
        # OpenCode has already reported idle. Even a first round must not turn a busy or
        # approval-blocked session idle when its state changed between that report and this POST.
        if harness == "opencode" or again:
            try:
                p = agents.http_session(conn, sid)
            except ServiceError:
                p = None
            if p is None:
                if await self._ended(send, agents, conn, sid):
                    log.warning("listener refused for session %s: it was ended by someone else (410)", sid)
                    return
                log.warning("listener refused for session %s: it is in no room (409)", sid)
                await _reply(send, 409, {"error": "not_idle", "message": "in no room: its next Stop listens"})
                return
            can_resume = harness == "opencode" or _header(scope, RESUME_IDLE_HEADER) == "1"
            retry = (
                _header(scope, AGAIN_HEADER) == "1"
                and (not p.idle_at_restart or can_resume)
                and state.engine.adapter(p).listener_retry(
                    p, any(c.participant_id == p.id for c in state.engine.continues.values())
                )
            )
            # held at a prompt that came while it was idle (#1150), it is still idle underneath: it listens on
            retry = retry or (again and p.status == "waiting-approval" and state.engine.holds_idle(p.id))
            if p.status in MOVED_ON and not retry:
                why = MOVED_ON[p.status]
                log.warning("listener refused for session %s: %s (status %s) (409)", sid, why, p.status)
                await _reply(
                    send,
                    409,
                    {"error": "not_idle", "status": p.status, "message": f"{why}: its next Stop listens"},
                )
                return

        async def gone() -> None:
            # curl went away (its session ended, or a turn began): so does the park
            while (await receive())["type"] != "http.disconnect":
                pass
            agents.run(state.engine.close_conn_sinks(conn.id))

        watch = asyncio.create_task(gone())
        try:
            params = {"sid": sid, "max_wait_s": min(max(wait, 0.0), WAIT_MAX_S), "t": state.clock.now()}
            if again:
                params["again"] = True  # the same listener's next round: it ends no turn (#1150)
            res = await agents.http_hook(conn, harness, "Stop", params)
        finally:
            watch.cancel()
        out = res.get("out")
        if res.get("ended") == "restarting":
            await _reply(
                send,
                503,
                {"error": "restarting", "message": RESTART_MESSAGE},
                (b"retry-after", str(RETRY_AFTER_S).encode()),
            )
            return
        text = out.get("text") if isinstance(out, dict) and out.get("kind") == "continue" else None
        if not isinstance(text, str) or not text:
            if res.get("ended") in LISTEN_AGAIN:
                await _reply(send, 408, {"error": "timeout", "message": "nothing yet: listen again"})
            elif not await self._ended(send, agents, conn, sid):
                await _reply(send, 409, {"error": "nothing", "message": "nothing to wake for"})
            return
        if harness != "opencode":
            agents.hook_ack(conn, {"batch_id": res.get("batch_id"), "ack": res.get("ack")})
        body = text.encode("utf-8")
        headers = [
            (b"content-type", b"text/plain; charset=utf-8"),
            (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"),
        ]
        if harness == "opencode":
            # Headers are not queue admission. Only the plugin's matching receipt can settle it.
            headers += [
                (b"x-switchboard-batch", str(res["batch_id"]).encode()),
                (b"x-switchboard-ack", res["ack"].encode()),
            ]
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": headers,
            }
        )
        await send({"type": "http.response.body", "body": body})


class HideHook(Middleware):
    """The hook tool is for hooks, so ``tools/list`` leaves it out: the model never sees it."""

    async def on_list_tools(self, context: Any, call_next: Any) -> Any:
        return [t for t in await call_next(context) if t.name != HOOK_TOOL]


def refusal(message: str) -> ToolResult:
    """The input check's refusal, shaped like a tool's own reply: the text, and the same text as
    ``structuredContent`` ``{"result": ...}``, because every tool advertises an ``outputSchema`` and
    Cursor replaces a reply without it by a generic schema error, hiding ``message`` (#533)."""
    text = err(message, "bad_request")
    return ToolResult(content=[TextContent(text=text)], structured_content={"result": text})


SCREEN_NAME_PROPERTY = {
    "type": "string",
    "description": (
        "Your name as you joined: the cloud agent you are. Send it on every call, because your connection"
        " may not keep it. Optional only if you are this token's only agent."
    ),
}


class InputIdentity(Middleware):
    """Remove injected arguments before tool validation; accept only a matching hook report."""

    def __init__(self, tools: HttpTools) -> None:
        self.tools = tools

    @staticmethod
    def _scope() -> Scope:
        try:
            return dict(get_http_request().scope)
        except RuntimeError:  # not over HTTP at all
            return {}

    @staticmethod
    def _cloud() -> bool:
        """This request carries a cloud agent's token (§49.16): it is no Cursor or Devin, whatever it says."""
        try:
            token = get_http_request().scope.get("state", {}).get("agent_token")
        except RuntimeError:
            return False
        return isinstance(token, AgentTokenRow) and token.is_cloud

    @staticmethod
    def _with_screen_name(tool: Any) -> Any:
        """``tool`` with an optional ``screen_name`` in its input schema (a cloud token's listing only)."""
        schema = dict(tool.parameters)
        schema["properties"] = {**schema.get("properties", {}), "screen_name": SCREEN_NAME_PROPERTY}
        return tool.model_copy(update={"parameters": schema})

    async def on_list_tools(self, context: Any, call_next: Any) -> Any:
        listed = await call_next(context)
        if self._cloud():
            # a cloud agent has no wait() (§49.16, #1061): it isn't offered. Every other tool but join takes
            # the agent's name (#1068): a connector may keep no MCP session, so each call says which agent
            # it is.
            return [
                t if t.name == "join" else self._with_screen_name(t)
                for t in listed
                if not t.name.startswith("switchboard_") and t.name != "wait"
            ]
        if _input_harness(self._scope(), client_info(context.fastmcp_context)) == "cursor":
            # Cursor itself only: its build of Grok gets the plain names, as any other client (§49.15)
            return [t for t in listed if t.name.startswith("switchboard_")]
        return [
            t
            for t in listed
            if not t.name.startswith("switchboard_") and t.name not in cloud_agents.CLOUD_ONLY
        ]

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        ctx = context.fastmcp_context
        info = client_info(ctx)
        if context.message.name in cloud_agents.CLOUD_ONLY and not self._cloud():
            return refusal(cloud_agents.CLOUD_ONLY[context.message.name])
        if context.message.name == "wait" and self._cloud():
            return refusal(cloud_agents.NO_WAIT)
        if self._cloud() and context.message.name != "join":
            # a cloud call names its own agent (#1068): the argument is taken out before validation and read
            # by ``prime`` as a claim to be checked against the token's agents, as ``join`` checks a name
            args = dict(context.message.arguments or {})
            if "screen_name" in args:
                raw = args.pop("screen_name")
                said = (
                    raw[: cloud_agents.SCREEN_NAME_MAX].strip().lower().lstrip("@")
                    if isinstance(raw, str)
                    else ""
                )
                marker = self.tools.cloud_screen_name.set(said)
                try:
                    return await call_next(
                        context.copy(message=context.message.model_copy(update={"arguments": args}))
                    )
                finally:
                    self.tools.cloud_screen_name.reset(marker)
        scope = self._scope()
        harness = _input_harness(scope, info)
        if harness is None and harness_of(info.get("name", "")) == "grok" and not self._cloud():
            # Standalone Grok started where Cursor's variables are set: the plugin's hook took it for Cursor's
            # build and added its two arguments (#1297). Its header names the session, so they are dropped
            # unread, before the tool's schema would refuse them.
            args = context.message.arguments or {}
            kept = {k: v for k, v in args.items() if k not in (INPUT_SESSION, INPUT_USE)}
            return await call_next(
                context.copy(message=context.message.model_copy(update={"arguments": kept}))
            )
        if context.message.name == HOOK_TOOL or harness is None or self._cloud():
            return await call_next(context)
        old_grok = harness == "cursor" and _header(scope, SESSION_HEADER) is not None
        hint = GROK_OLD_PLUGIN if old_grok else ""
        if harness == "cursor" and not context.message.name.startswith("switchboard_"):
            return refusal("use the Cursor switchboard tools" + hint)
        args = context.message.arguments or {}
        sid, use = _id(args.get(INPUT_SESSION)), _id(args.get(INPUT_USE))
        token = scope.get("state", {}).get("agent_token")
        if (
            not isinstance(token, AgentTokenRow)
            or sid is None
            or use is None
            or not self.tools.input_uses.take(token.id, harness, sid, use, context.message.name)
        ):
            return refusal(GROK_NO_REPORT if harness == "grok" else NO_SESSION_HOOK + hint)
        clean = {k: v for k, v in args.items() if k not in (INPUT_SESSION, INPUT_USE)}
        marker = self.tools.input_session.set(sid)
        try:
            return await call_next(
                context.copy(message=context.message.model_copy(update={"arguments": clean}))
            )
        finally:
            self.tools.input_session.reset(marker)


def install(app: "FastAPI", state: "BrokerState") -> Any:
    """Serve the tools at ``PATH`` behind ``AgentAuth``, with the hidden hook tool. Returns the
    MCP app, whose lifespan runs its session manager: the broker's own lifespan enters it."""
    tools = HttpTools(state)
    server = build_server(tools)

    @server.tool(annotations=RW)
    async def share(
        room: str,
        name: str,
        content: str,
        ctx: Context,
        text: str = "",
        reply_to: int = 0,
        since: int = -1,
        key: str = "",
    ) -> str:
        """Post a text file (up to 256 KB of UTF-8) with an optional note, without running curl."""
        return await post_message(tools, ctx, room, text, reply_to, since, key, attachment=(name, content))

    @server.tool(annotations=RO)
    async def open_file(
        room: str,
        file: str,
        ctx: Context,
        # Advertise an integer but let the broker refuse a string or bool before it can be coerced.
        start: Annotated[Any, WithJsonSchema({"type": "integer", "minimum": 0})] = 0,
    ) -> Any:
        """Open text or a picture by id or switchboard:file/<id>. Continue with start=next_start."""
        await tools.prime(ctx)
        tid = tools.thread_id(ctx)
        got = await tools.find_cred(room, tid)
        if isinstance(got, str):
            return got
        _, cred = got
        res = await tools.call("agent.open_file", {**tools.base(cred, tid), "file": file, "start": start})
        if "image" in res:
            return ToolResult(
                content=[
                    TextContent(text=res["text"]),
                    ImageContent(type="image", data=res["image"], mime_type=res["mime_type"]),
                ]
            )
        return dumps(res)

    @server.tool(name=HOOK_TOOL, annotations=ToolAnnotations(read_only_hint=False, open_world_hint=False))
    async def hook(
        ctx: Context,
        event: Any = "",
        session_id: Any = "",
        tool_use_id: Any = "",
        tool_name: Any = "",
        turn_id: Any = "",
        prompt_id: Any = "",
        permission_mode: Any = "",
        model: Any = "",
        source: Any = "",
        reason: Any = "",
        stop_hook_active: Any = "",
        tool_response: Any = None,  # None: the hook sent none (see ``second_report``)
        wait_s: Any = "",
        agent_id: Any = "",  # Claude Code: set only in a subagent's hooks (#446)
        notification_type: Any = "",  # Claude Code's Notification hook: ``permission_prompt`` (§7.4)
    ) -> str:
        """For switchboard's hooks, not for the model."""
        await tools.prime(ctx)
        given = locals()
        return await tools.on_hook({k: given[k] for k in HOOK_FIELDS})

    server.add_middleware(HideHook())
    server.add_middleware(InputIdentity(tools))
    mcp_app = server.http_app(path=PATH)
    inner = next(r.endpoint for r in mcp_app.routes if isinstance(r, Route) and r.path == PATH)
    auth = AgentAuth(inner, state, tools)
    tools.session_auth = auth
    state.agent_auth = auth
    app.router.routes.append(Route(PATH, endpoint=auth))
    app.router.routes.append(Route(LISTEN_PATH, endpoint=Listener(auth, tools)))
    app.router.routes.append(Route(SESSION_PATH, endpoint=SessionHook(auth, tools)))
    command_hook = CommandHook(auth, tools)
    app.router.routes.append(Route(PRETOOL_PATH, endpoint=command_hook))
    app.router.routes.append(Route(EVENT_PATH, endpoint=command_hook))
    app.router.routes.append(Route(STATUS_PATH, endpoint=OpenCodeStatus(auth, tools)))
    return mcp_app
