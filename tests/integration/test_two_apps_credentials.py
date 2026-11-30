"""Two apps in one process can't use each other's credentials (DESIGN.md §3.4, #1023, closes #1017).

A host runs two brokers in one process, the way a program that embeds switchboard does: one event loop,
each app driven by its own ``AppRunner`` behind its own uvicorn (lifespan off), each with its own home and
``https://`` origin, and one ``HostPolicy`` between them. Both homes are seeded by the same steps, so room
1, the owner, person 1 (bob), agent token 1, participant 1, membership 1, batch 1 and the rest exist in
both: a credential that is only an id, or one checked against the wrong home's rows or a key shared by
the process, would then get through, and these tests see it.

Every credential is minted the normal way on each app and presented to the other with that app's own Host
and Origin, so its host guard passes and only the credential is on trial. Each is refused: no 2xx (or the
route's own sign of success), nothing written to the other's store, and the same answer as a made-up
credential of the same shape (no hint of whether the first app has it). Then each is presented to its own
app and works, so the cross check isn't passing because everything is refused. Then both apps stop and
start again in the same process (a new app on each home, as a host restarts one) and it all holds again:
the credentials a home keeps (in its database) still work on their own app, still fail on the other, and
the ones kept in memory are minted again and behave the same.

``CASES`` is the matrix, one row a credential: how it is minted and how it is presented. A credential added
later is one row.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import socket
import threading
import urllib.parse
import uuid
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pg_suite
import pytest
import tmp_homes
import uvicorn
from conftest import make_tmp_home
from fakes.fake_authenticator import SoftAuthenticator
from fakes.fake_oidc import CLIENT_ID, CLIENT_SECRET, FakeIssuer
from pg_suite import raw
from test_agents_http import Codex, sse_result
from test_agents_http_claude import HOOK
from test_listener_keys import SignedIn
from test_oauth_signin import Agent, code_of
from test_passkeys import Browser
from test_people import ADMIN_PW, BOB_PW, signin
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect as ws_open

from switchboard.broker import oidc
from switchboard.broker.app import create_app
from switchboard.broker.auth import WebOrigin
from switchboard.broker.daemon import loopback_listener
from switchboard.broker.host import HostPolicy
from switchboard.broker.lifecycle import AppRunner
from switchboard.broker.peer import AllowAllHumans
from switchboard.config import Config, MeetingCfg
from switchboard.mcp.client import call_sync
from switchboard.meeting import keys
from switchboard.paths import Paths

ACME, GLOBEX = "https://acme.example.com", "https://globex.example.com"
SESSION = "00000000-0000-4000-8000-00000000e001"  # claude-1's Claude Code session, the same in both homes
THREAD = "00000000-0000-4000-8000-00000000e0a1"  # a Codex thread
DRAIN_S = 5.0
URLSAFE = 32  # a session cookie, a login token, an OAuth code and the like: 32 bytes, url-safe


def made_up(prefix: str = "", n: int = URLSAFE) -> str:
    return prefix + secrets.token_urlsafe(n)


# ------------------------------------------------------------------------------------------------- the host
class Side:
    """One of the two brokers the host runs: its home, its origin and, while it runs, its app. It answers
    the few things the shared test clients (``Codex``, ``Claude``, ``Browser``) ask of a broker: ``base``
    (the loopback address they connect to), ``port`` and ``on_loop``. Every client is aimed at the
    loopback and names this app's public host, as a proxy in front of it would."""

    def __init__(self, host: TwoApps, name: str, origin: str) -> None:
        self.twin, self.name, self.origin = host, name, origin
        self.host = urllib.parse.urlsplit(origin).netloc
        self.home = make_tmp_home()
        self.paths = Paths.from_home(self.home)
        self.port = 0
        self.app: Any = None
        self.runner: AppRunner | None = None
        self.server: uvicorn.Server | None = None
        self.serving: asyncio.Task[None] | None = None
        self.claims: list[str] = []  # the lines with the admin's one-time password, from claim_out
        # what the seeding left on this home, used by the cases
        self.admin: Browser | None = None
        self.token = ""  # the owner's agent token, made at Settings > Agents
        self.listener_key = "sbl_" + secrets.token_hex(32)  # claude-1's helper's key (§49.11)
        self.call_key = ""  # the open hosted call's key (§54)
        self.claude: SignedIn | None = None
        self.codex: Codex | None = None  # one Codex process, whose threads join as "planner"
        self.planner_code: str | None = None  # the newest join code of the "planner" name
        self.clients: list[Any] = []

    # -- the shared clients' view of a broker
    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def state(self) -> Any:
        return self.app.state.broker

    def on_loop(self, fn: Callable[..., Any], *args: Any, timeout: float = 30) -> Any:
        return self.twin.on_loop(fn, *args, timeout=timeout)

    def aim(self, client: Any) -> Any:
        """Point a shared test client (anything with an ``httpx.Client`` at ``.c``) at this app."""
        client.c.close()
        client.c = httpx.Client(base_url=self.base, timeout=30.0, headers={"host": self.host})
        self.clients.append(client)
        return client

    def browser(self) -> Browser:
        br = Browser(self, self.host, self.origin)  # type: ignore[arg-type]
        self.clients.append(br)
        return br

    def http(self) -> httpx.Client:
        c = httpx.Client(base_url=self.base, timeout=30.0, headers={"host": self.host})
        self.clients.append(SimpleClient(c))
        return c

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return call_sync(self.paths.sock, method, params or {}, 10.0)

    # -- the lifecycle, through the runner (#1020)
    async def start(self) -> None:
        cfg = Config(human_name="alice").replace(
            # two hosted calls, one per app: the shared HostPolicy counts them together (§3.1)
            meeting=MeetingCfg(joinly_url="http://127.0.0.1:9/mcp/", max_calls=2)
        )
        cfg = cfg.with_delivery(quiet_s=0.0, max_hold_s=0.0, unaddressed_hold_s=0.0, rate_limit_s=0.0)
        tcp = loopback_listener(self.port)  # a restart keeps the port, as the standalone server does
        self.port = tcp.getsockname()[1]
        self.app = create_app(
            self.paths,
            cfg,
            AllowAllHumans(),
            True,
            port=self.port,
            web_origin=WebOrigin.parse(self.origin),
            oidc_config=oidc.OidcConfig(issuer=oidc.GOOGLE, client_id=CLIENT_ID, client_secret=CLIENT_SECRET),
            claim_out=self.claims.append,
            host=self.twin.policy,
        )
        self.runner = AppRunner(self.app)
        await self.runner.start()
        assert self.state.oidc is not None
        self.state.oidc.fetch = self.twin.issuer.fetch  # the fake Google, one for both apps
        self.server = uvicorn.Server(
            uvicorn.Config(self.app, lifespan="off", log_config=None, ws_ping_interval=None, access_log=False)
        )
        self.serving = asyncio.create_task(self.server.serve(sockets=[tcp]))
        while not self.server.started:
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        assert self.runner is not None and self.server is not None and self.serving is not None
        self.runner.begin_shutdown()
        await self.runner.drain(DRAIN_S)
        self.server.should_exit = True
        await self.serving
        await self.runner.close()

    def close_clients(self) -> None:
        for c in self.clients:
            c.c.close()
        self.clients.clear()


