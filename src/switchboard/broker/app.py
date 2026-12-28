"""create_app(): the broker's FastAPI app; its lifespan wires everything (DESIGN.md §3, §3.1).

The same event loop serves HTTP/WebSocket (TCP, 127.0.0.1 only) and the
JSON-lines RPC server (0600 Unix socket). The broker is the only SQLite writer.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from switchboard import db, store_open
from switchboard.adapters import build_adapters
from switchboard.adapters.base import waits_over_client_limit
from switchboard.broker import agent_http, call_http, listener_keys, oauth, oidc, routine_wake, web, webhook
from switchboard.broker.agents import AgentService
from switchboard.broker.auth import HostOriginGuard, LoginTokens, SecurityHeaders, Sessions, WebOrigin
from switchboard.broker.backups import Backups
from switchboard.broker.host import HostPolicy
from switchboard.broker.hub import Hub, WsSubscriber
from switchboard.broker.lifecycle import DrainGate, Leases
from switchboard.broker.passkeys import (
    CLAIM_TTL_S,
    FRESH_CHECK_S,
    ClaimTokens,
    Sealer,
    UsedChallenges,
    WebAuthn,
    passkeys_unavailable,
)
from switchboard.broker.passwords import SignInLimiter
from switchboard.broker.peer import AllowAllHumans, PeerPolicy, ProcessPeerPolicy
from switchboard.broker.restarts import RestartGate
from switchboard.broker.reviews import Boards
from switchboard.broker.room_board import RoomBoard
from switchboard.broker.rpc import RpcServer
from switchboard.broker.search import SearchLimiter
from switchboard.broker.service import BrokerInfo, RoomService
from switchboard.broker.speech import SpeechFiles
from switchboard.clock import Clock, SystemClock
from switchboard.config import Config
from switchboard.delivery.engine import Engine
from switchboard.delivery.runner import Runner
from switchboard.delivery.sinks import SinkRegistry
from switchboard.paths import Paths
from switchboard.store import Store

log = logging.getLogger("switchboard.broker")

MAINTENANCE_S = 60.0
RESET_OWNER_ENV = "SWITCHBOARD_RESET_OWNER"


LOGIN_VIA = frozenset({"cli", "host"})  # who asked for a login link, as its event records it


@dataclass(frozen=True)
class LoginLink:
    """The owner's one-time login link and how long it works, in seconds."""

    url: str
    expires_in_s: float


