"""``switchboard report`` (DESIGN.md §12.5, §12.6): what happened in a room, from the database.

Built only from ``messages``, ``batches``, ``deliveries``, ``events``,
``memberships``, ``participants`` and ``rooms``, read through a read-only
SQLite connection (the broker may be running or stopped):

- **per-message latency**, send (``messages.ts``, broker clock) to the
  recipient, for the first batch that reached each recipient, labelled per path
  (§12.5): *first hook* (a Stop hook's message: a Claude Code listener's, a Codex or
  Cursor hold's, or a Devin Stop block), *turn start* (only in a database from before
  0.38.0: Claude's inbox, Codex's ``turn/start`` and ``codex queue``), *in context* and
  *first action* (a Devin ``wait()`` answer), *in context* (mid-task paths) and
  *pulled* (``read()``/``say()`` answers); p50 and p95 with
  ``statistics.quantiles(n=100, method="inclusive")`` (n=1 shows the value,
  n=0 "n/a"), always with n, split by harness, tier, path and reason
  (human, mention, chatter; chatter includes the 3 s quiet period);
- per agent: turns (``turn_start`` events), wakes and continuations, posts vs
  passes, rate-limited says, what was still undelivered at the end, the model
  its hooks reported;
- **characters by path** (§12.6, issue #275): what ``join``, ``wake``, mid-task
  context, ``read()``/``say()``, a ``wait()`` answer and a ``/catchup`` request
  cost each agent to read, in characters and an estimated token count
  (characters ÷ 4), from the ``chars`` each batch's ``offer`` event carries (the
  length of the text the engine rendered) plus a ``join_chars`` event and the
  catch-up request's own message length -- no text is recorded to measure this;
- per agent, a turn spent for nothing: of the confirmed wakes, how many carried
  nothing addressed to the agent (chatter alone, "unaddressed"), and the wakes
  it answered with a ``pass()`` and nothing posted ("passes after wake"), both
  from ``batches``, ``deliveries`` and ``events`` alone;
- rules that fired: loop guard, budget, rate limit, watchdog, re-deliver,
  expiries by reason, pauses, holds (``/hold`` and approval prompts), Devin
  re-arms, parked spells ("needs a poke"), Cursor parks;
- stalls: an approval prompt open longer than 60 s.

The window runs from the room's creation (or ``--since``/``--last``) to the
room's last activity, so a report made later reads the same; a participant's
own events (turns, approval prompts) count only inside it and while that
participant was a member of the room.

The output holds no message text, no session keys or pids, and no absolute
paths or email addresses (free-form strings pass through ``_safe``).
"""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from switchboard.store import Store

STALL_S = 60.0

# what "reached the recipient" means per path (§12.5)
WAKE_TURN_PATHS = ("inbox", "turn_start", "queue")
CONTINUE_PATHS = ("stop_followup", "stop_block")
MID_TASK_PATHS = ("steer", "hook_ctx", "hook_ups")
PULL_PATHS = ("read", "say")
# The tier a path implied before releases recorded it per session: only the local path wrote these.
PATH_TIER = {
    "turn_start": "codex:daemon",
    "steer": "codex:daemon",
    "queue": "codex:queue",
}
# A Stop hook's follow-up and Devin's Stop block are sessions over HTTPS now (§49.4), each with the
# tier it joined with; these name the tier of a batch from before that was recorded.
STOP_PATH_TIER = {"stop_followup": "cursor:stop-park", "stop_block": "devin:wait-loop"}
LINK_EVIDENCE, LINK_TIER = "link:turn/start", "codex:link"
PRIO_REASON = {2: "human", 1: "mention", 0: "chatter"}
LABEL_ORDER = ("turn start", "first hook", "first action", "in context", "pulled")
REASON_ORDER = ("human", "mention", "chatter")

# characters by path (§12.6, issue #275: token-budget measurement cut 5 of #141's spike).
# "join" (the join() answer, every call) and "catchup" (a /catchup request, counted on its
# agent) aren't batches; everything else is a rendered batch: a wait() answer by its path,
# a wake or mid-task context by its kind, a read()/say() answer by ``PULL_PATHS`` (the same
# grouping as the latency tables' "pulled").
CHAR_PATH_ORDER = ("join", "wake", "mid_task", "read", "wait", "catchup")
CHAR_PATH_LABEL = {
    "join": "join",
    "wake": "wake",
    "mid_task": "mid-task context",
    "read": "read",
    "wait": "wait answers",
    "catchup": "catch-up",
}
CHARS_PER_TOKEN = 4.0  # the spike's estimate: characters ÷ 4

_PATH_RE = re.compile(r"(?:~|/(?:Users|home|private|tmp|var|opt|Volumes|root))/[^\s\"',;)]*")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_LAST_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhd])$")


class ReportError(Exception):
    """A report that can't be built (no database, no such room, a bad window)."""


def _safe(v: Any) -> Any:
    """Free-form strings from the database, scrubbed of paths and email addresses, and
    of control characters (``envelope.clean``: a model name a hook reported can't carry
    terminal escapes into the printed report, coloured or not)."""
    if not isinstance(v, str):
        return v
    from switchboard.envelope import clean

    return _EMAIL_RE.sub("<email>", _PATH_RE.sub("<path>", clean(v)))


def pctl(xs: list[float], q: int) -> float | None:
    """The q-th percentile (§12.6): None for no samples, the value itself for one."""
    if not xs:
        return None
    if len(xs) == 1:
        return xs[0]
    return statistics.quantiles(xs, n=100, method="inclusive")[q - 1]


def fmt_s(v: float | None) -> str:
    if v is None:
        return "n/a"
    if abs(v) < 1.0:
        return f"{v * 1000:.0f} ms"
    if abs(v) < 120.0:
        return f"{v:.2f} s"
    return f"{v / 60:.1f} min"


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_window(since: str | None, last: str | None, now: float) -> float | None:
    """``--since ISO`` (naive = local time) or ``--last 2h`` (s, m, h, d) as a timestamp."""
    if since and last:
        raise ReportError("give --since or --last, not both")
    if last:
        m = _LAST_RE.match(last.strip())
        if not m:
            raise ReportError("--last takes a number and a unit, e.g. 90m or 2h")
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
        return now - float(m.group(1)) * mult
    if since:
        try:
            dt = datetime.fromisoformat(since.strip().replace("Z", "+00:00"))
        except ValueError:
            raise ReportError("--since takes an ISO time, e.g. 2026-09-25T14:00") from None
        return dt.timestamp()
    return None