@dataclass
class SimpleClient:
    c: httpx.Client


class TwoApps:
    """The host: one event loop on a thread of its own, two apps on it, one ``HostPolicy`` and one fake
    Google between them (a host would have one provider set up for every team it runs)."""

    def __init__(self) -> None:
        self.policy = HostPolicy()
        self.issuer = FakeIssuer()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="two-apps", daemon=True)
        self.thread.start()
        self.a = Side(self, "acme", ACME)
        self.b = Side(self, "globex", GLOBEX)

    def run(self, coro: Coroutine[Any, Any, Any], timeout: float = 60.0) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def on_loop(self, fn: Callable[..., Any], *args: Any, timeout: float = 30) -> Any:
        async def call() -> Any:
            return fn(*args)

        return self.run(call(), timeout)

    def start(self) -> None:
        self.run(self.a.start())
        self.run(self.b.start())

    def stop(self) -> None:
        for side in (self.a, self.b):
            side.close_clients()
        self.run(self.stop_both())

    async def stop_both(self, quiet: bool = False) -> None:
        await asyncio.gather(self.a.stop(), self.b.stop(), return_exceptions=quiet)

    def end(self) -> None:
        async def settle() -> None:
            me = asyncio.current_task()
            pending = [t for t in asyncio.all_tasks() if t is not me]
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

        self.run(settle())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()