@dataclass
class BrokerState:
    paths: Paths
    cfg: Config
    port: int
    peer_policy: PeerPolicy
    test_mode: bool
    clock: Clock
    info: BrokerInfo
    login_tokens: LoginTokens
    # where browsers reach the web UI (DESIGN.md §30): switchboard.localhost:<port>, or --public-url
    web_origin: WebOrigin = None  # type: ignore[assignment]
    store: Store = None  # type: ignore[assignment]
    # the store as opened (store_open.py, §4.4): its engine, a reader for a worker thread, and its close
    opened: store_open.Opened = None  # type: ignore[assignment]
    sessions: Sessions = None  # type: ignore[assignment]
    hub: Hub = None  # type: ignore[assignment]
    service: RoomService = None  # type: ignore[assignment]
    rpc: RpcServer = None  # type: ignore[assignment]
    engine: Engine = None  # type: ignore[assignment]
    runner: Runner = None  # type: ignore[assignment]
    notifier: Any = None  # people's webhooks (broker/webhook.py, §62); None until the lifespan wires it
    waker: Any = None  # cloud agents' routine wakes (broker/routine_wake.py, §49.17); None until wired
    agents: AgentService = None  # type: ignore[assignment]
    boards: Boards = None  # type: ignore[assignment]
    room_board: Any = None  # the whiteboard (broker/room_board.py, §56)
    meetings: Any = None  # the call bridge (meeting/bridge.py, §52); None until the lifespan wires it
    # calls hosted on people's machines (meeting/hosted.py, §54); None until the lifespan wires it
    hosted_calls: Any = None
    talker: Any = None  # the calls' fast talker (meeting/talker.py, §52.11)
    attachments: Any = None  # files a room holds (files.py, §53)
    speech: SpeechFiles | None = None  # the speech model, for Talk (broker/speech.py, §65)
    backups: Backups | None = None
    files_swept: float = 0.0  # when the retention sweep last ran (broker clock)
    # what ``sys.stop`` calls (§3.2): the host's stop; the daemon's ends the process, as before
    shutdown_cb: Callable[[], None] | None = None
    draining: bool = False
    # the HTTP requests and WebSockets in flight, which a drain waits for (broker/lifecycle.py, #1020)
    leases: Leases = field(default_factory=Leases)
    restart_event: asyncio.Event = field(default_factory=asyncio.Event)
    recovery: dict[str, int] = field(default_factory=dict)
    tasks: list[asyncio.Task[Any]] = field(default_factory=list)
    # the owner of a hosted broker (DESIGN.md §31): passkeys work behind a public URL that is a
    # secure context with a DNS name (else None); the claim link lives while there is no owner
    webauthn: WebAuthn | None = None
    oidc: Any = None  # broker.oidc.OidcClient: Sign in with Google, when configured (§38)
    claim: ClaimTokens | None = None
    # where the admin's one-time password goes (§32.4): the daemon prints it, an embedder supplies its own
    claim_out: Callable[[str], None] = field(default_factory=lambda: lambda line: None)
    claim_where: str = ""  # where the daemon's printer put the claim line; empty for any other
    # set by ``fresh_claim``: the hourly rotation starts its hour again, so the fresh line lives its full TTL
    claim_renewed: asyncio.Event = field(default_factory=asyncio.Event)
    # what this app shares with others in its process (broker/host.py); each app has its own unless given
    host: HostPolicy = field(default_factory=HostPolicy)
    # calls hosted on people's machines (§54): a host may turn them off for this app (#1051)
    hosted_calls_on: bool = True
    # the most people the host lets this workspace have, asked each time one is made (#1099, §3.3)
    people_cap: Callable[[], Any] | None = None
    oidc_config: Any = None  # an oidc.OidcConfig from the host; None: no Sign in with Google
    # a host's own Google sign-in (§38.6, #1098): ("google", "/path"), the sign-in page's button goes there
    sign_in_with: tuple[str, str] | None = None
    sealer: Sealer = None  # type: ignore[assignment]
    used_challenges: UsedChallenges = None  # type: ignore[assignment]
    # per web session (its id hash): when it last passed a passkey or password check, and
    # until when the claim's own session may add its backup passkey without one (§31.4)
    passkey_checks: dict[str, float] = field(default_factory=dict)
    claim_grace: dict[str, float] = field(default_factory=dict)
    # failed password sign-ins (§32.4)
    signin: SignInLimiter = None  # type: ignore[assignment]
    # searches per person (§58)
    search_limiter: SearchLimiter = None  # type: ignore[assignment]
    # searches per agent (§58.8): its own bucket, keyed by participant id, so agents and people share none
    agent_search_limiter: SearchLimiter = None  # type: ignore[assignment]
    # the MCP app behind /mcp, for agents over HTTPS (§49.2): its lifespan runs inside ours
    agent_http: Any = None
    # AgentAuth, the door the agent routes share: a token or a listener key. The host route uses it (§54)
    agent_auth: Any = None
    # the codes of agents signing in through the browser (§49.9), in memory only
    oauth: oauth.OAuthState = None  # type: ignore[assignment]
    # the listener keys Claude Code's helper scripts claim and present (§49.11), over the store
    listener_keys: listener_keys.ListenerKeys = None  # type: ignore[assignment]

    @property
    def hosted(self) -> bool:
        """Behind a public URL (§30): people sign in with a password or a passkey (§32)."""
        return self.web_origin is not None and self.web_origin.public

    @property
    def host_cookies(self) -> bool:
        """``[web] host_cookies`` (§30.2): ``__Host-`` cookie names, only on an https origin."""
        return self.cfg.web.host_cookies and self.web_origin.secure

    def cookie_name(self, name: str) -> str:
        """The name a cookie is set and read under: every reader accepts only this one."""
        return "__Host-" + name if self.host_cookies else name

    def unclaimed(self) -> bool:
        """No owner yet: nobody claimed this broker and it has no passkey."""
        return self.store.owner_handle() is None and self.store.passkey_count() == 0

    def fresh_check(self, sid_hash: str) -> bool:
        """The session passed a passkey or password check in the last FRESH_CHECK_S, or it is
        the claim's own session within its grace: what adding a passkey or making an agent token
        needs (§31.6), so a stolen session can't make itself permanent."""
        now = self.clock.now()
        return (
            now - self.passkey_checks.get(sid_hash, float("-inf")) <= FRESH_CHECK_S
            or self.claim_grace.get(sid_hash, 0.0) > now
        )

    def set_human_name(self, name: str) -> None:
        """The owner's name in the rooms, from now on (#114, DESIGN.md §41): everything that holds
        the config takes the new one. The rest reads ``state.cfg`` each time it needs the name."""
        cfg = self.cfg.replace(human_name=name)
        self.cfg = cfg
        for holder in (self.service, self.engine, *(self.engine.adapters.values() if self.engine else ())):
            if holder is not None:
                holder.cfg = cfg

    def login_link(self, *, via: str = "host", who: str | None = None) -> LoginLink:
        """Mint the owner's one-time login link (§31.2, #1043): what ``switchboard login`` gets over the
        socket, with the same lifetime and the same event and notice, for a host to hand its operator.
        ``via`` is ``cli`` (the RPC's own) or ``host``; ``who`` the caller the notice names. The link
        works once, for ``login_tokens.ttl_s``; nothing is logged or printed."""
        if via not in LOGIN_VIA:
            raise ValueError(f"via must be one of {sorted(LOGIN_VIA)}")
        if self.store is None:
            raise RuntimeError("the app is not running")
        token = self.login_tokens.mint()
        self.store.add_event("login", data={"what": "link", "via": via})
        self.hub.notice(
            None, "warn", f"a login link was issued via {via}" + (f" ({who})" if who is not None else "")
        )
        return LoginLink(f"{self.base_url}/login?t={token}", self.login_tokens.ttl_s)

    def fresh_claim(self) -> bool:
        """A fresh claim line through ``claim_out`` (§32.4, #1043), as the hourly rotation makes one: a
        new one-time password, the old one dead, the same lifetime; the rotation's hour starts again.
        False, and nothing sent, when there is no claim (the broker is claimed, or isn't hosted)."""
        if self.claim is None:
            return False
        _announce_claim(self)
        self.claim_renewed.set()
        return True

    def claimed(self) -> None:
        """The claim succeeded: no claim link from now on."""
        self.claim = None
        with contextlib.suppress(FileNotFoundError):
            self.paths.test_claim_link.unlink()

    @property
    def base_url(self) -> str:
        return self.web_origin.origin

    @property
    def origin(self) -> str:
        return self.base_url

    def request_shutdown(self) -> None:
        if self.shutdown_cb is not None:
            self.shutdown_cb()
        else:  # pragma: no cover
            log.warning("shutdown requested but no shutdown callback is set")

    def open_calls(self) -> int:
        """Calls joining or live, across the apps sharing this one's ``HostPolicy`` (§52)."""
        return self.host.calls.total()

    def begin_shutdown(self) -> None:
        """End waits before draining HTTP, then store every accepted queued say (§15, #823)."""
        if self.draining:
            return
        self.draining = True
        self.restart_event.set()
        self.runner.execute(self.engine.close_for_restart())
        self.agents.flush_queued_says()