def open_ro(db_path: str | Path) -> sqlite3.Connection:
    """A connection that only reads and never creates the database: see
    ``db.connect_query_only`` for why it isn't ``mode=ro``."""
    from switchboard import db

    p = Path(db_path)
    if not p.is_file():
        raise ReportError("no switchboard database in that home (has the broker ever run there?)")
    try:
        return db.connect_query_only(p)
    except sqlite3.Error as e:
        raise ReportError(f"can't read the switchboard database: {e}") from None


# ---------------------------------------------------------------- the model
@dataclass
class Member:
    membership_id: int
    participant_id: int
    name: str
    harness: str
    tier: str | None
    tier_note: str | None
    status: str
    approval_mode: str
    joined_at: float
    left_at: float | None
    left_reason: str | None
    host: str = ""  # '' for the broker's machine; a remote's name (schema v2)


def _data(raw: Any) -> dict[str, Any]:
    try:
        d = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _tier_timeline(store: Store, pids: list[int]) -> dict[int, list[tuple[float, str]]]:
    """Per participant, (time, tier) from its join and tier events."""
    out: dict[int, list[tuple[float, str]]] = defaultdict(list)
    for r in store.report_tier_events(pids):
        tier = _data(r["data"]).get("tier")
        if isinstance(tier, str) and tier:
            out[r["participant_id"]].append((r["ts"], tier))
    return out


def _tier_at(timeline: list[tuple[float, str]], t: float, fallback: str | None) -> str:
    cur = None
    for ts, tier in timeline:
        if ts <= t:
            cur = tier
        else:
            break
    return cur or fallback or "-"


def _metrics(path: str, kind: str, b: sqlite3.Row, ts: float) -> list[tuple[str, float, bool]]:
    """(label, seconds, main) for one message in its first confirmed batch (§12.5).

    ``main`` marks the sample's main measure (the "By reason" table): per sample,
    not per path, since a ``wait()`` answer has a first action only when a
    PreToolUse followed it (Devin), and an ``inbox`` frame starts a turn only when
    it woke the session (mid-task, in a bypass session, it is in context)."""
    out: list[tuple[str, float, bool]] = []
    if path in WAKE_TURN_PATHS and kind == "wake":
        if b["turn_start_at"] is not None:
            out.append(("turn start", b["turn_start_at"] - ts, True))
    elif path in CONTINUE_PATHS:
        if b["turn_start_at"] is not None:
            out.append(("first hook", b["turn_start_at"] - ts, True))
    elif path == "wait":
        act = b["first_action_at"]
        t_ctx = b["turn_start_at"] if b["turn_start_at"] is not None else b["confirmed_at"]
        if t_ctx is not None:
            out.append(("in context", t_ctx - ts, act is None))
        if act is not None:
            out.append(("first action", act - ts, True))
    elif path in MID_TASK_PATHS or path == "inbox":  # inbox while busy: a bypass session mid-task
        if b["confirmed_at"] is not None:
            out.append(("in context", b["confirmed_at"] - ts, True))
    elif path in PULL_PATHS:
        if b["confirmed_at"] is not None:
            out.append(("pulled", b["confirmed_at"] - ts, True))
    return out


def _stats(xs: list[float]) -> dict[str, Any]:
    return {
        "n": len(xs),
        "p50_ms": None if not xs else round(pctl(xs, 50) * 1000, 1),  # type: ignore[operator]
        "p95_ms": None if not xs else round(pctl(xs, 95) * 1000, 1),  # type: ignore[operator]
        "max_ms": None if not xs else round(max(xs) * 1000, 1),
    }


def _char_path(b: sqlite3.Row) -> str | None:
    """Which characters-by-path bucket a batch falls in (§12.6): a ``wait()`` answer by its
    path first (a wake that a ``wait()`` returned, a Devin agent's usual, is a ``wait`` batch
    of kind ``wake``), then a wake or mid-task context by its kind, then a ``read()``/``say()``
    answer. ``None`` for a batch this report doesn't bucket."""
    if b["path"] == "wait":
        return "wait"
    if b["kind"] == "wake":
        return "wake"
    if b["kind"] == "priority":
        return "mid_task"
    if b["path"] in PULL_PATHS:
        return "read"
    return None


def _chars_stats(xs: list[int]) -> dict[str, Any]:
    total = sum(xs)
    return {"n": len(xs), "chars": total, "tokens_est": round(total / CHARS_PER_TOKEN)}


def _chars_by_path(chars: dict[str, list[int]]) -> dict[str, Any]:
    """``{path: {n, chars, tokens_est}}``, only the paths that happened, in ``CHAR_PATH_ORDER``."""
    return {path: _chars_stats(chars[path]) for path in CHAR_PATH_ORDER if chars.get(path)}


def _passes_after_wake(
    batches: Sequence[sqlite3.Row], msgs: dict[int, sqlite3.Row], room_ev: Sequence[sqlite3.Row]
) -> Counter[int]:
    """Per membership, the wakes the agent answered with a ``pass()`` and nothing posted
    (issue #275): a turn spent for nothing. Walks each membership's confirmed wakes (when they
    reached it), chat posts and passes in time order. A wake is open until the agent posts or
    passes; the first pass while one is open counts once (a second ``pass()`` in the same turn
    is not a second wasted turn), and a post closes it uncounted. Ties break
    wake-before-post-before-pass, so a pass timestamped with the wake that caused it still counts."""
    ORDER = {"wake": 0, "post": 1, "pass": 2}
    evs: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for b in batches:
        if b["kind"] == "wake" and b["state"] == "confirmed" and b["confirmed_at"] is not None:
            evs[b["membership_id"]].append((b["confirmed_at"], ORDER["wake"]))
    for msg in msgs.values():
        mid_ = msg["sender_membership_id"]
        if msg["sender_kind"] == "agent" and msg["kind"] == "chat" and mid_ is not None:
            evs[mid_].append((msg["ts"], ORDER["post"]))
    for e in room_ev:
        if e["kind"] == "pass" and e["membership_id"] is not None:
            evs[e["membership_id"]].append((e["ts"], ORDER["pass"]))
    out: Counter[int] = Counter()
    for mid_, pts in evs.items():
        pending = False
        for _, kind in sorted(pts):
            if kind == ORDER["wake"]:
                pending = True
            elif kind == ORDER["post"]:
                pending = False
            elif pending:  # kind == ORDER["pass"]: the wake is spent
                out[mid_] += 1
                pending = False
    return out