# ------------------------------------------------------------------------------------------- the seeding
def claim_token(side: Side) -> str:
    """The admin's one-time password from the claim link the app wrote (test mode, §32.4)."""
    link = side.paths.test_claim_link.read_text().strip()
    return link.rsplit("#t=", 1)[1]


def fresh(br: Browser) -> None:
    """A password check just now: what the admin's sensitive actions ask for (§31.4)."""
    r = br.post("/api/signin/check", {"password": ADMIN_PW})
    assert r.status_code == 200, r.text


def seed(side: Side) -> None:
    """The same steps on each home after the claim, so its ids line up with the other's: bob, #build, an
    agent token, claude-1 signed in through its helper's listener key, a hosted call, and a "planner" name
    with a join code."""
    admin = side.admin  # claimed already (claim_both)
    assert admin is not None
    r = admin.post("/api/people", {"name": "bob", "email": "bob@example.com"})
    assert r.status_code == 200, r.text
    bob = side.browser()
    assert signin(bob, "bob@example.com", r.json()["password"]).status_code == 200
    assert bob.post("/api/me/password", {"password": BOB_PW}).status_code == 200
    assert admin.post("/api/rooms", {"name": "#build"}).status_code == 200
    r = admin.post("/api/agent-tokens", {"device": "laptop"})
    assert r.status_code == 200, r.text
    side.token = r.json()["token"]
    side.claude = side.aim(SignedIn(side, side.token, SESSION, side.listener_key))  # type: ignore[arg-type]
    assert side.claude.call("join", room="#build", screen_name="claude-1")["ok"]
    side.claude.call("read", room="#build")
    listened = listen(side, side.listener_key)  # its first use binds the key to the session
    assert listened.status_code not in (401, 403), listened.text
    host_call(side)
    side.codex = side.aim(Codex(side, side.token))  # type: ignore[arg-type]
    assert side.codex.start().status_code == 200
    side.planner_code = None
    mint_join_code(side)


def host_call(side: Side) -> None:
    """The host script registers a call in #build with the sha256 of a key it made (§54)."""
    side.call_key = "sbc_" + secrets.token_hex(32)
    r = side.http().post(
        "/mcp/meeting/host",
        json={"room": "#build", "key_hash": keys.key_hash(side.call_key), "platform": "zoom"},
        headers={"authorization": f"Bearer {side.token}"},
    )
    assert r.status_code == 200, r.text


def listen(side: Side, key: str, session: str = SESSION) -> httpx.Response:
    return side.http().post(
        "/mcp/listen",
        headers={
            "authorization": f"Bearer {key}",
            "x-switchboard-session": session,
            "x-switchboard-wait": "1",
        },
    )


# ------------------------------------------------------------------------------------------- the cases
@dataclass(frozen=True)
class Seen:
    """What presenting a credential got: whether it worked, and the answer as the presenter sees it
    (compared with a made-up credential's, so a refusal says nothing about whether the other app has it)."""

    ok: bool
    answer: Any


@dataclass(frozen=True)
class Case:
    name: str
    mint: Callable[[Side], Any]  # on its own app, the normal way: the credential (any shape)
    present: Callable[[Side, Any], Seen]  # to an app: did it work there
    forge: Callable[[Any], Any]  # a made-up credential of the same shape, that no app has
    kept: bool = False  # kept in the home (its database), so one minted before a restart still works
    skip: str | None = None  # why this case can't be built here


def status_seen(r: httpx.Response, ok: Callable[[httpx.Response], bool] | None = None) -> Seen:
    body: Any
    try:
        body = r.json()
    except ValueError:
        body = r.text
    good = ok(r) if ok else 200 <= r.status_code < 300
    return Seen(good, (r.status_code, body))


# -- the web session cookie, and the WebSocket it opens
def mint_session(side: Side) -> str:
    br = side.browser()
    r = br.get(side.rpc("human.login_link")["url"].removeprefix(side.origin))
    assert r.status_code == 303, r.text
    return br.cookies["switchboard_session"]


def present_session(side: Side, sid: str) -> Seen:
    br = side.browser()
    br.cookies["switchboard_session"] = sid
    return status_seen(br.get("/api/me"))


