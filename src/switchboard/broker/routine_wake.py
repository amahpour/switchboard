"""A cloud agent's wake through a Claude routine: the broker's side (DESIGN.md §49.17, #1060).

``routine_wake.py`` says what may be saved and what a fire says; ``delivery.rules.RoutineWake`` decides when
to fire, and is pure. This module is everything with I/O: the agent's setting (its ``routine_wakes`` row, one
a cloud token's named agent, #1064, its person's own, set only from Settings), finding what is addressed to
the agent, and the one outbound request.

**The guard.** switchboard never launches an agent (§11); a fire starts a cloud run. The maintainer's yes of
2026-11-30 ("Just do it all.", #1060) is for exactly this: switchboard starts only a routine its own person
set up and gave the token for, with switchboard's fixed text. What the run may do is the routine's own
configuration, which only that person sets.

**The secret.** The routine's token is kept like a webhook's address (§62.3): never returned (``public`` says
only that it is set, with the routine id), never logged, never in a room, an event or an answer to an agent;
a failure is kept as a fixed code, never an exception's or an answer's text.

**The request** is made as §62.3 makes a webhook's: https only to the one fixed host, rebuilt from the routine
id; the host resolved at every fire and every address checked (``webhook.checked_addresses``), the connection
pinned to the checked address with the certificate verified for the name; one deadline of ``TIMEOUT_S``; a
redirect is a failure and never followed; the answer read to a small cap and thrown away. There is no
idempotency key, so a request that may have gone out is never sent again (``unknown``, which counts as a
fire).
"""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import ssl
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from switchboard import routine_wake
from switchboard.adapters import cloud
from switchboard.broker import cloud_agents, webhook
from switchboard.delivery import rules
from switchboard.models import session_key

# a wake's key: the token and the name of its agent (#1064)
Agent = tuple[int, str]

if TYPE_CHECKING:  # pragma: no cover
    from switchboard.broker.app import BrokerState

log = logging.getLogger("switchboard.routine_wake")

TICK_S = 5.0
TIMEOUT_S = 10.0  # the fire answers once the session is made: longer than a webhook's 5 s, still short
READ_MAX = 1024
USER_AGENT = "switchboard-routine-wake"


@dataclass(frozen=True)
class Fired:
    """How one try went: an outcome of ``routine_wake.OUTCOMES``, a 429's ``Retry-After`` in seconds, and for
    a broken one the ``routine_wake.BROKEN`` key that says why."""

    outcome: str
    retry_after: float | None = None
    broken: str | None = None