def default_peer_policy(cfg: Config, test_trust_uds: bool = False) -> PeerPolicy:
    """The broker's UDS peer policy: the production ``ProcessPeerPolicy`` with
    ``[security] allow_ssh_cli`` from the config (DESIGN.md §27.5.7), or
    ``AllowAllHumans`` under ``--test-trust-uds``."""
    if test_trust_uds:
        return AllowAllHumans()
    return ProcessPeerPolicy(allow_ssh_cli=cfg.security.allow_ssh_cli)


SIGN_IN_PATH_MAX = 200


def _check_sign_in_with(v: tuple[str, str] | None) -> tuple[str, str] | None:
    """``sign_in_with`` as given, or ValueError: the provider is ``google`` and the path one same-origin
    absolute path (exactly one leading ``/``, no scheme or host, no backslash, at most 200 characters)."""
    if v is None:
        return None
    if not isinstance(v, tuple) or len(v) != 2 or not all(isinstance(x, str) for x in v):
        raise ValueError("sign_in_with must be (provider, path)")
    provider, path = v
    if provider != "google":
        raise ValueError("sign_in_with: the provider must be 'google'")
    if (
        not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
        or len(path) > SIGN_IN_PATH_MAX
        or not path.isprintable()
        or " " in path
    ):
        raise ValueError("sign_in_with: the path must be one same-origin absolute path")
    return provider, path


