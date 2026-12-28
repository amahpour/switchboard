"""Web auth (DESIGN.md §5.4): one-time login links, cookie sessions, Host/Origin guard.

- Login tokens are 32 random bytes, live 300 s, work once, and exist only in memory.
- Sessions are stored as sha256(sid); they slide to 12 h on every request.
- ``HostOriginGuard`` is pure ASGI so it covers WebSocket scopes too.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import secrets
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from switchboard.clock import Clock, SystemClock
from switchboard.store import Store

COOKIE_NAME = "switchboard_session"
SESSION_TTL_S = 12 * 3600
LOGIN_TTL_S = 300
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
UI_HOST = "switchboard.localhost"
# paths a platform's health checker may GET without the UI's Host (it probes the container's own
# address): they answer "ok" and nothing else (/readyz also reads the database, §30.3)
OPEN_PATHS = frozenset({"/healthz", "/readyz"})
# agents over HTTPS (DESIGN.md §49.2): an agent token authenticates them, never a cookie, and the
# route itself (``agent_http.AgentAuth``) refuses any request that has an Origin, so a browser can't
# call it at all; its Host is checked as everywhere
AGENT_PATHS = frozenset(
    {
        "/mcp",
        "/mcp/listen",
        "/mcp/session",
        "/mcp/pretool",
        "/mcp/event",
        "/mcp/status",
        # a hosted call (§54, #623; the maintainer's yes, 2026-11-05): the script registers it with what the
        # plugin's scripts already present, and its relay pushes and polls with a key of its own
        "/mcp/meeting/host",
        "/mcp/meeting/push",
        "/mcp/meeting/speech",
        "/mcp/meeting/snapshot",
        "/mcp/meeting/leave",
    }
)
# signing an agent in through the browser (DESIGN.md §49.9, #386): the two OAuth routes a coding agent
# calls itself, a client registering and a code swapped for a token. A program sends no Origin, so the
# page's Origin rule can't apply; instead both refuse any request that has one (a browser's script
# always does) and read no cookie. The consent page's own routes (``/oauth/authorize``,
# ``/api/oauth/*``) are ordinary web routes, with the full rule.
OAUTH_PATHS = frozenset({"/oauth/register", "/oauth/token"})
# one-time file upload (DESIGN.md §53): the token in the path is the capability, and curl sends no
# Origin. A browser always does, so a page cannot use the link.
_UPLOAD_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,128}")
_DNS_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


class LoginTokens:
    """One-time login tokens, in memory only."""

    def __init__(self, clock: Clock | None = None, ttl_s: float = LOGIN_TTL_S):
        self.clock = clock or SystemClock()
        self.ttl_s = ttl_s
        # sha256(token) -> (expiry, whose: a person's id, None for the owner)
        self._tokens: dict[str, tuple[float, int | None]] = {}

    def mint(self, person_id: int | None = None) -> str:
        """A one-time link token, for the owner (``None``) or for a person (§38.6, #1098). Only code
        calls this: no route mints one, so a host that already holds the database gains nothing."""
        self.purge()
        tok = secrets.token_urlsafe(32)
        self._tokens[sha256_hex(tok)] = (self.clock.now() + self.ttl_s, person_id)
        return tok

    def redeem(self, token: str | None) -> tuple[bool, int | None]:
        """Use a token up: ``(True, whose)`` once, while it lives; ``(False, None)`` otherwise."""
        if not token or len(token) > 256:
            return False, None
        got = self._tokens.pop(sha256_hex(token), None)
        if got is None or got[0] <= self.clock.now():
            return False, None
        return True, got[1]

    def consume(self, token: str | None) -> bool:
        return self.redeem(token)[0]

    def purge(self) -> None:
        now = self.clock.now()
        for k in [k for k, (exp, _) in self._tokens.items() if exp <= now]:
            del self._tokens[k]

    def __len__(self) -> int:
        return len(self._tokens)


class Sessions:
    """Web sessions persisted as sha256(sid) with a sliding 12 h expiry."""

    def __init__(self, store: Store, ttl_s: float = SESSION_TTL_S):
        self.store = store
        self.ttl_s = ttl_s

    def create(self, via: str = "login-link", person_id: int | None = None) -> str:
        """A new session; ``via`` says how it was made (``login-link``, ``claim``,
        ``passkey:<name>``, ``password``, ``one-time``), for the later sessions list (§31.2);
        ``person_id`` whose it is (None: the owner, §32.2)."""
        sid = secrets.token_urlsafe(32)
        self.store.web_session_create(sha256_hex(sid), self.ttl_s, via, person_id)
        return sid

    def check(self, sid: str | None) -> str | None:
        """Return the session's id hash if valid (and slide it), else None."""
        if not sid or len(sid) > 256:
            return None
        h = sha256_hex(sid)
        return h if self.store.web_session_touch(h, self.ttl_s) else None

    def revoke(self, sid: str | None) -> int:
        if not sid:
            return 0
        return self.store.web_session_delete(sha256_hex(sid))

    def revoke_all(self) -> int:
        return self.store.web_session_delete_all()


def _header(scope: Scope, name: bytes) -> str | None:
    for k, v in scope.get("headers") or ():
        if k.lower() == name:
            return v.decode("latin-1")
    return None


@dataclass(frozen=True)
class WebOrigin:
    """Where browsers reach the web UI (DESIGN.md §30): the ``Host`` they send, the ``Origin``
    of their requests, and whether it is https (then the session cookie is ``Secure`` and the
    WebSocket is ``wss``). By default it is ``http://switchboard.localhost:<port>``; with
    ``--public-url`` it is that URL, served behind a proxy that terminates TLS."""

    scheme: str
    host: str  # as browsers send it in Host: the name, and the port when it isn't the default
    # a public URL (``--public-url``, a hosted broker: §30, §31) rather than the local default
    public: bool = False

    @classmethod
    def local(cls, port: int) -> WebOrigin:
        return cls("http", f"{UI_HOST}:{port}")

    @classmethod
    def parse(cls, url: str) -> WebOrigin:
        """A public URL, which must be an origin only: ``https://<name>[:<port>]``. Plain http
        is accepted only for a local test host (localhost, ``*.localhost``, ``*.test``, 127.0.0.1),
        never for a name other machines use: the session cookie and sign-in links would cross
        the network in the clear."""
        try:
            u = urllib.parse.urlsplit(url.strip())
            port = u.port
        except ValueError as e:
            raise ValueError(f"not a URL: {e}") from None
        if u.scheme not in ("http", "https"):
            raise ValueError("it must start with https:// (or http:// for a local test host)")
        if u.username or u.password or u.query or u.fragment or u.path not in ("", "/"):
            raise ValueError("it is an origin only: the scheme, the host and a port if needed, no path")
        name = (u.hostname or "").lower()
        if not name or not (_DNS_NAME_RE.fullmatch(name) or _is_ipv4(name)):
            raise ValueError("its host must be a DNS name or an IPv4 address")
        if port == 0:
            raise ValueError("port 0 is not an address browsers can use")
        if u.scheme == "http" and not _local_test_host(name):
            raise ValueError(
                "plain http:// is only for a local test host; use https:// behind a proxy that terminates TLS"
            )
        default = 443 if u.scheme == "https" else 80
        return cls(u.scheme, name if port in (None, default) else f"{name}:{port}", True)

    @property
    def origin(self) -> str:
        return f"{self.scheme}://{self.host}"

    @property
    def ws(self) -> str:
        return f"{'wss' if self.scheme == 'https' else 'ws'}://{self.host}"

    @property
    def secure(self) -> bool:
        return self.scheme == "https"

    @property
    def hostname(self) -> str:
        """The host without its port: WebAuthn's relying-party id (§31.3)."""
        return self.host.rsplit(":", 1)[0] if ":" in self.host else self.host

    def secure_context(self) -> bool:
        """Whether browsers treat this origin as a secure context, which WebAuthn needs:
        https, or plain http only on ``localhost`` and ``*.localhost`` (not ``*.test``, not
        an address)."""
        if self.scheme == "https":
            return True
        name = self.hostname
        return name == "localhost" or name.endswith(".localhost")


def _is_ipv4(name: str) -> bool:
    try:
        ipaddress.IPv4Address(name)
    except ValueError:
        return False
    return True


def _local_test_host(name: str) -> bool:
    return name in ("localhost", "127.0.0.1") or name.endswith((".localhost", ".test"))


def upload_path(path: str | None) -> bool:
    """``PUT /api/upload/<token>``: the token is the capability, so the page's Origin rule does not apply."""
    if not path or not path.startswith("/api/upload/"):
        return False
    return _UPLOAD_TOKEN.fullmatch(path.removeprefix("/api/upload/")) is not None


def csp(origin: WebOrigin, *, inline_styles: bool = False) -> str:
    style = "style-src 'self' 'unsafe-inline'" if inline_styles else "style-src 'self'"
    return (
        f"default-src 'self'; script-src 'self'; {style}; "
        f"connect-src 'self' {origin.ws}; img-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )


def app_csp(origin: WebOrigin) -> str:
    """The signed-in app page's CSP (DESIGN.md §33): the one page that draws ```mermaid
    diagrams, whose styles are inline (diagram.js keeps each drawing's styles in a shadow root
    of its own). Scripts stay 'self' only; every other response keeps ``csp``."""
    return csp(origin, inline_styles=True)


# The maintainer approved these exceptions for this document only (#671, DESIGN §56.8).
BOARD_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data: blob:; worker-src 'self' blob:; font-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'self'; form-action 'none'"
)


# The speech worker's own CSP (DESIGN §65.2, #1259), on its script's response alone: a worker keeps the
# policy it was served with, so the page that starts it still may not compile WebAssembly. The maintainer
# approved this one exception. It reads scripts and files from this address and nothing else.
SPEECH_CSP = (
    "default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)


class SecurityHeaders:
    """Adds CSP, nosniff, no-referrer (and a few friends) to every HTTP response."""

    def __init__(self, app: ASGIApp, origin: WebOrigin):
        self.app = app
        self.headers = [
            (b"content-security-policy", csp(origin).encode()),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"),
            (b"x-frame-options", b"DENY"),
            (b"cross-origin-opener-policy", b"same-origin"),
            (b"cross-origin-resource-policy", b"same-origin"),
        ]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                existing = {k.lower() for k, _ in message.get("headers", [])}
                extra = [(k, v) for k, v in self.headers if k not in existing]
                message = {**message, "headers": list(message.get("headers", [])) + extra}
            await send(message)

        await self.app(scope, receive, send_with_headers)


class HostOriginGuard:
    """Pure ASGI guard for http and websocket scopes.

    - ``Host`` must be exactly the UI's (``switchboard.localhost:<port>``, or the public URL's
      host), else 421 (http) or a handshake refused with close code 1008, which the server
      sends as 403 (websocket). The one exception is a GET or HEAD of ``OPEN_PATHS``
      (``/healthz``, ``/readyz``), which a platform's health checker sends to the container's own address.
    - Unsafe http methods also need ``Origin`` to be the UI's origin and ``X-Switchboard: 1``,
      else 403. (The session cookie is checked by routes.) The exceptions are ``AGENT_PATHS``
      (``/mcp``, ``/mcp/listen``, ``/mcp/session`` and the command hooks'), which an agent token
      authenticates, and ``OAUTH_PATHS`` (a client registering and a code swapped for a token,
      §49.9): they refuse any request that has an Origin.
    """

    def __init__(self, app: ASGIApp, origin: WebOrigin):
        self.app = app
        self.host = origin.host
        self.origin = origin.origin

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host = _header(scope, b"host")
        health = (
            kind == "http"
            and scope.get("path") in OPEN_PATHS
            and scope.get("method", "GET").upper() in ("GET", "HEAD")
        )
        if host != self.host and not health:
            if kind == "http":
                await _plain(send, 421, f"open {self.origin}/\n")
            else:
                await _refuse_ws(scope, send, 421, f"open {self.origin}/\n")  # -> 403
            return
        upload = kind == "http" and upload_path(scope.get("path"))
        if upload and _header(scope, b"origin"):
            await _json(send, 403, {"error": "forbidden", "message": "bad origin"})
            return
        if (
            kind == "http"
            and scope.get("method", "GET").upper() in UNSAFE_METHODS
            and scope.get("path") not in AGENT_PATHS
            and scope.get("path") not in OAUTH_PATHS
            and not upload
        ):
            if _header(scope, b"origin") != self.origin or _header(scope, b"x-switchboard") != "1":
                await _json(send, 403, {"error": "forbidden", "message": "bad origin"})
                return
        await self.app(scope, receive, send)


async def _plain(send: Send, status: int, text: str) -> None:
    body = text.encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _json(send: Send, status: int, data: dict[str, Any]) -> None:
    body = json.dumps(data).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _refuse_ws(scope: Scope, send: Send, status: int, text: str) -> None:
    """Refuse a WebSocket handshake by closing with 1008 before accept (HTTP 403).

    Not the ``websocket.http.response`` denial extension: uvicorn 0.53's sansio
    WebSocket implementation logs a spurious ERROR after sending one.
    """
    await send({"type": "websocket.close", "code": 1008})
