"""UDS JSON-lines RPC server (DESIGN.md §5.1, §5.2).

- One JSON object per line, at most 1 MiB. Requests ``{"id", "method", "params"}``;
  responses ``{"id", "result"}`` or ``{"id", "error": {"code", "message"}}``;
  pushes ``{"push": kind, "data": {...}}``.
- Peers with another uid are dropped at accept. Pids come from the kernel.
- Roles: anon < human_cli < human (see peer.PeerPolicy). The socket is for the CLI and for tests:
  every agent reaches the broker at ``/mcp`` with an agent token (§49), so there is no method for an
  agent here (the ``mcp.*``, ``agent.*`` and ``hook.*`` methods of earlier releases were retired in
  0.38.0, #385).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import socket
import stat
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard import __version__
from switchboard.broker.commands import Actor
from switchboard.broker.hub import Subscriber
from switchboard.broker.peer import Peer, PeerPolicy
from switchboard.broker.service import ServiceError
from switchboard.models import LOCAL_HOST
from switchboard.redact import notice as redact_notice

if TYPE_CHECKING:  # pragma: no cover
    from switchboard.broker.app import BrokerState

log = logging.getLogger("switchboard.rpc")

MAX_LINE = 1 << 20
# how long stop() waits for a handler in flight before it cancels it
STOP_JOIN_S = 5.0
ERROR_CODES = frozenset(
    {
        "bad_request",
        "unauthorized",
        "forbidden",
        "not_found",
        "not_member",
        "name_taken",
        "name_reserved",
        "kicked",
        "paused",
        "internal",
        "conflict",
    }
)


class RpcError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code if code in ERROR_CODES else "internal"
        self.message = message


Handler = Callable[["Conn", dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class MethodSpec:
    role: str  # anon | human_cli | human | login (human_cli + TTY)
    handler: Handler
    long_poll: bool = False


class Conn:
    _ids = itertools.count(1)
    # a connection to this broker's own socket: its peer is a process on this machine
    host = LOCAL_HOST

    def __init__(self, server: "RpcServer", writer: asyncio.StreamWriter, peer: Peer):
        self.id = next(self._ids)
        self.server = server
        self.writer = writer
        self.peer = peer
        self.out: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=5000)
        self.closed = False
        self.tails: list[TailSubscriber] = []

    def send(self, obj: dict[str, Any]) -> None:
        if self.closed:
            return
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        try:
            self.out.put_nowait(line)
        except asyncio.QueueFull:
            log.warning("conn %d: output queue full; closing", self.id)
            self.close()

    def push(self, kind: str, data: dict[str, Any]) -> None:
        self.send({"push": kind, "data": data})

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                self.out.put_nowait(None)
            except asyncio.QueueFull:
                pass

    async def run_writer(self) -> None:
        try:
            while True:
                line = await self.out.get()
                if line is None:
                    break
                self.writer.write(line)
                await self.writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self.closed = True
            try:
                self.writer.close()
            except Exception:
                pass


class TailSubscriber(Subscriber):
    """A ``room.tail`` subscription living on an RPC connection."""

    kinds = frozenset({"msg", "notice"})

    def __init__(self, conn: Conn, room: str):
        super().__init__()
        self.conn = conn
        self.rooms = {room}

    def format(self, kind: str, room: str | None, data: dict[str, Any]) -> Any:
        return (kind, room, data)

    def offer(self, item: Any) -> bool:  # write straight into the connection queue
        if self.closed or self.conn.closed:
            self.closed = True
            return False
        kind, room, data = item
        push = "message" if kind == "msg" else kind
        self.conn.push(push, {"room": room, **data})
        return True


class RpcServer:
    def __init__(self, path: Path, state: "BrokerState"):
        self.path = Path(path)
        self.state = state
        self.policy: PeerPolicy = state.peer_policy
        self.methods: dict[str, MethodSpec] = build_methods(state)
        self._server: asyncio.base_events.Server | None = None
        self.conns: set[Conn] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        # each connection's own task, where its handlers run: stop() joins them before the store closes
        self._handlers: set[asyncio.Task[Any]] = set()

    async def start(self) -> None:
        p = self.path
        if p.exists() or p.is_symlink():
            st = os.lstat(p)
            if not stat.S_ISSOCK(st.st_mode):
                raise RuntimeError(f"{p} exists and is not a socket")
            if _socket_alive(p):
                raise RuntimeError(f"another broker is listening on {p}")
            p.unlink()
        old = os.umask(0o077)
        try:
            self._server = await asyncio.start_unix_server(self._handle, path=str(p), limit=MAX_LINE + 1)
        finally:
            os.umask(old)
        os.chmod(p, 0o600)

    async def stop(self, timeout: float | None = None) -> None:
        """Stop listening and close every connection; then wait for the handlers still running, up to
        ``timeout``, and cancel what is left and wait for that, so no handler reaches the store after
        the lifespan closes it (#1020)."""
        if self._server is not None:
            self._server.close()
        for c in list(self.conns):
            c.close()
        for t in list(self._tasks):
            t.cancel()
        timeout = STOP_JOIN_S if timeout is None else timeout
        running = [t for t in (*self._handlers, *self._tasks) if t is not asyncio.current_task()]
        if running:
            _, late = await asyncio.wait(running, timeout=timeout)
            for t in late:
                t.cancel()
            if late:
                log.warning("rpc: %d handler(s) still running at stop; cancelled", len(late))
                await asyncio.wait(late, timeout=timeout)
        if self._server is not None:
            try:
                await asyncio.wait_for(self._server.wait_closed(), 2.0)
            except (asyncio.TimeoutError, Exception):
                pass
        try:
            if self.path.exists() and stat.S_ISSOCK(os.lstat(self.path).st_mode):
                self.path.unlink()
        except OSError:
            pass

    # ----------------------------------------------------------- connection
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock: socket.socket | None = writer.get_extra_info("socket")
        peer = Peer.from_socket(sock)
        if peer.uid != os.getuid():
            log.warning("refused UDS peer with uid %s", peer.uid)
            writer.close()
            return
        conn = Conn(self, writer, peer)
        self.conns.add(conn)
        me = asyncio.current_task()
        if me is not None:
            self._handlers.add(me)
            me.add_done_callback(self._handlers.discard)
        wtask = asyncio.create_task(conn.run_writer())
        try:
            while not conn.closed:
                try:
                    line = await reader.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    conn.send({"id": None, "error": {"code": "bad_request", "message": "line too long"}})
                    break
                except ConnectionError:
                    break
                if not line:
                    break
                if not line.strip():
                    continue
                await self._dispatch(conn, line)
        finally:
            for t in conn.tails:
                self.state.hub.remove(t)
            conn.close()
            self.conns.discard(conn)
            try:
                await asyncio.wait_for(wtask, 2.0)
            except (asyncio.TimeoutError, Exception):
                wtask.cancel()

    async def _dispatch(self, conn: Conn, line: bytes) -> None:
        try:
            req = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            conn.send({"id": None, "error": {"code": "bad_request", "message": "invalid JSON"}})
            return
        await self._dispatch_obj(conn, req)

    async def _dispatch_obj(self, conn: Conn, req: Any) -> None:
        rid: Any = None
        try:
            if not isinstance(req, dict):
                raise RpcError("bad_request", "request must be an object")
            rid = req.get("id")
            if not isinstance(rid, int) or isinstance(rid, bool):
                raise RpcError("bad_request", "id must be an integer")
            method = req.get("method")
            params = req.get("params", {})
            params = {} if params is None else params
            if not isinstance(method, str) or not isinstance(params, dict):
                raise RpcError("bad_request", "method must be a string and params an object")
            spec = self.methods.get(method)
            if spec is None:
                raise RpcError("not_found", f"unknown method {method}")
            self._authorize(conn, spec.role, method)
        except RpcError as e:
            conn.send({"id": rid, "error": {"code": e.code, "message": e.message}})
            return
        if spec.long_poll:
            t = asyncio.create_task(self._run(conn, rid, method, spec, params))
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)
        else:
            await self._run(conn, rid, method, spec, params)

    async def _run(self, conn: Conn, rid: int, method: str, spec: MethodSpec, params: dict[str, Any]) -> None:
        try:
            result = await spec.handler(conn, params)
            conn.send({"id": rid, "result": result})
        except RpcError as e:
            conn.send({"id": rid, "error": {"code": e.code, "message": e.message}})
        except ServiceError as e:
            code = e.code if e.code in ERROR_CODES else "bad_request"
            conn.send({"id": rid, "error": {"code": code, "message": e.message}})
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("rpc %s failed", method)
            conn.send({"id": rid, "error": {"code": "internal", "message": "internal error"}})

    def _authorize(self, conn: Conn, role: str, method: str) -> None:
        if role == "anon":
            return
        pol, peer = self.policy, conn.peer
        if role == "human_cli":
            if pol.human_allowed(peer) or pol.human_cli_allowed(peer):
                return
            why = pol.refusal(peer)  # the SSH rules name their reason (§27.5.7)
            if why:
                raise RpcError("forbidden", f"{method} {why}")
            raise RpcError(
                "forbidden",
                f"{method} must come from your own terminal (not from an agent's shell;"
                " every process above the caller must be visible and none may be an agent)",
            )
        if role == "human":
            if pol.human_allowed(peer):
                return
            raise RpcError("forbidden", f"{method} needs your web session: use the switchboard web UI")
        if role == "login":
            if pol.login_allowed(peer):
                return
            why = pol.refusal(peer)
            if why:
                raise RpcError("forbidden", f"{method} {why}")
            if method == "human.login_link":
                raise RpcError(
                    "forbidden",
                    "login links are only issued to a terminal you typed in: run `switchboard login` there",
                )
            raise RpcError(
                "forbidden",
                f"{method} must come from a terminal you typed in (not an agent's shell,"
                " nor a script without a terminal)",
            )
        raise RpcError("forbidden", f"{method}: role {role} not available")