def create_app(
    paths: Paths,
    cfg: Config,
    peer_policy: PeerPolicy | None = None,
    test_mode: bool = False,
    *,
    port: int | None = None,
    clock: Clock | None = None,
    web_origin: WebOrigin | None = None,
    reset_owner: str | None = None,
    oidc_config: oidc.OidcConfig | None = None,
    claim_out: Callable[[str], None] | None = None,
    host: HostPolicy | None = None,
    on_stop: Callable[[], None] | None = None,
    claim_where: str = "",
    rpc: bool = True,
    hosted_calls: bool = True,
    people_cap: Callable[[], Any] | None = None,
    sign_in_with: tuple[str, str] | None = None,
) -> FastAPI:
    """Build the broker app. It reads no environment and changes nothing about its process (#1019):
    what the daemon reads, it passes in. ``port`` is the real bound TCP port (default cfg.port);
    ``web_origin`` is where browsers reach it (default ``http://switchboard.localhost:<port>``);
    ``reset_owner`` is the value of ``SWITCHBOARD_RESET_OWNER`` (§31.5), applied once per value;
    ``oidc_config`` is Sign in with Google's settings (§38), used on a public origin;
    ``claim_out`` takes the line with the admin's one-time password (§32.4; nothing without it);
    ``host`` is what apps in one process share (broker/host.py; its own when not given);
    ``claim_where`` is where the daemon put that line ("on stdout"); the log line says it only then;
    ``rpc=False`` binds no socket for the person's own CLI (§3.3);
    ``hosted_calls=False`` turns off calls hosted on a person's machine (§54, §3.3): anything but True is off;
    ``people_cap`` is asked each time a person would be made and answers the most people the workspace may
    have, the owner counted, or None for no limit (§3.3); anything else, or an exception, refuses the add;
    ``sign_in_with=("google", "/path")`` has the sign-in page offer Google through the host, its button going
    to that one same-origin path (§38.6); the app's own OIDC client wins, and a bad path raises here;
    ``on_stop`` is what ``sys.stop`` asks for (§3.2): the host stops this app, never the process.
    Run it with ``broker.lifecycle.AppRunner``, which also drains it."""
    clock = clock or SystemClock()
    sign_in_with = _check_sign_in_with(sign_in_with)
    reset_owner = reset_owner or None
    port = cfg.port if port is None else port
    web_origin = web_origin or WebOrigin.local(port)
    state = BrokerState(
        paths=paths,
        cfg=cfg,
        port=port,
        peer_policy=peer_policy or default_peer_policy(cfg),
        test_mode=test_mode,
        clock=clock,
        info=BrokerInfo(
            port=port,
            test_mode=test_mode,
            home=str(paths.home),
            started_at=clock.now(),
            url=web_origin.origin + "/",
        ),
        login_tokens=LoginTokens(clock),
        web_origin=web_origin,
        sealer=Sealer(clock),
        used_challenges=UsedChallenges(clock),
        signin=SignInLimiter(clock),
        search_limiter=SearchLimiter(clock),
        agent_search_limiter=SearchLimiter(clock),
        oauth=oauth.OAuthState(clock),
        host=host or HostPolicy(),
        people_cap=people_cap,
        hosted_calls_on=hosted_calls is True,  # fails closed: only True keeps them on
        oidc_config=oidc_config,
        sign_in_with=sign_in_with,
    )
    if claim_out is not None:
        state.claim_out = claim_out
    state.shutdown_cb = on_stop
    state.claim_where = claim_where

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        paths.ensure()
        if cfg.review.agentsview:
            # a 0.2.0 key: /catchup never looks for agentsview (DESIGN.md §26); once per start
            log.warning(
                "config.toml: [review] agentsview is ignored since /catchup replaced /review;"
                " you can remove it"
            )
        if cfg.retired:
            log.warning(
                "config.toml: %s are ignored since agents connect over HTTPS (0.38.0); you can remove them",
                ", ".join(f"[{k.split('.')[0]}] {k.split('.')[1]}" for k in cfg.retired),
            )
        for section, asked, limit in waits_over_client_limit(cfg):
            log.warning(
                "config.toml: [%s] wait_cap_s = %d is more than its client allows; wait() is held to %d s"
                " (docs/USAGE.md)",
                section,
                asked,
                limit,
            )
        # Each resource's cleanup is registered as it is acquired (#1020), so a start that fails halfway
        # releases what it had (the database, the socket, the tasks) and one that ran tears down in the
        # reverse order: the calls and the MCP streams first, the store last.
        async with contextlib.AsyncExitStack() as stack:
            # SQLite's file (a version-1 database is migrated here, after a backup, §27.6), or Postgres (§4.4)
            opened = store_open.open_store(cfg.store_url, paths.db, clock)
            state.opened = opened
            state.store = opened.store
            stack.callback(_close_store, state)
            if opened.engine is None:  # the id names an archive's home, and only SQLite's is archived (§4.4)
                db.ensure_instance_id(opened.store.con)  # the home's immutable id, made once (§57.3)
            state.host.calls.register(state, state.store.count_open_meetings)
            stack.callback(state.host.calls.unregister, state)
            state.store.meta_set("passkey_rp_id", web_origin.hostname)
            # public rooms have members since schema 54: once, each person joins the rooms they had used (§63)
            joined = state.store.join_day_one()
            if joined:
                log.info("room members: %d joined from what they had opened, said or had an agent in", joined)
            state.listener_keys = listener_keys.ListenerKeys(state.store, clock)
            state.recovery = state.store.recover_on_start()
            if any(state.recovery.values()):
                log.warning("restart recovery: %s", state.recovery)
            state.sessions = Sessions(state.store)
            _owner_start(state, reset_owner)
            state.hub = Hub()
            stack.push_async_callback(_close_hub, state.hub)
            state.service = RoomService(state.store, state.hub, cfg, state.info, clock)
            state.service.open_calls_across_host = state.open_calls
            state.engine = Engine(
                state.store, clock, cfg, build_adapters(cfg), SinkRegistry(), test_mode=test_mode
            )
            # a rename in Settings (#114) outlives a restart, unless SWITCHBOARD_HUMAN_NAME sets the name
            saved = state.store.owner_name()
            if saved and not cfg.human_name_from_env and saved != cfg.human_name:
                state.set_human_name(saved)
            state.runner = Runner(state)
            stack.push_async_callback(state.runner.stop)
            state.agents = AgentService(state)
            state.boards = Boards(state)
            state.service.boards = state.boards
            state.room_board = RoomBoard(state)
            from switchboard.meeting.bridge import MeetingBridge
            from switchboard.meeting.hosted import HostedCalls

            state.meetings = MeetingBridge(state)
            state.service.meetings = state.meetings
            state.hosted_calls = HostedCalls(state)
            state.service.hosted_calls = state.hosted_calls
            from switchboard.meeting.talker import Talker

            state.talker = Talker(state)
            state.service.talker = state.talker
            state.talker.recover()  # a talker a crash left in a room is ended
            state.engine.voice_on = lambda room_id: (
                state.meetings.voice(room_id) or state.hosted_calls.voice(room_id)
            )
            state.meetings.recover()
            state.hub.set_board_source(state.boards.boards_named)
            from switchboard.files import Attachments, FolderStore

            state.attachments = Attachments(
                state.store, FolderStore(paths.files_dir), clock, cfg, web_origin.origin, state.hub
            )
            state.attachments.ensure()
            state.speech = SpeechFiles(
                paths.speech_dir, disk_room=lambda size: state.host.room_on_disk(paths.home, size)
            )
            state.backups = Backups(state)
            state.service.attachments = state.attachments
            state.engine.attachments = state.attachments
            state.files_swept = clock.now()
            state.attachments.sweep()
            state.service.delivery = state.agents
            if rpc:
                state.rpc = RpcServer(paths.sock, state)
                await state.rpc.start()
                # its handlers are joined here, after the tasks and before the runner and the store (#1020)
                stack.push_async_callback(state.rpc.stop)
            stack.push_async_callback(_cancel_tasks, state)
            if test_mode:
                _write_test_token(state)
            if state.claim is not None:
                _announce_claim(state)
                state.tasks.append(asyncio.create_task(_claim_loop(state)))
            state.tasks.append(asyncio.create_task(_maintenance(state)))
            state.tasks.append(asyncio.create_task(state.runner.run()))
            state.tasks.append(asyncio.create_task(state.hosted_calls.run()))
            state.notifier = webhook.Notifier(state)
            state.tasks.append(asyncio.create_task(state.notifier.run()))
            state.waker = routine_wake.Waker(state)
            state.engine.routine_wakes = state.waker.wakes  # a fire takes the parked notice's place (§49.17)
            state.service.routine_status = state.waker.status_of
            state.tasks.append(asyncio.create_task(state.waker.run()))
            stack.callback(_close_room_board, state)  # posts an open burst's notice, stops its timers
            # agents over HTTPS (§49.2): the MCP session manager, once everything it calls is up. Its open
            # streams end before the services they call; then the SessionEnds a DELETE left running finish
            if state.agent_http is not None:
                if state.agent_auth is not None:
                    stack.push_async_callback(state.agent_auth.join_ending)
                mcp_life = state.agent_http.lifespan(state.agent_http)
                await mcp_life.__aenter__()
                stack.push_async_callback(_leave_quietly, mcp_life)
            # first on the way out: end the waits, then a live call leaves the meeting (§52)
            stack.push_async_callback(_stop_services, state)
            log.info("broker up: pid %d port %d test_mode %s", os.getpid(), port, test_mode)
            yield
        log.info("broker stopped")

    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        swagger_ui_oauth2_redirect_url=None,
        lifespan=lifespan,
    )
    app.state.broker = state
    web.install(app, state)
    state.agent_http = agent_http.install(app, state)
    call_http.install(app, state)
    app.add_middleware(RestartGate, state=state)
    app.add_middleware(DrainGate, state=state)  # leases, and new work refused once draining (#1020)
    # Added last = outermost: SecurityHeaders wraps the guard's own 421/403 replies.
    app.add_middleware(HostOriginGuard, origin=web_origin)
    app.add_middleware(SecurityHeaders, origin=web_origin)
    return app