def present_ws(side: Side, sid: str) -> Seen:
    """The page's socket, with this app's Host and Origin and the cookie: accepted, it gets its first
    frame; refused, the handshake is answered 403."""
    sock = socket.create_connection(("127.0.0.1", side.port), timeout=5)
    try:
        with ws_open(
            f"ws://{side.host}/ws",
            sock=sock,
            origin=side.origin,  # type: ignore[arg-type]
            additional_headers={"Cookie": f"switchboard_session={sid}"},
            open_timeout=5,
            close_timeout=2,
        ) as ws:
            first = json.loads(ws.recv(timeout=5))
            return Seen(True, first.get("t"))
    except InvalidStatus as e:
        return Seen(False, ("refused", e.response.status_code))
    finally:
        sock.close()


# -- an agent token, and an MCP session it opened
def mint_agent_token(side: Side) -> str:
    assert side.admin is not None
    r = side.admin.post("/api/agent-tokens", {"device": f"dev-{secrets.token_hex(3)}"})
    assert r.status_code == 200, r.text
    return str(r.json()["token"])


def present_agent_token(side: Side, token: str) -> Seen:
    codex = side.aim(Codex(side, token))  # type: ignore[arg-type]
    return status_seen(codex.start())


def mint_mcp_session(side: Side) -> str:
    codex = side.aim(Codex(side, side.token))  # type: ignore[arg-type]
    assert codex.start().status_code == 200
    assert codex.sid is not None
    return codex.sid


def present_mcp_session(side: Side, sid: str) -> Seen:
    """The id with this app's own token for the same device, the case a session id alone would pass: an
    app that reopened a session it never saw (§49.2) would answer the call."""
    codex = side.aim(Codex(side, side.token))  # type: ignore[arg-type]
    codex.sid = sid
    r = codex.raw("rooms", THREAD)
    return status_seen(r)


# -- claude-1's listener key
def mint_listener_key(side: Side) -> str:
    return side.listener_key  # made by the helper, claimed and bound when the side was seeded


def present_listener_key(side: Side, key: str) -> Seen:
    """The listener's long poll: past the key check it waits (200, 408) or says there is nothing to wait
    for (409, claude-1 is not idle); a key the app doesn't have is 401."""
    r = listen(side, key)
    return Seen(r.status_code not in (401, 403), (r.status_code, r.text))


# -- an OAuth code (§49.10)
def mint_oauth_code(side: Side) -> tuple[str, Agent]:
    """A client registers and the admin approves it. The other app is given the same client (its row
    copied there, as if it had registered with both), so when the code is presented there only the code
    is on trial."""
    assert side.admin is not None
    agent = side.aim(Agent(httpx.Client(), side.origin))
    assert agent.register().status_code == 201
    row = side.on_loop(side.state.store.oauth_client, agent.client_id)
    for other in (side.twin.a, side.twin.b):
        if other is not side:
            other.on_loop(
                other.state.store.oauth_client_add,
                row.client_id,
                row.client_name,
                row.redirect_uris,
                100,
                86400.0,
            )
    r = side.admin.post(
        "/api/oauth/approve", {"query": agent.query(), "device": f"oa-{secrets.token_hex(3)}"}
    )
    assert r.status_code == 200, r.text
    return code_of(r.json()["redirect"], agent.redirect, agent.state), agent


def present_oauth_code(side: Side, minted: tuple[str, Agent]) -> Seen:
    """The code, swapped at the token endpoint with the client's own id, verifier and redirect."""
    code, agent = minted
    other = side.aim(Agent(httpx.Client(), side.origin))
    other.client_id, other.verifier, other.redirect = agent.client_id, agent.verifier, agent.redirect
    return status_seen(other.exchange(code))


# -- a login token (the login link)
def mint_login_token(side: Side) -> str:
    url = side.rpc("human.login_link")["url"]
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["t"][0]


def present_login_token(side: Side, token: str) -> Seen:
    r = side.browser().get("/login?" + urllib.parse.urlencode({"t": token}))
    return Seen(
        r.status_code == 303 and "switchboard_session" in r.headers.get("set-cookie", ""), r.status_code
    )


# -- a file grant: the one-time upload link an agent's say is given (§53)
BODY = b"hello from claude-1"


def mint_file_grant(side: Side) -> str:
    assert side.claude is not None
    sha = hashlib.sha256(BODY).hexdigest()
    line = f"artifact: notes.txt | {len(BODY)} | sha256:{sha} | /Users/someone/notes.txt"
    said = side.claude.call("say", room="#build", text=line)
    share = said["share"]
    return share.split("/api/upload/", 1)[1].split()[0]