def _socket_alive(p: Path) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(str(p))
        return True
    except OSError:
        return False
    finally:
        s.close()


# ---------------------------------------------------------------------------
# METHODS (§5.2): sys.*, room.*, human.*.
# ---------------------------------------------------------------------------
def _str(params: dict[str, Any], key: str) -> str:
    v = params.get(key)
    if not isinstance(v, str) or not v:
        raise RpcError("bad_request", f"{key} is required")
    return v


def _opt_int(params: dict[str, Any], key: str, default: int | None = None) -> int | None:
    v = params.get(key, default)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise RpcError("bad_request", f"{key} must be an integer")
    return v


def build_methods(state: "BrokerState") -> dict[str, MethodSpec]:
    svc = lambda: state.service  # noqa: E731  (service exists once the lifespan runs)

    def actor_for(conn: Conn) -> Actor:
        pol = state.peer_policy
        role = "human" if pol.human_allowed(conn.peer) else "human_cli"
        return Actor(role=role, via="cli", chain=pol.describe(conn.peer))

    async def sys_ping(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        return {
            "version": __version__,
            "pid": state.info.pid,
            "port": state.info.port,
            "url": state.info.url,
            "test_mode": state.test_mode,
        }

    async def sys_status(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        return svc().status()

    async def sys_stop(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        # the host's stop callback (§3.2): the daemon's ends the process; an embedding host stops this app
        log.warning("stop requested over the UDS by pid %s", conn.peer.pid)
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, state.request_shutdown)
        return {}

    async def room_list(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        # ``closed: true``: the closed rooms instead (switchboard rooms --closed, §28.4)
        n = state.store.count_closed_rooms()
        if p.get("closed") is True:
            return {"rooms": svc().closed_room_dicts(), "closed": n}
        return {"rooms": svc().rooms(), "closed": n}

    async def room_who(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        room = svc().room(_str(p, "room"))
        members = svc().members(room.name)
        # session handles (§26) only for a caller that passes the human_cli check (`switchboard
        # who` in the human's terminal), never for an agent's shell or the agents' who()
        pol = state.peer_policy
        if pol.human_allowed(conn.peer) or pol.human_cli_allowed(conn.peer):
            handles = svc().session_handles(room)
            for m in members:
                if m["name"] in handles:
                    m["session"] = handles[m["name"]]
        return {
            "room": room.name,
            "human": state.cfg.human_name,
            "members": members,
            "settings": svc().settings(room),
        }

    async def room_history(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        room = svc().room(_str(p, "room"))
        after = _opt_int(p, "after")
        limit = _opt_int(p, "limit", 100) or 100
        return {"room": room.name, "messages": svc().history(room.name, after, limit)}

    async def room_tail(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        room = svc().room(_str(p, "room"))
        after = _opt_int(p, "after")
        limit = _opt_int(p, "limit", 20)
        limit = 20 if limit is None else max(0, limit)
        follow = p.get("follow", True) is not False
        # Backlog and subscription in the same loop step: no gap, no duplicate.
        limit = min(limit, 999)
        more = False
        if not limit:
            rows = []
        elif after is None:
            rows = state.store.history(room.id, None, limit)  # the newest ``limit``
        else:
            rows = state.store.history(room.id, after, limit + 1)  # the oldest after ``after``
            more = len(rows) > limit
            rows = rows[:limit]
        backlog = svc().message_frames(rows)
        if follow:
            sub = TailSubscriber(conn, room.name)
            conn.tails.append(sub)
            state.hub.add(sub)
        # ``more``: page on with room.history(after=last id); pushes that arrive
        # meanwhile overlap by id and are de-duplicated by the client.
        return {"room": room.name, "messages": backlog, "following": follow, "more": more}

    async def room_create(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        room = svc().create_room(_str(p, "name"))
        return {"room": svc().room_dict(room)}

    async def room_rules(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        ref = _str(p, "room")
        if "text" in p:
            room = svc().set_room_rules(ref, p["text"], state.cfg.human_name)
        else:
            room = svc().room(ref)
        return {"room": room.name, "rules": room.rules_text}

    async def human_say(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        removed: list[str] = []
        msg = svc().human_say(_str(p, "room"), _str(p, "text"), via="cli", redacted=removed)
        return {"id": msg.id, **({"redacted": removed, "note": redact_notice(removed)} if removed else {})}

    async def human_command(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        return svc().command(_str(p, "room"), _str(p, "text"), actor_for(conn))

    async def room_delete(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        # §28.6: {room, dry_run: true} -> the plan; {room, room_id, name, created_at} (the
        # plan's pin) -> backup, then delete. Synchronous: nothing awaits between the two.
        ref = _str(p, "room")
        dry_run = p.get("dry_run") is True
        room_id = _opt_int(p, "room_id")
        name = p.get("name")
        created_at = p.get("created_at")
        if not dry_run and (
            room_id is None
            or not isinstance(name, str)
            or isinstance(created_at, bool)
            or not isinstance(created_at, (int, float))
        ):
            raise RpcError("bad_request", "room_id, name and created_at are required: run the plan first")
        return svc().delete_room(
            ref,
            dry_run=dry_run,
            room_id=room_id,
            db_path=state.paths.db,
            chain=state.peer_policy.describe(conn.peer),
            name=None if dry_run else name,
            created_at=None if dry_run else created_at,
        )

    async def human_login_link(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        token = state.login_tokens.mint()
        chain = state.peer_policy.describe(conn.peer)
        state.store.add_event("login", data={"what": "link", "via": "cli"})
        state.hub.notice(None, "warn", f"a login link was issued via cli ({chain})")
        return {"url": f"{state.base_url}/login?t={token}", "expires_in_s": state.login_tokens.ttl_s}

    async def human_logout_all(conn: Conn, p: dict[str, Any]) -> dict[str, Any]:
        n = state.sessions.revoke_all()
        state.hub.close_sessions(None)
        state.store.add_event("login", data={"what": "logout_all", "via": "cli", "revoked": n})
        return {"revoked": n}

    return {
        "sys.ping": MethodSpec("anon", sys_ping),
        "sys.status": MethodSpec("anon", sys_status),
        "sys.stop": MethodSpec("human_cli", sys_stop),
        "room.list": MethodSpec("anon", room_list),
        "room.who": MethodSpec("anon", room_who),
        "room.history": MethodSpec("anon", room_history),
        "room.tail": MethodSpec("anon", room_tail),
        "room.create": MethodSpec("human", room_create),
        "room.rules": MethodSpec("human_cli", room_rules),
        # human plus a terminal you typed in (§28.6)
        "room.delete": MethodSpec("login", room_delete),
        "human.say": MethodSpec("human_cli", human_say),
        "human.command": MethodSpec("human_cli", human_command),
        "human.login_link": MethodSpec("login", human_login_link),
        "human.logout_all": MethodSpec("human_cli", human_logout_all),
    }