# ---------------------------------------------------------- teardown (#1020)
# Each is registered on the lifespan's exit stack as what it releases is acquired; they run in reverse.
async def _stop_services(state: BrokerState) -> None:
    """End the waits (§15), then a live call leaves before anything else is torn down (§52)."""
    state.begin_shutdown()  # also covers callers that drive the lifespan without AppRunner
    if state.backups is not None:
        await state.backups.close()
    for stop in (state.hosted_calls.shutdown, state.talker.shutdown):
        with contextlib.suppress(Exception):
            stop()
    with contextlib.suppress(Exception):
        await state.meetings.shutdown()


async def _leave_quietly(cm: Any) -> None:
    """Leave the MCP app's lifespan; an error on the way out must not stop the rest of the teardown."""
    with contextlib.suppress(Exception):
        await cm.__aexit__(None, None, None)


def _close_room_board(state: BrokerState) -> None:
    with contextlib.suppress(Exception):
        state.room_board.close()


async def _cancel_tasks(state: BrokerState) -> None:
    for t in state.tasks:
        t.cancel()
    for t in state.tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await t


async def _close_hub(hub: Hub) -> None:
    hub.close_all()
    await asyncio.sleep(0)  # let WS senders see their close sentinel


def _close_store(state: BrokerState) -> None:
    """Last: close the store (SQLite's WAL truncated first, or Postgres's pool closed); nothing uses the
    store after this."""
    state.opened.close()
    for f in (state.paths.test_login_token, state.paths.test_claim_link):
        with contextlib.suppress(FileNotFoundError):
            f.unlink()