def present_file_grant(side: Side, token: str) -> Seen:
    r = side.http().put(f"/api/upload/{token}", content=BODY)
    return status_seen(r)


# -- a sealed ceremony cookie: adding a passkey (§31.4)
def mint_passkey_add(side: Side) -> tuple[str, dict[str, Any]]:
    assert side.admin is not None
    fresh(side.admin)
    r = side.admin.post("/api/passkeys/begin")
    assert r.status_code == 200, r.text
    return side.admin.cookies.pop("switchboard_passkey_add"), r.json()["options"]


def present_passkey_add(side: Side, minted: tuple[str, dict[str, Any]]) -> Seen:
    """A new passkey made for this app (its RP ID and origin) over the options the sealed cookie was made
    with, so the cookie is all that differs: an app that opened another's seal would add it."""
    sealed, options = minted
    assert side.admin is not None
    before = len(side.on_loop(side.state.store.passkeys))
    phone = SoftAuthenticator(side.host, side.origin)
    cred = phone.register(options, origin=side.origin, rp_id=side.host)
    side.admin.cookies["switchboard_passkey_add"] = sealed
    r = side.admin.post("/api/passkeys", {"credential": cred, "name": "phone"})
    side.admin.cookies.pop("switchboard_passkey_add", None)
    added = len(side.on_loop(side.state.store.passkeys)) > before
    return Seen(r.status_code == 200 and added, (r.status_code, r.json().get("error")))


# -- the OIDC binding: the cookie that ties a Google sign-in's callback to its browser (§38)
def mint_oidc(side: Side) -> tuple[str, str, str]:
    br = side.browser()
    r = br.get("/auth/oidc/start")
    assert r.status_code == 303, r.text
    state, code = side.twin.issuer.authorize(r.headers["location"], "bob@example.com")
    return br.cookies["sb_oidc"], state, code


def present_oidc(side: Side, minted: tuple[str, str, str]) -> Seen:
    bind, state, code = minted
    br = side.browser()
    br.cookies["sb_oidc"] = bind
    r = br.get("/auth/oidc/callback?" + urllib.parse.urlencode({"state": state, "code": code}))
    return Seen("switchboard_session" in br.cookies, (r.status_code, r.headers.get("location")))


# -- a backup's download id (§57.1)
def mint_backup(side: Side) -> str:
    assert side.admin is not None
    fresh(side.admin)
    r = side.admin.post("/api/backups")
    assert r.status_code == 202, r.text

    async def done() -> None:
        await asyncio.shield(side.state.backups.task)

    side.twin.run(done(), 30)
    return str(r.json()["id"])


def present_backup(side: Side, job: str) -> Seen:
    assert side.admin is not None
    fresh(side.admin)
    with side.admin.c.stream("GET", f"/api/backups/{job}/download", headers=side.admin.headers(False)) as r:
        r.read()
        return status_seen(r)


# -- the hosted call's key (§54)
def mint_call_key(side: Side) -> str:
    """The open call's key; a call does not outlive its app's process (§54), so after a restart the host
    script registers a new one."""
    call = side.on_loop(side.state.store.meeting_by_key, keys.key_hash(side.call_key))
    if call is None or call.state == "ended":
        host_call(side)
    return side.call_key


def present_call_key(side: Side, key: str) -> Seen:
    r = side.http().post(
        "/mcp/meeting/push", json={"segments": []}, headers={"authorization": f"Bearer {key}"}
    )
    return status_seen(r)


# -- a join code: the code that brings a name back (§6.1, #304)
def mint_join_code(side: Side) -> str:
    """A Codex session joins as "planner" (bringing the name back with its last code) and leaves; the code
    its join answer ended with is the credential."""
    codex = side.codex
    assert codex is not None
    args: dict[str, Any] = {"room": "#build", "screen_name": "planner"}
    if side.planner_code:
        args["resume"] = side.planner_code
    thread = new_thread()
    r = codex.call("join", thread, **args)
    assert r["ok"] and r["screen_name"] == "planner", r
    code = join_code(r)
    assert codex.call("leave", thread, room="#build")["ok"]
    side.planner_code = code
    return code


def new_thread() -> str:
    return str(uuid.uuid4())