def fire_blocking(
    routine_id: str,
    secret: str,
    text: str,
    *,
    allow_private: bool = False,
    resolve: webhook.Resolver = webhook.system_resolve,
    context: ssl.SSLContext | None = None,
    port: int | None = None,
) -> Fired:
    """POST one fire to the routine's URL, within ``TIMEOUT_S``. Blocking: run it in a thread. ``port`` and
    ``allow_private`` are a test's, for a stand-in endpoint on the loopback; the broker passes neither."""
    url = routine_wake.fire_url(routine_id)
    deadline = webhook._Deadline(TIMEOUT_S)
    try:
        host, real_port, ips = webhook.checked_addresses(url, allow_private, resolve)
    except webhook.SendError as e:
        # an address it may not reach stops it; a name that did not resolve is tried again later
        return Fired("broken", broken="blocked") if e.code == "blocked" else Fired("retry")
    target = urllib.parse.urlsplit(url).path
    body = json.dumps({"text": text}).encode()
    headers = {
        "Authorization": f"Bearer {secret}",
        "anthropic-version": routine_wake.ANTHROPIC_VERSION,
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    ctx = context or ssl.create_default_context()
    for ip in ips:
        try:
            conn = webhook._Pinned(host, port or real_port, ip, ctx, deadline)
        except TimeoutError:
            return Fired("retry")  # the lookup used the deadline up: nothing was sent
        try:
            try:
                conn.connect()
            except (OSError, http.client.HTTPException):
                continue  # nothing of the request went out: the next address may, in the time left
            # From here the fire may have reached the endpoint: with no idempotency key, it is the only one
            try:
                conn.request("POST", target, body=body, headers=headers)
                resp = conn.getresponse()
                try:
                    resp.read(READ_MAX)
                    status = resp.status
                    retry_after = routine_wake.retry_after_s(resp.getheader("Retry-After"))
                finally:
                    resp.close()
            except (OSError, http.client.HTTPException):
                return Fired("unknown")
        finally:
            conn.close()
        if 300 <= status < 400:
            return Fired("broken", broken="redirect")
        outcome = routine_wake.outcome_of(status)
        if outcome == "broken":
            return Fired("broken", broken=routine_wake.broken_code(status))
        return Fired(outcome, retry_after=retry_after if outcome == "rate" else None)
    return Fired("retry")


# ---------------------------------------------------------------- a token's setting
def check_save(body: Any) -> tuple[str, str]:
    """The routine id and token of a save's body (``{"url", "token"}``, nothing else), or ``ValueError`` with
    the sentence to show."""
    if not isinstance(body, dict) or set(body) != {"url", "token"}:
        raise ValueError("Give the routine's fire URL and its token.")
    if (why := routine_wake.fire_url_problem(body["url"])) is not None:
        raise ValueError(why)
    if (why := routine_wake.token_problem(body["token"])) is not None:
        raise ValueError(why)
    routine = routine_wake.routine_of(body["url"])
    assert routine is not None
    return routine, body["token"]


def public(row: dict[str, Any] | None) -> dict[str, Any]:
    """What the token's row in Settings says of its wake: set or not, the routine id, why it stopped (a fixed
    sentence), and how the last fire went. Never the token, and never the URL's text as typed."""
    if row is None:
        return {"set": False}
    broken = row.get("broken")
    result = row.get("last_result")
    return {
        "set": True,
        "routine": row["routine_id"],
        "broken": None if broken is None else routine_wake.BROKEN.get(broken, routine_wake.BROKEN["status"]),
        "last": None
        if row.get("last_at") is None
        else {
            "at": float(row["last_at"]),
            "ok": result == "ok",
            "result": routine_wake.RESULTS.get(str(result), routine_wake.RESULTS["broken"]),
        },
    }


# ---------------------------------------------------------------- the waker
@dataclass(frozen=True)
class Waiting:
    """The oldest message addressed to the agent that no fire was sent for yet, and where."""

    room: str
    name: str
    message_id: int


class Waker:
    """Ticks every ``TICK_S``: for each named agent of a live cloud token with a wake (#1064), while the
    admin's switch is on, whether something addressed to it waits in a room that lets cloud agents in, and the
    policy's answer. Each agent's wake is its own: a token's chat and its builder are woken apart.

    A policy belongs to one saved wake (its routine and token): saving again or removing it makes a new one,
    so a broken wake fires again only after it is saved again. What the agent's calls and its ``pass()``
    say is told to the policy by ``called`` and ``passed``, in memory, with no statement."""

    def __init__(
        self,
        state: "BrokerState",
        resolve: webhook.Resolver | None = None,
        context: ssl.SSLContext | None = None,
        port: int | None = None,
        allow_private: bool = False,
    ) -> None:
        self.state = state
        self.resolve = resolve or webhook.system_resolve
        self.context = context
        self.port = port
        self.allow_private = allow_private
        self._policy: dict[Agent, rules.RoutineWake] = {}  # by token id and agent name
        self._key: dict[Agent, tuple[str, str]] = {}  # the (routine, secret) each policy belongs to
        self._agent_of: dict[int, Agent] = {}  # participant id -> its token and name, of the sessions seen
        self._status: dict[int, dict[str, Any]] = {}  # participant id -> what Members says of its wake
        self.fire: Callable[..., Fired] = fire_blocking

    # ------------------------------------------------ what the agent does, in memory
    def called(self, token_id: int, name: str) -> None:
        if (pol := self._policy.get((token_id, name))) is not None:
            pol.called(self.state.clock.now())

    def passed(self, participant_id: int) -> None:
        agent = self._agent_of.get(participant_id)
        if agent is not None and (pol := self._policy.get(agent)) is not None:
            pol.passed(self.state.clock.now())

    def wakes(self, participant_id: int) -> bool:
        """Whether this session has a wake that is not broken: the engine's parked notice gives way to it."""
        s = self._status.get(participant_id)
        return s is not None and not s["broken"]

    def status_of(self, participant_id: int) -> dict[str, Any] | None:
        """What Members and the Inspector say of a cloud agent's wake: ``{at, result, ok, broken}``, or None
        when it has none."""
        return self._status.get(participant_id)

    def forget(self, token_id: int, name: str) -> None:
        """The agent's wake was saved again or removed: its policy goes, and the next tick starts a new
        one."""
        self._policy.pop((token_id, name), None)
        self._key.pop((token_id, name), None)
        self.refresh()

    # ------------------------------------------------ reading the store
    @staticmethod
    def _agent(row: dict[str, Any]) -> Agent:
        return int(row["token_id"]), str(row["name"])

    def _participant(self, row: dict[str, Any]) -> Any:
        tid, name = self._agent(row)
        try:
            key = session_key(cloud_agents.HARNESS, str(row["device"]), cloud.thread(tid, name))
        except ValueError:
            return None
        p = self.state.store.find_participant(cloud_agents.HARNESS, key)
        if p is not None:
            self._agent_of[p.id] = (tid, name)
        return p

    def refresh(self, rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Read the live wakes, and what Members says of each. The rows, for ``tick``."""
        rows = self.state.store.routine_wakes_live() if rows is None else rows
        status: dict[int, dict[str, Any]] = {}
        for row in rows:
            p = self._participant(row)
            if p is None:
                continue
            pub = public(row)
            last = pub["last"] or {}
            status[p.id] = {
                "at": last.get("at"),
                "ok": last.get("ok"),
                "result": last.get("result"),
                "broken": pub["broken"] is not None,
            }
        self._status = status
        live = {self._agent(r) for r in rows}
        for agent in [a for a in self._policy if a not in live]:
            del self._policy[agent]
            self._key.pop(agent, None)
        return rows

    def _policy_of(self, row: dict[str, Any]) -> rules.RoutineWake:
        tid = self._agent(row)
        key = (str(row["routine_id"]), str(row["secret"]))
        if self._key.get(tid) != key:
            pol = rules.RoutineWake(broken=row.get("broken") is not None)
            fired = row.get("fired_at")
            if fired is not None and row.get("last_result") in ("ok", "unknown"):
                # a restart during a run: it is in flight until it passes, goes quiet or runs out
                pol.fired_at = float(fired)
                pol.tries.append(float(fired))
            self._policy[tid], self._key[tid] = pol, key
        return self._policy[tid]

    def waiting(self, row: dict[str, Any]) -> Waiting | None:
        """The oldest message addressed to the agent, waiting for it in a room that lets cloud agents in,
        newer than the last one a fire was sent for. An @mention of its name or a reply to it, never
        ``@here`` or ``@everyone``; not in a paused room, nor for a held member."""
        st = self.state
        p = self._participant(row)
        if p is None or not p.active:
            return None
        through = int(row["fired_through"])
        best: Waiting | None = None
        for m in st.store.participant_memberships(p.id):
            room = st.store.room_by_id(m.room_id)
            if room is None or room.paused or m.held or not cloud_agents.room_open(st.store, room):
                continue
            for i in st.store.pending_items(m.id):
                if i.message_id <= through or not rules.addressed_to(i, m.screen_name):
                    continue
                if best is None or i.message_id < best.message_id:
                    best = Waiting(room.name, m.screen_name, i.message_id)
        return best

    # ------------------------------------------------ the tick
    async def tick(self) -> None:
        st = self.state
        if not cloud_agents.enabled(st.store):
            self._status = {}
            return
        for row in self.refresh():
            try:
                await self._one(row)
            except Exception:
                log.warning(
                    "a routine wake failed for token %s", row.get("token_id")
                )  # nothing of the secret, nor the agent's name
        self.refresh()

    async def _one(self, row: dict[str, Any]) -> None:
        st = self.state
        pol = self._policy_of(row)
        if pol.broken:
            return
        now = st.clock.now()
        if pol.in_flight(now) or now < pol.retry_at or pol.capped(now):
            return  # nothing to read: what waits, waits for the run or the wait to end
        got = self.waiting(row)
        if not pol.due(now, got is not None):
            return
        assert got is not None
        (tid, name), routine, secret = self._agent(row), str(row["routine_id"]), str(row["secret"])
        try:
            res = await asyncio.to_thread(
                self.fire,
                routine,
                secret,
                routine_wake.fire_text(got.room, got.name, got.message_id),
                allow_private=self.allow_private,
                resolve=self.resolve,
                context=self.context,
                port=self.port,
            )
        except Exception:
            log.warning("a routine fire failed unexpectedly for token %s", tid)
            res = Fired("unknown")  # it may have gone out: never sent again
        if self._key.get((tid, name)) != (routine, secret):
            return  # saved again or removed while it was out: what it says belongs to nobody now
        pol.tried(now, res.outcome, res.retry_after)
        fired = res.outcome in ("ok", "unknown")
        st.store.routine_wake_tried(
            tid,
            name,
            routine,
            secret,
            result=res.outcome,
            broken=res.broken if res.outcome == "broken" else None,
            fired=fired,
            message_id=got.message_id if fired else 0,
        )
        st.store.add_event(
            "routine_wake",
            data={
                "token": tid,
                "agent": name,
                "routine": routine,
                "result": res.outcome,
                "message": got.message_id,
            },
        )

    async def run(self) -> None:
        self.refresh()
        while True:
            await asyncio.sleep(TICK_S)
            await self.tick()


# ---------------------------------------------------------------- the routes' side
def agents_of(state: "BrokerState", token: Any) -> list[dict[str, Any]]:
    """What a cloud token's row in Settings lists of its agents (#1064): each agent's name, the rooms it is in
    and its wake, by name. Never a wake's token."""
    wakes = {str(w["name"]): w for w in state.store.routine_wakes_of(token.id)}
    return [
        {"name": a["name"], "rooms": a["rooms"], "wake": public(wakes.get(a["name"]))}
        for a in state.store.cloud_agents_of(cloud.token_prefix(token.device, token.id))
    ]


def _agent_of(state: "BrokerState", person_id: int | None, token_id: int, name: Any) -> str:
    """The name of one of the agents of ``person_id``'s own live cloud token, or ``LookupError``: a wake is
    set only on an agent the token is now, never on a name nothing has joined as."""
    token = next((t for t in state.store.agent_tokens_of(person_id) if t.id == token_id and t.is_cloud), None)
    if token is None or not isinstance(name, str):
        raise LookupError
    names = {a["name"] for a in state.store.cloud_agents_of(cloud.token_prefix(token.device, token.id))}
    if name not in names:
        raise LookupError
    return name


def listing_of(state: "BrokerState", token_id: int, name: str) -> dict[str, Any]:
    return public(state.store.routine_wake_get(token_id, name))


def save(
    state: "BrokerState", person_id: int | None, token_id: int, name: Any, body: Any, by: str
) -> dict[str, Any]:
    """Save a wake on an agent of one of ``person_id``'s own live cloud tokens. ``ValueError`` for a body that
    does not pass; ``LookupError`` for a token that isn't theirs, live and a cloud agent's, or a name that
    isn't one of its agents."""
    agent = _agent_of(state, person_id, token_id, name)
    routine, secret = check_save(body)
    if not state.store.routine_wake_set(token_id, agent, person_id, routine, secret):
        raise LookupError
    state.store.add_event(
        "routine_wake",
        data={"token": token_id, "agent": agent, "routine": routine, "what": "save", "by": by},
    )
    if (w := getattr(state, "waker", None)) is not None:
        w.forget(token_id, agent)
    return listing_of(state, token_id, agent)


def remove(state: "BrokerState", person_id: int | None, token_id: int, name: Any, by: str) -> dict[str, Any]:
    """Remove an agent's wake. Its name need not be one the token is now: a wake outlives its agent's
    rooms."""
    if not isinstance(name, str) or not cloud.TOKEN_SESSION_RE.fullmatch(f"token-1:{name}"):
        raise LookupError
    if not state.store.routine_wake_remove(token_id, name, person_id):
        raise LookupError
    state.store.add_event("routine_wake", data={"token": token_id, "agent": name, "what": "remove", "by": by})
    if (w := getattr(state, "waker", None)) is not None:
        w.forget(token_id, name)
    return listing_of(state, token_id, name)