def _write_test_file(p: Path, text: str) -> None:
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, p)


def _write_test_token(state: BrokerState) -> None:
    _write_test_file(state.paths.test_login_token, state.login_tokens.mint())


# ---------------------------------------------------------- the owner (§31)
def _owner_start(state: BrokerState, reset_owner: str | None) -> None:
    """At start: passkeys are on behind a public URL where they can work; the owner reset
    (``SWITCHBOARD_RESET_OWNER``) is applied once per value; and while there is no owner, a
    claim link is made (printed by the lifespan, then a fresh one every hour)."""
    origin = state.web_origin
    if origin.public:
        why = passkeys_unavailable(origin)
        if why:
            log.warning(
                "passkeys are off: %s. Sign in with `switchboard login` in the container's shell", why
            )
        else:
            state.webauthn = WebAuthn(origin)
        cfg = state.oidc_config
        if cfg is not None:
            state.oidc = oidc.OidcClient(cfg)
            log.info("sign-in with %s is on (client %s)", cfg.provider, cfg.client_id[:12])
    if reset_owner:
        applied = hashlib.sha256(reset_owner.encode("utf-8")).hexdigest()
        if state.store.reset_owner_applied() != applied:
            got = state.store.reset_owner(applied)
            log.warning(
                "owner reset (%s): %d passkey(s) and %d web session(s) deleted; this can't be undone",
                RESET_OWNER_ENV,
                got["passkeys"],
                got["sessions"],
            )
            state.store.add_event("login", data={"what": "owner_reset", **got})
    if origin.public and state.unclaimed():
        # passwords work wherever the broker is hosted; passkeys only where WebAuthn can (§32.4)
        state.claim = ClaimTokens(state.clock)