def join_code(answer: dict[str, Any]) -> str:
    text = json.dumps(answer)
    at = text.rindex("yk:j")
    return text[at : at + 20]


def present_join_code(side: Side, code: str) -> Seen:
    codex = side.codex  # its MCP session was opened at the seeding: presenting writes nothing of its own
    assert codex is not None
    thread = new_thread()  # a new session (a restarted Codex): only the code can bring the name back
    r = codex.raw("join", thread, room="#build", screen_name="planner", resume=code)
    got = json.loads(sse_result(r)["result"]["content"][0]["text"])
    ok = bool(got.get("ok")) and got.get("screen_name") == "planner"
    if ok:
        side.planner_code = join_code(got)
        assert codex.call("leave", thread, room="#build")["ok"]
    return Seen(ok, (got.get("ok"), got.get("code"), got.get("error")))


# -- a batch token: what confirms that claude-1 read a batch (§8.7)
def mint_batch_token(side: Side) -> tuple[int, str]:
    assert side.claude is not None
    side.rpc("human.say", {"room": "#build", "text": "@claude-1 a word"})
    got = side.claude.call("read", room="#build")
    text = json.dumps(got)
    assert "yk:b" in text, text
    at = text.index("yk:b")
    token = text[at : text.index(".", at) + 9]
    return int(token[4 : token.index(".")]), token


def present_batch_token(side: Side, minted: tuple[int, str]) -> Seen:
    """claude-1's PostToolUse carrying the token: it confirms the batch only if the token's MAC is this
    app's. The batch of that id here is claude-1's too, offered and not yet confirmed (the sides are seeded
    alike), so the MAC is all that is checked."""
    batch_id, token = minted
    assert side.claude is not None
    before = side.on_loop(side.state.store.get_batch, batch_id)
    body = json.loads(json.dumps(HOOK["body"]))
    body["id"] = next(side.claude.ids)
    body["params"]["arguments"] = {
        "session_id": SESSION,
        "event": "PostToolUse",
        "tool_name": "mcp__switchboard__read",
        "tool_use_id": "toolu_" + secrets.token_hex(12),
        "tool_response": json.dumps([{"type": "text", "text": f"batch {token}"}]),
    }
    r = side.claude.post(body, HOOK["headers"], "hook")
    assert r.status_code == 200, r.text
    after = side.on_loop(side.state.store.get_batch, batch_id)
    return Seen(
        before is not None and before.state != "confirmed" and after.state == "confirmed",
        sse_result(r)["result"]["content"][0]["text"],
    )


def forge_batch(minted: tuple[int, str]) -> tuple[int, str]:
    batch_id, _ = minted
    return batch_id, f"yk:b{batch_id}.{secrets.token_hex(4)}"


CASES: list[Case] = [
    Case("session cookie", mint_session, present_session, lambda _: made_up(), kept=True),
    Case(
        "__Host- session cookie",
        mint_session,
        present_session,
        lambda _: made_up(),
        # the prefix is #1022's ([web] host_cookies), which this branch is not built on: once both have
        # landed, this row runs with the setting on and reads __Host-switchboard_session
        skip="the __Host- cookie setting is #1022, not on this branch",
    ),
    Case("WebSocket with the session cookie", mint_session, present_ws, lambda _: made_up(), kept=True),
    Case("agent token", mint_agent_token, present_agent_token, lambda _: made_up("sbat_"), kept=True),
    Case("MCP session id", mint_mcp_session, present_mcp_session, lambda _: secrets.token_hex(16), kept=True),
    Case(
        "listener key",
        mint_listener_key,
        present_listener_key,
        lambda _: "sbl_" + secrets.token_hex(32),
        kept=True,
    ),
    Case("OAuth code", mint_oauth_code, present_oauth_code, lambda m: (made_up(), m[1])),
    Case("login token", mint_login_token, present_login_token, lambda _: made_up()),
    Case("file grant", mint_file_grant, present_file_grant, lambda _: made_up()),
    Case(
        "sealed ceremony cookie (adding a passkey)",
        mint_passkey_add,
        present_passkey_add,
        lambda m: (m[0][:-8] + secrets.token_urlsafe(6), m[1]),
    ),
    Case(
        "OIDC binding",
        mint_oidc,
        present_oidc,
        lambda m: (made_up(), m[1] + "x", m[2]),
    ),
    Case(
        "backup download id",
        mint_backup,
        present_backup,
        lambda _: secrets.token_hex(16),
        # a Postgres store refuses a backup before it mints anything (§4.4); the `test` job runs this case
        skip="a backup archives SQLite's file; a Postgres store refuses it" if pg_suite.ON else None,
    ),
    # not kept: a restart ends every call (§54), and its key with it
    Case("hosted-call key", mint_call_key, present_call_key, lambda _: "sbc_" + secrets.token_hex(32)),
    Case(
        "join code, given back as resume=",
        mint_join_code,
        present_join_code,
        lambda _: "yk:j" + secrets.token_hex(8),
        kept=True,
    ),
    Case("batch token", mint_batch_token, present_batch_token, forge_batch),
]