def build(
    con: sqlite3.Connection | Store,
    room_name: str,
    *,
    since: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """The report for ``room_name`` as a JSON-able dict (``render_markdown`` prints it). ``con`` is SQLite's
    query-only connection (``open_ro``), or a store already open on either engine (a Postgres one, §4.4)."""
    from switchboard.models import InvalidName, display_room, room_ref, split_closed
    from switchboard.store import Ambiguous, NotFound, Store

    store = con if isinstance(con, Store) else Store(con)
    now = time.time() if now is None else now
    # a closed room's full name, else an open room of that name, else the one closed room
    # that had it (DESIGN.md §28.5); SELECTs only, on the query-only connection
    try:
        room = store.resolve_room(room_name)
    except InvalidName as e:
        raise ReportError(str(e)) from None
    except Ambiguous as e:
        raise ReportError(f"{e}; give the full name of the one to report on") from None
    except NotFound:
        raise ReportError(f"no room {room_ref(room_name)}") from None
    rid = room.id
    start = max(since, room.created_at) if since is not None else room.created_at

    # members of the room (a participant may have left and joined again: one row per membership)
    members = [
        Member(
            membership_id=r["mid"],
            participant_id=r["pid"],
            name=r["screen_name"],
            harness=r["harness"],
            tier=r["tier"],
            tier_note=r["tier_note"],
            status=r["status"],
            approval_mode=r["approval_mode"],
            joined_at=r["joined_at"],
            left_at=r["left_at"],
            left_reason=r["left_reason"],
            host=r["host"] or "",
        )
        for r in store.report_members(rid, start)
    ]
    by_mid = {m.membership_id: m for m in members}
    pids = sorted({m.participant_id for m in members})
    tiers = _tier_timeline(store, pids)

    msgs = {r["id"]: r for r in store.report_messages(rid, start)}
    prio = {(r["membership_id"], r["message_id"]): r["prio"] for r in store.report_delivery_priorities(rid)}

    # message ids per batch, from the offer events (M7); older databases: the deliveries' last batch.
    # The same events carry the length of the text each batch handed over (``chars``, #275); an
    # offer from before that has none, and counts for nothing in the characters measure.
    offer_ids: dict[int, list[int]] = {}
    offer_chars: dict[int, int] = {}
    for r in store.report_offer_events(rid, start):
        d = _data(r["data"])
        if isinstance(d.get("batch_id"), int) and isinstance(d.get("ids"), list):
            offer_ids[d["batch_id"]] = [i for i in d["ids"] if isinstance(i, int)]
        if isinstance(d.get("batch_id"), int) and type(d.get("chars")) is int:
            offer_chars[d["batch_id"]] = d["chars"]
    last_batch: dict[int, list[int]] = defaultdict(list)
    for r in store.report_delivery_batches(rid):
        last_batch[r["batch_id"]].append(r["message_id"])

    batches = store.report_batches(rid, start)

    # ---- events: the room's and its members' own, from the beginning (a pause or hold that
    # began before the window still holds); everything else is about other rooms
    room_all = store.report_room_events(rid)
    part_all = store.report_participant_events(pids)
    room_ev = [e for e in room_all if e["ts"] >= start]

    # ---- characters by path (§12.6, issue #275): join, catch-up and each batch kind/path, in
    # characters and an estimated token count (characters ÷ 4), per agent. A batch's length is
    # its offer event's ``chars``. Join and catch-up aren't batches: join's own ``join_chars``
    # event carries its length, and a catch-up request is an ordinary human message, so its
    # length comes from the message it posted.
    chars: dict[int, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for b in batches:
        cpath = _char_path(b)
        if cpath is not None and b["id"] in offer_chars:
            chars[b["membership_id"]][cpath].append(offer_chars[b["id"]])
    for cev in room_ev:
        if cev["kind"] == "join_chars" and cev["membership_id"] is not None:
            c = _data(cev["data"]).get("chars")
            if type(c) is int:
                chars[cev["membership_id"]]["join"].append(c)
        elif cev["kind"] == "catchup":
            d = _data(cev["data"])
            agent_mid = d.get("agent")
            msg = msgs.get(d.get("message_id")) if isinstance(d.get("message_id"), int) else None
            if msg is not None and isinstance(agent_mid, int):
                chars[agent_mid]["catchup"].append(msg["chars"])

    # ---- wakes not addressed to the agent (issue #275): every item in the wake was chatter --
    # no @mention, nothing from the human -- so it cost a turn for nothing the agent was asked
    # to do. ``prio`` already carries (human, mention, chatter) per recipient (§8.1).
    wake_total: Counter[int] = Counter()
    wake_addressed: Counter[int] = Counter()
    for b in batches:
        if b["kind"] != "wake" or b["state"] != "confirmed":
            continue
        ids = offer_ids.get(b["id"]) or last_batch.get(b["id"], [])
        wake_total[b["membership_id"]] += 1
        if any(prio.get((b["membership_id"], mid_), 0) >= 1 for mid_ in ids):
            wake_addressed[b["membership_id"]] += 1

    # ---- wakes answered with a pass() and nothing posted (issue #275): a turn spent for
    # nothing
    passes_after_wake = _passes_after_wake(batches, msgs, room_ev)

    # the window ends at the room's last activity (its messages, its events, the batches that
    # reached its members), so a report made later reads the same
    batch_times = [
        b[c]
        for b in batches
        for c in ("confirmed_at", "turn_start_at", "first_action_at")
        if b[c] is not None
    ]
    end = max([start] + [r["ts"] for r in msgs.values()] + [e["ts"] for e in room_ev] + batch_times)
    # a participant's own events (turns, approval prompts, Cursor parks) count only inside the
    # window and while it was a member of this room: not its work elsewhere or afterwards
    spans_in_room: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for m in members:
        spans_in_room[m.participant_id].append(
            (m.joined_at, m.left_at if m.left_at is not None else float("inf"))
        )

    def in_room(pid: int | None, ts: float) -> bool:
        return (
            pid is not None
            and start <= ts <= end
            and any(a <= ts <= b for a, b in spans_in_room.get(pid, []))
        )

    part_ev = [e for e in part_all if in_room(e["participant_id"], e["ts"])]
    pauses = _room_pauses(room_all, now)
    holds = _member_holds(room_all, now)
    approvals = _approval_intervals([e for e in part_all if e["kind"] == "status"], now)

    def held(mem: Member, path: str, t0: float, t1: float) -> bool:
        """Was delivery of a message sent at t0 and reached at t1 held by a room pause, a /hold on
        this member or an approval prompt open in its session? (Its latency then includes the hold.)
        A pull (``read()``/``say()``) is never held: the agent asked for it, pause or not."""
        if path in PULL_PATHS:
            return False
        spans = pauses + holds.get(mem.membership_id, []) + approvals.get(mem.participant_id, [])
        return any(a < t1 and b > t0 for a, b in spans)

    # ---- per-message latency: the first confirmed batch that carried each message to each member
    seen: set[tuple[int, int]] = set()
    samples: dict[tuple[str, str, str, str, str], list[float]] = defaultdict(list)
    main_samples: dict[tuple[str, str, str, str, str], list[float]] = defaultdict(list)
    held_samples: dict[tuple[str, str, str, str, str], list[float]] = defaultdict(list)
    first_by_path: Counter[str] = Counter()
    for b in sorted(
        (b for b in batches if b["state"] == "confirmed"), key=lambda b: (b["confirmed_at"], b["id"])
    ):
        mem = by_mid.get(b["membership_id"])
        if mem is None:
            continue
        ids = offer_ids.get(b["id"]) or last_batch.get(b["id"], [])
        # a remote Codex wake (issue #63) has the local turn/start's path but its own evidence
        tier = (LINK_TIER if b["evidence"] == LINK_EVIDENCE else PATH_TIER.get(b["path"])) or (
            "claude:inbox"
            if b["path"] == "inbox"
            else _tier_at(tiers.get(mem.participant_id, []), b["created_at"], mem.tier)
        )
        if b["path"] in STOP_PATH_TIER and tier in ("-", "mcp-only"):
            tier = STOP_PATH_TIER[b["path"]]
        for mid_ in ids:
            key = (mem.membership_id, mid_)
            msg = msgs.get(mid_)
            if key in seen or msg is None:
                continue
            seen.add(key)
            reason = PRIO_REASON.get(prio.get(key, 0), "chatter")
            first_by_path[b["path"]] += 1
            for label, secs, main in _metrics(b["path"], b["kind"], b, msg["ts"]):
                key5 = (mem.harness, tier, b["path"], reason, label)
                if held(mem, b["path"], msg["ts"], msg["ts"] + secs):
                    held_samples[key5].append(max(0.0, secs))
                    continue
                samples[key5].append(max(0.0, secs))
                if main:
                    main_samples[key5].append(max(0.0, secs))

    order = {lab: i for i, lab in enumerate(LABEL_ORDER)}
    rord = {r: i for i, r in enumerate(REASON_ORDER)}

    def rollup(field: str, pick: Any, main_only: bool) -> list[dict[str, Any]]:
        agg: dict[tuple[str, str], list[float]] = defaultdict(list)
        for (h, tier, _path, reason, label), xs in (main_samples if main_only else samples).items():
            agg[(pick(h, tier, reason), label)] += xs
        out = [{field: k, "label": lab, **_stats(xs)} for (k, lab), xs in agg.items()]
        out.sort(
            key=lambda r: (rord.get(r[field], 9) if field == "reason" else r[field], order.get(r["label"], 9))
        )
        return out

    def flat(src: dict[tuple[str, str, str, str, str], list[float]]) -> list[dict[str, Any]]:
        out = [
            {"harness": h, "tier": tier, "path": path, "reason": reason, "label": label, **_stats(xs)}
            for (h, tier, path, reason, label), xs in src.items()
        ]
        out.sort(
            key=lambda r: (
                r["harness"],
                r["tier"],
                r["path"],
                rord.get(r["reason"], 9),
                order.get(r["label"], 9),
            )
        )
        return out

    detail = flat(samples)
    held_detail = flat(held_samples)
    by_harness = rollup("harness", lambda h, t, rs: h, False)
    by_tier = rollup("tier", lambda h, t, rs: t, False)
    by_reason = rollup("reason", lambda h, t, rs: rs, True)

    # ---- per member
    posts = Counter(
        r["sender_membership_id"]
        for r in msgs.values()
        if r["sender_kind"] == "agent" and r["kind"] == "chat"
    )
    passes = Counter(e["membership_id"] for e in room_ev if e["kind"] == "pass")
    rate_limited = Counter(e["membership_id"] for e in room_ev if e["kind"] == "rate_limited")
    says_held = Counter(e["membership_id"] for e in room_ev if e["kind"] == "reply_taken")
    rearms = Counter(e["membership_id"] for e in room_ev if e["kind"] == "rearm")
    turns = Counter(e["participant_id"] for e in part_ev if e["kind"] == "turn_start")
    # the last model each session reported by the end of the window (one reported before the
    # window, e.g. at its join, still names it); scrubbed like any free-form string
    models: dict[int, str] = {}
    for event in part_all:
        if event["kind"] == "model" and event["ts"] <= end:
            mdl = _data(event["data"]).get("model")
            if isinstance(mdl, str):
                models[event["participant_id"]] = _safe(mdl)
    parked = _parked_spells(
        [event for event in room_all if event["kind"] in ("parked", "unparked")], start, end
    )
    open_d: defaultdict[int, Counter[str]] = defaultdict(Counter)
    for r in store.report_open_deliveries(rid):
        k = "offered" if r["state"] == "offered" else ("stubs" if r["notified_at"] is not None else "pending")
        open_d[r["membership_id"]][k] += 1

    agents = []
    for m in members:
        mb = [b for b in batches if b["membership_id"] == m.membership_id]
        wakes = [b for b in mb if b["kind"] == "wake"]
        agents.append(
            {
                "name": m.name,
                "host": _safe(m.host) or "",
                "harness": m.harness,
                # the tier when the window ended (a teardown afterwards may have changed the row)
                "tier": _safe(_tier_at(tiers.get(m.participant_id, []), end, m.tier)),
                "tier_note": _safe(m.tier_note)
                if _tier_at(tiers.get(m.participant_id, []), end, m.tier) == m.tier
                else None,
                "model": models.get(m.participant_id),
                "approval_mode": m.approval_mode,
                "status_now": m.status if m.left_at is None else f"left ({_safe(m.left_reason) or '?'})",
                "turns": turns.get(m.participant_id, 0),
                "wakes": {
                    "offered": len(wakes),
                    "confirmed": sum(1 for b in wakes if b["state"] == "confirmed"),
                    "expired": sum(1 for b in wakes if b["state"] == "expired"),
                    "cancelled": sum(1 for b in wakes if b["state"] == "cancelled"),
                    "budget_counted": sum(1 for b in wakes if b["budget_counted"])
                    + rearms.get(m.membership_id, 0),
                    "by_kind": dict(sorted(Counter(b["wake_kind"] or "-" for b in wakes).items())),
                    "reminders": sum(1 for b in wakes if b["wake_reason"] == "reminder"),
                    # of the confirmed wakes, how many carried nothing addressed to this agent
                    # (no @mention, nothing from the human): issue #275
                    "unaddressed": wake_total.get(m.membership_id, 0)
                    - wake_addressed.get(m.membership_id, 0),
                },
                "continuations": sum(1 for b in mb if b["path"] in CONTINUE_PATHS)
                + rearms.get(m.membership_id, 0),
                "rearms": rearms.get(m.membership_id, 0),
                "mid_task": sum(1 for b in mb if b["kind"] == "priority"),
                "pulls": sum(1 for b in mb if b["kind"] == "pull"),
                "posts": posts.get(m.membership_id, 0),
                "passes": passes.get(m.membership_id, 0),
                # wakes the agent answered with a pass() and nothing posted: a turn spent for
                # nothing (issue #275)
                "passes_after_wake": passes_after_wake.get(m.membership_id, 0),
                "rate_limited": rate_limited.get(m.membership_id, 0),
                # says not posted because another agent had already answered the person (§8.8)
                "says_held": says_held.get(m.membership_id, 0),
                "chars": _chars_by_path(chars.get(m.membership_id, {})),
                "parked": {
                    "spells": len(parked.get(m.membership_id, [])),
                    "seconds": round(sum(x for x, _ in parked.get(m.membership_id, [])), 1),
                    "reasons": dict(sorted(Counter(r for _, r in parked.get(m.membership_id, [])).items())),
                },
                "undelivered_at_end": dict(open_d.get(m.membership_id, {})),
            }
        )

    # ---- rules that fired
    kinds = Counter(e["kind"] for e in room_ev)
    esc = Counter(str(_data(e["data"]).get("why", "?")) for e in room_ev if e["kind"] == "watchdog_escalate")
    expire = Counter(
        f"{_data(e['data']).get('path', '?')}:{_safe(str(_data(e['data']).get('reason', '?')))}"
        for e in room_ev
        if e["kind"] == "expire"
    )
    cancel = Counter(str(_data(e["data"]).get("path", "?")) for e in room_ev if e["kind"] == "cancel")
    requeue = Counter(str(_data(e["data"]).get("reason", "?")) for e in room_ev if e["kind"] == "requeue")
    # approval prompts: paired over the whole history (a prompt that closed after the window still
    # has its length), kept when one opened inside the window while its session was in the room
    holds_approval, stalls = _approval_spells(
        [e for e in part_all if e["kind"] == "status"], members, now, keep=in_room
    )
    # Codex holds name no participant or room: counted inside the window when a Codex agent was here
    codex_holds = (
        store.report_codex_hold_count(start, end) if any(m.harness == "codex" for m in members) else 0
    )
    rules_ = {
        "loop_guard": kinds.get("loop_guard", 0),
        "budget_exhausted": kinds.get("budget_exhausted", 0),
        "rate_limited": kinds.get("rate_limited", 0),
        "reply_taken": kinds.get("reply_taken", 0),
        "pass_refused": kinds.get("pass_refused", 0),
        "watchdog_remind": kinds.get("watchdog_remind", 0),
        "watchdog_escalate": dict(sorted(esc.items())),
        "redeliver": sum(n for r, n in requeue.items() if r == "redeliver"),
        "expired": dict(sorted(expire.items())),
        "cancelled_by_pause": dict(sorted(cancel.items())),
        "pause": kinds.get("pause", 0),
        "resume": kinds.get("resume", 0),
        "budget_set": kinds.get("budget_set", 0),
        "hops_set": kinds.get("hop_limit_set", 0),
        "hold": kinds.get("hold", 0),
        "release": kinds.get("release", 0),
        # /remove, and /kick before it was one (#1181): old events stay counted
        "kick": kinds.get("kick", 0) + kinds.get("remove", 0),
        # /catchup requests; 0.2.0's /review events count here too (§26). Those carry the
        # reviewer; a review board's moves (§37) are ``review`` events too, and aren't requests (#259)
        "catchup": kinds.get("catchup", 0)
        + sum(1 for e in room_ev if e["kind"] == "review" and "reviewer" in _data(e["data"])),
        "approval_holds": len(holds_approval),
        "codex_holds": codex_holds,
        "rearm": kinds.get("rearm", 0),
        "parked": sum(len(v) for v in parked.values()),
        "cursor_parks": sum(1 for e in part_ev if e["kind"] == "park"),
        "degraded": sum(
            1 for e in part_ev if e["kind"] == "tier" and _data(e["data"]).get("what") == "degraded"
        ),
    }

    humans = sum(1 for r in msgs.values() if r["sender_kind"] == "human" and r["kind"] == "chat")
    agent_msgs = sum(1 for r in msgs.values() if r["sender_kind"] == "agent" and r["kind"] == "chat")
    closed = None
    if split_closed(room.name) is not None:
        close_ev = [e for e in room_all if e["kind"] == "room_close"]
        last = _data(close_ev[-1]["data"]) if close_ev else {}
        closed = {
            "name": room.name,
            "at": iso(close_ev[-1]["ts"]) if close_ev else None,
            "by": _safe(last.get("by")) if isinstance(last.get("by"), str) else None,
        }
    # room-wide characters by path (§12.6, issue #275): every agent's added up
    room_chars: dict[str, list[int]] = defaultdict(list)
    for per_mid in chars.values():
        for cpath, xs in per_mid.items():
            room_chars[cpath] += xs

    return {
        "room": display_room(room.name),
        "closed": closed,
        "window": {"start": iso(start), "end": iso(end), "minutes": round((end - start) / 60.0, 1)},
        "settings": {
            "budget_per_hour": room.budget_per_hour,
            "budget_remaining_at_end": room.budget_remaining,
            "hop_limit": room.hop_limit,
            "paused_at_end": room.paused,
            "paused_reason": _safe(room.paused_reason),
        },
        "traffic": {
            "human_messages": humans,
            "agent_messages": agent_msgs,
            "passes": sum(passes.values()),
            "members": len(members),
        },
        "characters": _chars_by_path(room_chars),
        "latency": {
            "by_harness": by_harness,
            "by_tier": by_tier,
            "by_reason": by_reason,
            "detail": detail,
            "held": held_detail,
            "first_delivery_paths": dict(sorted(first_by_path.items())),
            "room_paused_s": round(sum(max(0.0, min(b, end) - max(a, start)) for a, b in pauses), 1),
        },
        "agents": agents,
        "rules": rules_,
        "stalls": stalls,
        "approval_holds": holds_approval,
    }


def _room_pauses(room_ev: list[sqlite3.Row], now: float) -> list[tuple[float, float]]:
    """(start, end) of each spell the room was paused (``/pause`` or the loop guard, until ``/resume``)."""
    out: list[tuple[float, float]] = []
    since: float | None = None
    for e in room_ev:
        if e["kind"] in ("pause", "loop_guard") and since is None:
            since = e["ts"]
        elif e["kind"] == "resume" and since is not None:
            out.append((since, e["ts"]))
            since = None
    if since is not None:
        out.append((since, now))
    return out


def _member_holds(room_ev: list[sqlite3.Row], now: float) -> dict[int, list[tuple[float, float]]]:
    """(start, end) of each ``/hold`` per membership, until ``/release``."""
    out: dict[int, list[tuple[float, float]]] = defaultdict(list)
    since: dict[int, float] = {}
    for e in room_ev:
        mid = _data(e["data"]).get("membership_id")
        if not isinstance(mid, int):
            continue
        if e["kind"] == "hold" and mid not in since:
            since[mid] = e["ts"]
        elif e["kind"] == "release" and mid in since:
            out[mid].append((since.pop(mid), e["ts"]))
    for mid, t in since.items():
        out[mid].append((t, now))
    return out


def _approval_intervals(status_ev: list[sqlite3.Row], now: float) -> dict[int, list[tuple[float, float]]]:
    """(start, end) of each approval prompt per participant, from its status events."""
    out: dict[int, list[tuple[float, float]]] = defaultdict(list)
    since: dict[int, float] = {}
    for e in status_ev:
        d = _data(e["data"])
        pid = e["participant_id"]
        if d.get("to") == "waiting-approval" and pid not in since:
            since[pid] = e["ts"]
        elif d.get("frm") == "waiting-approval" and pid in since:
            out[pid].append((since.pop(pid), e["ts"]))
    for pid, t in since.items():
        out[pid].append((t, now))
    return out


def _approval_spells(
    status_ev: list[sqlite3.Row], members: list[Member], now: float, keep: Any = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Approval prompts from status events: (every spell, the stalls over 60 s). ``keep(pid, t0)``
    picks the spells to list (the window and the membership); a prompt still open runs to ``now``."""
    names: dict[int, str] = {}
    for m in members:
        names.setdefault(m.participant_id, m.name)
    open_at: dict[int, float] = {}
    spells: list[tuple[int, float, dict[str, Any]]] = []
    for e in status_ev:
        d = _data(e["data"])
        pid = e["participant_id"]
        if d.get("to") == "waiting-approval" and pid not in open_at:
            open_at[pid] = e["ts"]
        elif d.get("frm") == "waiting-approval" and pid in open_at:
            t0 = open_at.pop(pid)
            spells.append(
                (
                    pid,
                    t0,
                    {
                        "name": names.get(pid, "?"),
                        "at": iso(t0),
                        "seconds": round(e["ts"] - t0, 1),
                        "ended_by": _safe(str(d.get("to", "?"))),
                        "ongoing": False,
                    },
                )
            )
    for pid, t0 in open_at.items():
        spells.append(
            (
                pid,
                t0,
                {
                    "name": names.get(pid, "?"),
                    "at": iso(t0),
                    "seconds": round(now - t0, 1),
                    "ended_by": None,
                    "ongoing": True,
                },
            )
        )
    out = [sp for pid, t0, sp in sorted(spells, key=lambda x: x[1]) if keep is None or keep(pid, t0)]
    return out, [s for s in out if s["seconds"] > STALL_S]


def _parked_spells(
    park_ev: list[sqlite3.Row], start: float, end: float
) -> dict[int, list[tuple[float, str]]]:
    """(seconds, reason) of each parked spell per membership (§8.5, "needs a poke") that began inside
    the window, from the engine's ``parked``/``unparked`` events; one still open runs to the end."""
    out: dict[int, list[tuple[float, str]]] = defaultdict(list)
    open_at: dict[int, tuple[float, str]] = {}
    for e in park_ev:
        mid = e["membership_id"]
        if mid is None:
            continue
        if e["kind"] == "parked" and mid not in open_at:
            open_at[mid] = (e["ts"], _safe(str(_data(e["data"]).get("reason") or "?")))
        elif e["kind"] == "unparked" and mid in open_at:
            t0, why = open_at.pop(mid)
            if start <= t0 <= end:
                out[mid].append((max(0.0, min(e["ts"], end) - t0), why))
    for mid, (t0, why) in open_at.items():
        if start <= t0 <= end:
            out[mid].append((max(0.0, end - t0), why))
    return out


# ---------------------------------------------------------------- markdown
_HEADING_RE = re.compile(r"#{1,6} ")  # a markdown heading line (render_markdown's own)


def _row(cells: list[Any]) -> str:
    return "| " + " | ".join("" if c is None else str(c) for c in cells) + " |"


def _lat_cells(r: dict[str, Any]) -> list[str]:
    p50 = None if r["p50_ms"] is None else r["p50_ms"] / 1000
    p95 = None if r["p95_ms"] is None else r["p95_ms"] / 1000
    mx = None if r["max_ms"] is None else r["max_ms"] / 1000
    return [str(r["n"]), fmt_s(p50), fmt_s(p95), fmt_s(mx)]


def render_markdown(rep: dict[str, Any], *, title: str | None = None, paint: Any = None) -> str:
    """The report as markdown. With a ``colors.Paint`` that is on (the terminal, issue #28),
    headings are bold and each rule that fired stands out; a file or a pipe gets plain text."""
    from switchboard.colors import PLAIN

    p = paint or PLAIN
    w, s, t = rep["window"], rep["settings"], rep["traffic"]
    L: list[str] = []
    c = rep.get("closed")
    L.append(f"# {title or 'switchboard report: ' + rep['room'] + (' (closed)' if c else '')}")
    L.append("")
    L.append(
        f"Room `{rep['room']}`, {w['start']} to {w['end']} ({w['minutes']} min, UTC). "
        f"{t['members']} agent membership(s); {t['human_messages']} message(s) from the human, "
        f"{t['agent_messages']} from agents, {t['passes']} pass(es). Budget {s['budget_remaining_at_end']}"
        f"/{s['budget_per_hour']} left at the end, hop limit {s['hop_limit']}"
        + (" (loop guard off)" if s["hop_limit"] == 0 else "")
        + (f", paused at the end ({s['paused_reason']})." if s["paused_at_end"] else ".")
        + (f" Closed {c['at'] or 'n/a'} by {c['by'] or 'n/a'} (internal name `{c['name']}`)." if c else "")
    )
    L.append("")
    L.append("## Latency: message sent to the recipient")
    L.append("")
    L.append(
        "Each message counts once per recipient, at the first batch that reached it (deliveries held by a"
        " pause, a /hold or an approval prompt are listed separately, below). T0 is the message's"
        " time on the broker clock. **first hook**: the first hook after a Stop hook's message (an idle"
        " Claude Code, Codex or Cursor session woken, or a Devin Stop message). **turn start**: the new"
        " turn began, for a wake of a release before 0.38.0 (Claude's inbox, Codex's `turn/start` or"
        " `codex queue`). **in context**: a Devin `wait()` answer's PostToolUse, or mid-task context"
        " confirmed (hook ack, steer). **first action**: the tool call that followed a Devin `wait()` answer."
        " **pulled**: the agent's own `read()`/`say()` answer. Chatter includes the room's 3 s quiet period."
        ' "By reason" uses each sample\'s main measure: turn start, first hook, first action (or in'
        " context when no tool call followed a `wait()` answer), in context for mid-task, pulled."
    )
    L.append("")
    L.append("### By harness")
    L.append("")
    L.append(_row(["harness", "measure", "n", "p50", "p95", "max"]))
    L.append(_row(["---"] * 6))
    for r in rep["latency"]["by_harness"]:
        L.append(_row([r["harness"], r["label"], *_lat_cells(r)]))
    if not rep["latency"]["by_harness"]:
        L.append(_row(["(none)", "", "0", "n/a", "n/a", "n/a"]))
    L.append("")
    L.append("### By tier")
    L.append("")
    L.append(_row(["tier", "measure", "n", "p50", "p95", "max"]))
    L.append(_row(["---"] * 6))
    for r in rep["latency"]["by_tier"]:
        L.append(_row([f"`{r['tier']}`", r["label"], *_lat_cells(r)]))
    L.append("")
    L.append("### By reason (each path's main measure)")
    L.append("")
    L.append(_row(["reason", "measure", "n", "p50", "p95", "max"]))
    L.append(_row(["---"] * 6))
    for r in rep["latency"]["by_reason"]:
        L.append(_row([r["reason"], r["label"], *_lat_cells(r)]))
    L.append("")
    L.append("### Detail")
    L.append("")
    L.append(_row(["harness", "tier", "path", "reason", "measure", "n", "p50", "p95", "max"]))
    L.append(_row(["---"] * 9))
    for r in rep["latency"]["detail"]:
        L.append(
            _row([r["harness"], f"`{r['tier']}`", f"`{r['path']}`", r["reason"], r["label"], *_lat_cells(r)])
        )
    L.append("")
    L.append("### Held by a pause, a /hold or an approval prompt")
    L.append("")
    held = rep["latency"]["held"]
    L.append(
        "Deliveries that a room pause (`/pause` or the loop guard), a `/hold` or an approval"
        " prompt open in the"
        " recipient's session held up: their latency includes the hold, so they are kept out of the tables"
        " above. Pulls (`read()`/`say()` answers) are never held: the agent asked for them."
        f" The room was paused for {fmt_s(rep['latency']['room_paused_s'])} of the window."
    )
    L.append("")
    if held:
        L.append(_row(["harness", "tier", "path", "reason", "measure", "n", "p50", "p95", "max"]))
        L.append(_row(["---"] * 9))
        for r in held:
            L.append(
                _row(
                    [
                        r["harness"],
                        f"`{r['tier']}`",
                        f"`{r['path']}`",
                        r["reason"],
                        r["label"],
                        *_lat_cells(r),
                    ]
                )
            )
    else:
        L.append("None.")
    L.append("")
    L.append("## Characters sent (token-budget measurement, issue #275)")
    L.append("")
    L.append(
        "What each agent's path cost it to read, in characters and an estimated token count"
        f" (characters ÷ {CHARS_PER_TOKEN:.0f}). `join`: the `join()` answer (rules and recent"
        " messages), every call, first join or a rejoin. `wake`: what woke an idle agent (an inbox"
        " frame, a Codex turn, a Cursor or Devin continuation). `mid-task context`: a steer or hook"
        " context delivered while it was busy. `read`: `read()`/`say()` answers. `wait answers`:"
        " what a `wait()` call returned, the wakes of an agent that waits included. `catch-up`: a"
        " `/catchup` request, counted on the agent asked to catch up. A path with nothing to show"
        " is left out, and so is a delivery recorded by a release before this measure existed."
    )
    L.append("")
    L.append(_row(["path", "n", "characters", "tokens (est)"]))
    L.append(_row(["---"] * 4))
    chars_room = rep["characters"]
    if chars_room:
        for path in CHAR_PATH_ORDER:
            if path in chars_room:
                c = chars_room[path]
                L.append(_row([CHAR_PATH_LABEL[path], c["n"], c["chars"], c["tokens_est"]]))
    else:
        L.append(_row(["(none)", "0", "0", "0"]))
    L.append("")
    L.append("### By agent")
    L.append("")
    any_agent_chars = any(a["chars"] for a in rep["agents"])
    if any_agent_chars:
        L.append(_row(["agent", "path", "n", "characters", "tokens (est)"]))
        L.append(_row(["---"] * 5))
        for a in rep["agents"]:
            who = f"{a['name']}@{a['host']}" if a.get("host") else a["name"]
            for path in CHAR_PATH_ORDER:
                if path in a["chars"]:
                    c = a["chars"][path]
                    L.append(_row([who, CHAR_PATH_LABEL[path], c["n"], c["chars"], c["tokens_est"]]))
    else:
        L.append("None.")
    L.append("")
    L.append("## Agents")
    L.append("")
    L.append(
        _row(
            [
                "agent",
                "harness",
                "model",
                "tier at end",
                "turns",
                "wakes (confirmed/offered)",
                "wakes unaddressed",
                "continuations",
                "mid-task",
                "posts",
                "passes",
                "passes after wake",
                "rate-limited",
                "parked",
                "undelivered at end",
            ]
        )
    )
    L.append(_row(["---"] * 15))
    for a in rep["agents"]:
        wk = a["wakes"]
        und = a["undelivered_at_end"]
        und_s = ", ".join(f"{k} {v}" for k, v in sorted(und.items())) or "0"
        tier = f"`{a['tier']}`" + (f" ({a['tier_note']})" if a["tier_note"] else "")
        pk = a["parked"]
        pk_s = f"{pk['spells']} ({fmt_s(pk['seconds'])})" if pk["spells"] else "0"
        who = f"{a['name']}@{a['host']}" if a.get("host") else a["name"]
        L.append(
            _row(
                [
                    who,
                    a["harness"],
                    a["model"] or "-",
                    tier,
                    a["turns"],
                    f"{wk['confirmed']}/{wk['offered']}",
                    wk["unaddressed"],
                    a["continuations"],
                    a["mid_task"],
                    a["posts"],
                    a["passes"],
                    a["passes_after_wake"],
                    a["rate_limited"],
                    pk_s,
                    und_s,
                ]
            )
        )
    L.append("")
    L.append(
        "Turns are `turn_start` events (a UserPromptSubmit that began a turn: your own"
        " prompts and switchboard's"
        " wakes; a Devin agent in its `wait()` loop stays in one turn). Wakes are batches that could start a"
        " turn or return a `wait()` (counted against the budget, with Devin re-arms); continuations are"
        ' Stop-hook messages and Devin re-arms. "Wakes unaddressed": of the confirmed wakes,'
        " how many carried nothing addressed to this agent (no @mention, nothing from the human) --"
        ' woken for chatter alone. "Passes after wake": confirmed wakes the agent answered with a `pass()`'
        " and nothing posted, a turn spent for nothing. Turns and approval prompts count only while"
        ' the agent was a member of the room, inside the window. "Parked": spells with messages waiting'
        ' and no way to wake the agent ("needs a poke"), and their total time. "Undelivered": pending'
        " (wake-eligible), stubs (already announced, `read()` only) or offered at the end."
    )
    L.append("")
    L.append("## Rules that fired")
    L.append("")
    r = rep["rules"]

    def rule(name: str, count: Any, detail: str = "") -> None:
        fired = str(count) not in ("0", "0, 0")
        L.append(_row([p.warn(name) if fired else name, count, detail]))

    L.append(_row(["rule", "count", "detail"]))
    L.append(_row(["---"] * 3))
    rule("loop guard (room paused after the hop limit)", r["loop_guard"])
    rule("budget exhausted", r["budget_exhausted"])
    rule("rate limit (say queued or refused)", r["rate_limited"])
    rule("reply taken (a second answer to the person, not posted)", r.get("reply_taken", 0))
    rule("read first (pass refused: a stub not read yet)", r.get("pass_refused", 0))
    rule("watchdog reminders", r["watchdog_remind"])
    rule(
        "watchdog notices to the human",
        sum(r["watchdog_escalate"].values()),
        ", ".join(f"{k} {v}" for k, v in r["watchdog_escalate"].items()),
    )
    rule("re-deliver once (seen, not answered)", r["redeliver"])
    rule(
        "offers expired", sum(r["expired"].values()), ", ".join(f"`{k}` {v}" for k, v in r["expired"].items())
    )
    rule(
        "offers cancelled by a pause",
        sum(r["cancelled_by_pause"].values()),
        ", ".join(f"`{k}` {v}" for k, v in r["cancelled_by_pause"].items()),
    )
    rule("/pause", r["pause"])
    rule("/resume", r["resume"])
    rule("/budget n", r["budget_set"])
    rule("/hops n (hop limit changed)", r.get("hops_set", 0))
    rule("/hold, /release", f"{r['hold']}, {r['release']}")
    rule("/remove (/kick before #1181)", r["kick"])
    rule("/catchup (catch-up requests posted, /review included)", r.get("catchup", 0))
    rule("approval holds (a prompt was open)", r["approval_holds"])
    rule("Codex holds (a TUI left the daemon)", r["codex_holds"])
    rule("Devin re-arms", r["rearm"])
    rule("parked (needs a poke)", r["parked"])
    rule("Cursor parks", r["cursor_parks"], f"degraded {r['degraded']}")
    L.append("")
    L.append("## Stalls and approval prompts")
    L.append("")
    if not rep["approval_holds"]:
        L.append("No approval prompt was seen (Claude registry, Codex app-server).")
    else:
        L.append(
            f"A stall is an approval prompt open longer than {STALL_S:.0f} s; switchboard holds deliveries"
            " while one is open, and nothing answers it but the human."
        )
        L.append("")
        L.append(_row(["agent", "opened (UTC)", "open for", "then", "stall"]))
        L.append(_row(["---"] * 5))
        for sp in rep["approval_holds"]:
            L.append(
                _row(
                    [
                        sp["name"],
                        sp["at"],
                        fmt_s(sp["seconds"]),
                        sp["ended_by"] or "still open",
                        "**stalled**" if sp["seconds"] > STALL_S else "",
                    ]
                )
            )
    L.append("")
    return "\n".join(p.heading(x) if _HEADING_RE.match(x) else x for x in L)