def _announce_claim(state: BrokerState) -> None:
    """One line to ``claim_out`` (the daemon prints it on stdout, the container's log, which a
    deploy tool shows): the admin's one-time
    password (§32.4), and the same as a link, the password after ``#`` so no server ever
    receives it in a URL. Never through the log (``broker.log`` keeps no secrets); in test
    mode the link also goes to ``run/test-claim-link``, for the suite."""
    claim = state.claim
    if claim is None:
        return
    token = claim.mint()
    origin = state.web_origin.origin
    url = f"{origin}/setup#t={token}"
    minutes = int(claim.ttl_s // 60)
    state.claim_out(
        f"switchboard isn't set up yet. Sign in at {origin} as admin with the one-time password {token}"
        f" (it works once, for {minutes} min), then choose your own password or passkey."
        f" Or open {url}"
    )
    if state.test_mode:
        _write_test_file(state.paths.test_claim_link, url)
    log.warning(
        "no admin yet: a one-time password %s (it works once, for %d min; a new one each time"
        " it expires, until someone signs in with it)",
        f"is {state.claim_where}" if state.claim_where else "was announced",
        minutes,
    )


async def _claim_loop(state: BrokerState) -> None:
    """A fresh claim link every ``CLAIM_TTL_S`` while the broker stays unclaimed: a read-only
    role in a deploy tool can read logs but usually can't restart pods (§31.3). A host's
    ``fresh_claim`` starts the hour again, so its line isn't replaced before it expires."""
    renewed = state.claim_renewed
    while True:
        try:
            await asyncio.wait_for(renewed.wait(), CLAIM_TTL_S)
        except TimeoutError:
            if state.claim is None:
                return
            _announce_claim(state)
        else:
            renewed.clear()
            if state.claim is None:
                return


async def _maintenance(state: BrokerState) -> None:
    """Every 60 s: WAL checkpoint, session purge, stale WebSockets."""
    while True:
        await asyncio.sleep(MAINTENANCE_S)
        try:
            state.store.checkpoint()  # SQLite's WAL; nothing on Postgres
            state.store.web_session_purge()
            state.store.say_key_purge()
            state.login_tokens.purge()
            state.used_challenges.purge()
            now = state.clock.now()
            for k in [k for k, t in state.passkey_checks.items() if now - t > FRESH_CHECK_S]:
                del state.passkey_checks[k]
            for k in [k for k, t in state.claim_grace.items() if t <= now]:
                del state.claim_grace[k]
            if state.attachments is not None and state.clock.now() - state.files_swept >= 3600:
                state.attachments.sweep()
                state.files_swept = state.clock.now()
            for sub in list(state.hub.subs):
                if (
                    isinstance(sub, WsSubscriber)
                    and sub.sid_hash
                    and not state.store.web_session_valid(sub.sid_hash)
                ):
                    state.hub.remove(sub)
        except Exception:
            log.exception("maintenance failed")