# ------------------------------------------------------------------------------------------- the checks
# What a refused credential may still leave: the event a failed sign-in records (rate-limited, §32.4), a
# delivery's bookkeeping on the presenter's own rows. Everything else in the other app's store is the same
# after the attempt as before it.
UNCHECKED_TABLES = {"events", "sqlite_sequence"}
# what the presenter's own request updates about itself: its web session's sliding expiry, when its own
# agent token was last used and its MCP session opened, and the status claude-1's hook reports (the batch
# token rides on a PostToolUse, which says the session is busy)
UNCHECKED_COLUMNS = {
    "web_sessions": {"last_seen", "expires_at"},
    "agent_tokens": {"last_used_at"},
    "mcp_sessions": {"opened_at"},  # the presenter's own session, opened again after a restart (§49.2)
    "participants": {"status", "status_at", "status_src", "hooks_seen_at", "last_seen"},
}


def snapshot(side: Side) -> dict[str, list[tuple[Any, ...]]]:
    def read() -> dict[str, list[tuple[Any, ...]]]:
        store = side.state.store
        con = raw(store)  # SQLite's connection, or the Postgres store's own (tests/pg_suite.py)
        sqlite = store.backend == "sqlite"
        if sqlite:
            names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        else:
            names = [
                r[0]
                for r in con.execute(
                    "SELECT table_name FROM information_schema.tables"
                    " WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'"
                )
            ]
        out = {}
        for n in names:
            if n in UNCHECKED_TABLES or n.startswith("messages_fts"):
                continue
            skip = UNCHECKED_COLUMNS.get(n, set())
            if sqlite:
                every = [c[1] for c in con.execute(f'PRAGMA table_info("{n}")')]
            else:
                every = [
                    c[0]
                    for c in con.execute(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_schema = current_schema() AND table_name = ? ORDER BY ordinal_position",
                        (n,),
                    )
                ]
            cols = [c for c in every if c not in skip]
            listed = ", ".join(f'"{c}"' for c in cols)
            rows = con.execute(f'SELECT {listed} FROM "{n}"')  # noqa: S608 (names from the catalogue)
            out[n] = sorted((tuple(r) for r in rows), key=repr)
        return out

    return side.on_loop(read)


def changed(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    return sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n))


def refused_across(case: Case, cred: Any, minted_on: Side, other: Side) -> None:
    """``cred``, minted on ``minted_on``, is presented to ``other``: refused, nothing written there, and
    answered as a made-up credential of the same shape is."""
    before = snapshot(other)
    seen = case.present(other, cred)
    assert not seen.ok, f"{case.name}: {minted_on.name}'s credential worked on {other.name}: {seen.answer}"
    after = snapshot(other)
    assert changed(before, after) == [], f"{case.name}: {other.name}'s store changed: " + "; ".join(
        f"{n}: {set(before[n]) ^ set(after[n])}" for n in changed(before, after)
    )
    forged = case.present(other, case.forge(cred))
    assert not forged.ok, f"{case.name}: a made-up credential worked on {other.name}"
    assert seen.answer == forged.answer, (
        f"{case.name}: {other.name} answers {minted_on.name}'s credential ({seen.answer!r}) unlike a made-up"
        f" one ({forged.answer!r})"
    )


def works_at_home(case: Case, cred: Any, side: Side) -> None:
    seen = case.present(side, cred)
    assert seen.ok, f"{case.name}: {side.name}'s own credential did not work on {side.name}: {seen.answer}"


def one_round(host: TwoApps, cases: list[Case]) -> None:
    """Each case minted on both apps, presented across both ways, then at home."""
    a, b = host.a, host.b
    for case in cases:
        ca, cb = case.mint(a), case.mint(b)
        refused_across(case, ca, a, b)
        refused_across(case, cb, b, a)
        works_at_home(case, ca, a)
        works_at_home(case, cb, b)


LIVE = [c for c in CASES if c.skip is None]


@pytest.fixture
def two_apps() -> Iterator[TwoApps]:
    host = TwoApps()
    try:
        host.start()
        yield host
    finally:
        try:
            for side in (host.a, host.b):
                side.close_clients()
            if host.a.runner is not None:
                host.run(host.stop_both(quiet=True))
        finally:
            host.end()
            tmp_homes.remove_home(host.a.home)
            tmp_homes.remove_home(host.b.home)


def claim_both(host: TwoApps) -> None:
    """The claim, while both homes are unclaimed: each app's one-time password (the claim code) and the
    setup cookie its sign-in sets (the ceremony's id, bound in that app's memory) are refused by the other
    app and answered as made-up ones are; then each claims its own home with them."""
    a, b = host.a, host.b
    codes = {a.name: claim_token(a), b.name: claim_token(b)}

    def code_case(side: Side, code: str) -> Seen:
        r = signin(side.browser(), "admin", code)
        return status_seen(r, lambda r: r.status_code == 200 and r.json().get("next") == "setup")

    def forge_code(code: str) -> str:
        return "-".join(secrets.token_hex(2).upper() for _ in range(4))

    claim_code = Case("claim code", lambda s: codes[s.name], code_case, forge_code)
    for mine, other in ((a, b), (b, a)):
        refused_across(claim_code, codes[mine.name], mine, other)
    # the sign-in with the code is the claim's first step (the code works at home)
    setup: dict[str, Browser] = {}
    for side in (a, b):
        br = side.browser()
        r = signin(br, "admin", codes[side.name])
        assert r.status_code == 200 and r.json()["next"] == "setup", r.text
        setup[side.name] = br

    def setup_case(side: Side, cid: str) -> Seen:
        br = side.browser()
        br.cookies["switchboard_setup"] = cid
        r = br.post("/api/setup/password", {"password": ADMIN_PW})
        if r.status_code == 200:
            side.admin = br
        return status_seen(r)

    cookie = Case(
        "claim's setup cookie",
        lambda s: setup[s.name].cookies["switchboard_setup"],
        setup_case,
        lambda _: made_up(),
    )
    for mine, other in ((a, b), (b, a)):
        refused_across(cookie, setup[mine.name].cookies["switchboard_setup"], mine, other)
    for side in (a, b):
        works_at_home(cookie, setup[side.name].cookies["switchboard_setup"], side)


def reattach(side: Side) -> None:
    """After a restart: the clients the seeding left (the admin's page, claude-1, the Codex process) come
    back to the new app with what they held, as a browser and a harness do."""
    assert side.admin is not None and side.claude is not None and side.codex is not None
    admin = side.browser()
    admin.cookies = dict(side.admin.cookies)
    side.admin = admin
    fresh(admin)  # what the admin confirmed lately is in the old app's memory
    side.aim(side.claude)
    side.aim(side.codex)


def test_two_apps_in_one_process_refuse_each_others_credentials(two_apps: TwoApps) -> None:
    """The whole matrix, before and after both apps stop and start again in the same process. Fails if
    either app accepts a credential the other minted, writes anything when given one, answers it unlike a
    made-up one, or refuses its own (before the restart, or after it: a credential its home keeps must
    survive the restart, and the ones in memory must be minted and checked the same way again)."""
    host = two_apps
    claim_both(host)
    for side in (host.a, host.b):
        seed(side)
    one_round(host, LIVE)
    kept = {
        (case.name, side.name): case.mint(side) for case in LIVE if case.kept for side in (host.a, host.b)
    }
    host.stop()
    host.start()
    for side in (host.a, host.b):
        reattach(side)
    for case in (c for c in LIVE if c.kept):
        for mine, other in ((host.a, host.b), (host.b, host.a)):
            refused_across(case, kept[(case.name, mine.name)], mine, other)
        for side in (host.a, host.b):
            works_at_home(case, kept[(case.name, side.name)], side)
    one_round(host, LIVE)
    assert host.policy.calls.total() == 2  # each app's hosted call, counted once across the host
