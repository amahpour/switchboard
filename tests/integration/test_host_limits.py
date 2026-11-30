"""A host's limits across its apps (DESIGN.md §3.3, #1051): a fair share of password work, hosted calls
off, and a disk check before writes that grow.

Each limit leaves a standalone server as it was when the host sets nothing (the tests of each feature
check that), and each refuses closed: a share is a 429 before any scrypt, hosted calls off is a 403 on
every hosted-call route before a credential is read, and a disk the host says is full is a 507 with
nothing written.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import tmp_homes
from conftest import InProcBroker, cookie_of, make_tmp_home
from fakes import pictures
from fakes.fake_agent import FakeAgent
from pg_suite import raw
from test_embed_seams import ORIGIN, build, running, two_homes  # noqa: F401 (a fixture)
from test_meeting_hosted import KEY, Host, host

from switchboard.broker import web
from switchboard.broker.app import create_app
from switchboard.broker.auth import sha256_hex
from switchboard.broker.host import HostPolicy, PasswordWork
from switchboard.broker.peer import AllowAllHumans
from switchboard.config import Config
from switchboard.meeting.hosted import OFF
from switchboard.paths import Paths

UPLOAD_RE = re.compile(r"(http://\S+/api/upload/([A-Za-z0-9_-]+))")
LINK = "https://example.com.zoom.us/j/123456789?pwd=example-only"


# ------------------------------------------------------------------------ a fair share of password work
def test_a_flood_in_one_app_fills_its_share_and_not_another_apps(
    two_homes: tuple[Path, Path],  # noqa: F811 (the fixture)
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two apps on one ``HostPolicy`` with a share of 4 strangers' checks each. App A's flood holds its 4,
    and its next sign-in is 429; app B's stranger is still checked (403, a wrong name), and so is A's flood
    once the workers are free. Fails without the share: A's flood counts only against the host's whole
    queue, which it hasn't filled, so A's fifth is checked too; and with the host's queue as the only
    bound (the #1038 test, ``test_two_apps_on_one_host_policy_share_the_password_queue``), B is refused."""
    gate = threading.Event()
    real = web.verify_password

    def verify(typed: Any, stored: str) -> bool:
        if typed == "held":
            gate.wait(20)
        return real(typed, stored)

    monkeypatch.setattr(web, "verify_password", verify)
    share = 4
    host_policy = HostPolicy(password_work=PasswordWork(app_share=share))

    async def post(client: httpx.AsyncClient, name: str, pw: str) -> httpx.Response:
        return await client.post(
            "/api/signin/password",
            json={"name": name, "password": pw},
            headers={"Origin": ORIGIN, "X-Switchboard": "1"},
        )

    async def go() -> list[int]:
        a = build(two_homes[0], host=host_policy, rpc=False)
        b = build(two_homes[1], host=host_policy, rpc=False)
        async with running(a), running(b):
            ca = httpx.AsyncClient(transport=httpx.ASGITransport(app=a), base_url=ORIGIN)
            cb = httpx.AsyncClient(transport=httpx.ASGITransport(app=b), base_url=ORIGIN)
            async with ca, cb:
                flood = [asyncio.create_task(post(ca, f"absent{i}", "held")) for i in range(share)]

                async def filled() -> None:
                    while host_policy.password_work.open_queued < share:
                        await asyncio.sleep(0.01)  # yields to the flood's requests: it waits for the count

                await asyncio.wait_for(filled(), 15)
                over = await post(ca, "oneovershare", "held")
                other = asyncio.create_task(post(cb, "someoneelse", "nothing-held"))
                gate.set()
                done = await asyncio.gather(*flood)
                return [over.status_code, (await other).status_code, *[r.status_code for r in done]]

    try:
        codes = asyncio.run(go())
    finally:
        gate.set()
    assert codes[0] == 429, codes
    assert codes[1] == 403, codes  # B's stranger was checked: a wrong name, not "busy"
    assert all(c == 403 for c in codes[2:]), codes
    assert host_policy.password_work.open_queued == 0


def test_a_share_is_a_whole_number_of_checks() -> None:
    """A share the host got wrong fails when the policy is made, never later as an unbounded or empty
    queue. Fails if a zero, a negative, a fraction or a boolean is taken."""
    for bad in (0, -1, 2.5, True, "4"):
        with pytest.raises(ValueError):
            PasswordWork(app_share=bad)  # type: ignore[arg-type]
    assert PasswordWork().app_share is None and PasswordWork(app_share=1).app_share == 1


# --------------------------------------------------------------------------------------- hosted calls off
@pytest.fixture
def off() -> Iterator[InProcBroker]:
    """A desktop broker whose host turned hosted calls off, with a room #build."""
    home = make_tmp_home()
    b = InProcBroker(home, Config(human_name="alice"), app_kw={"hosted_calls": False})
    try:
        b.start()
        b.web = b.web_client()
        made = b.web.post("/api/rooms", json={"name": "#build"}, headers=b.write_headers())
        assert made.status_code == 200, made.text
        yield b
    finally:
        if getattr(b, "web", None) is not None:
            b.web.close()
        b.stop()
        tmp_homes.remove_home(home)


async def test_hosted_calls_off_refuses_every_route_the_command_and_leaves_them_out_of_help(
    off: InProcBroker,
) -> None:
    """With ``hosted_calls=False`` a machine whose agent is in the room still can't register a call (403
    ``hosted_calls_off``), a call key is refused on its four routes with the same answer, ``/meeting <link>
    mine`` says they are off and wakes nobody, /help leaves its line out and ``/api/me`` says so for the
    page. Fails if any route, the command or /help still offers a hosted call."""
    b = off
    claude = Host(b)
    try:
        assert (await claude.join("#build", "claude-1"))["ok"]
        got = await host(claude)
        assert (got["ok"], got.get("status"), got.get("code")) == (False, 403, "hosted_calls_off"), got
        assert (
            b.on_loop(lambda: raw(b.state.store).execute("SELECT COUNT(*) FROM meetings").fetchone()[0]) == 0
        )
        with httpx.Client(base_url=b.base, timeout=10.0) as relay:
            for path in (
                "/mcp/meeting/push",
                "/mcp/meeting/speech",
                "/mcp/meeting/snapshot",
                "/mcp/meeting/leave",
            ):
                r = relay.post(path, json={"segments": []}, headers={"authorization": f"Bearer {KEY}"})
                assert (r.status_code, r.json()["error"]) == (403, "hosted_calls_off"), path
        said = b.web.post(
            "/api/rooms/build/command", json={"text": f"/meeting {LINK} mine"}, headers=b.write_headers()
        )
        assert said.status_code == 200 and said.json()["text"] == OFF, said.text
        texts = [m["text"] for m in b.web.get("/api/rooms/build/messages").json()["messages"]]
        assert not any("host-meeting-bot" in t or LINK in t for t in texts), texts
        helped = b.web.post("/api/rooms/build/command", json={"text": "/help"}, headers=b.write_headers())
        assert "/meeting <link> mine" not in helped.json()["text"]
        assert "/meeting <link>" in helped.json()["text"]
        assert b.web.get("/api/me").json()["hosted_calls"] is False
    finally:
        await claude.close()


def test_hosted_calls_are_on_by_default_and_only_true_keeps_them_on(tmp_home: Path) -> None:
    """A standalone server passes nothing and keeps hosted calls; a host's setting that isn't exactly True
    (a string, a 1) turns them off, as an unknown value does everywhere here. Fails if a truthy value
    that isn't True leaves them on."""
    paths, cfg = Paths.from_home(tmp_home), Config.explicit("alice")
    assert create_app(paths, cfg, AllowAllHumans(), True, rpc=False).state.broker.hosted_calls_on is True
    for odd in ("yes", 1, None):
        app = create_app(paths, cfg, AllowAllHumans(), True, rpc=False, hosted_calls=odd)  # type: ignore[arg-type]
        assert app.state.broker.hosted_calls_on is False, odd


# ------------------------------------------------------------------------------------------ the disk check
class Disk:
    """The host's ``disk_room``: records what it was asked, and says yes or no (or raises)."""

    def __init__(self) -> None:
        self.answer: Any = True
        self.asked: list[tuple[Path, int]] = []

    def __call__(self, home: Path, size: int) -> bool:
        # resolved: on macOS the app's home is /private/tmp/..., where the test's is /tmp/...
        self.asked.append((home.resolve(), size))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer  # type: ignore[no-any-return]


@pytest.fixture
def disk() -> Iterator[tuple[InProcBroker, Disk]]:
    """A desktop broker whose host checks the disk, with a room #build and a fresh check for the owner."""
    home, check = make_tmp_home(), Disk()
    b = InProcBroker(home, Config(human_name="alice"), app_kw={"host": HostPolicy(disk_room=check)})
    try:
        b.start()
        b.web = b.web_client()
        made = b.web.post("/api/rooms", json={"name": "#build"}, headers=b.write_headers())
        assert made.status_code == 200, made.text
        sid = sha256_hex(cookie_of(b.web))
        b.on_loop(lambda: b.state.passkey_checks.__setitem__(sid, b.state.clock.now()))
        yield b, check
    finally:
        if getattr(b, "web", None) is not None:
            b.web.close()
        b.stop()
        tmp_homes.remove_home(home)


def _left_on_disk(b: InProcBroker) -> list[str]:
    files = b.paths.files_dir
    return sorted(p.name for p in files.iterdir()) if files.is_dir() else []


def _file_rows(b: InProcBroker) -> int:
    return b.on_loop(lambda: raw(b.state.store).execute("SELECT COUNT(*) FROM files").fetchone()[0])


def test_a_full_disk_refuses_a_persons_upload_before_a_byte_is_written(
    disk: tuple[InProcBroker, Disk],
) -> None:
    """The host is asked with the app's home and the length the upload declared; a no is 507 with the
    message the page shows, and leaves no part file and no row. A yes stores it. A hook that raises is a
    no. Fails if the upload is spooled before the check, or the hook is skipped."""
    b, check = disk
    headers = {
        **b.write_headers(),
        "Content-Type": "application/octet-stream",
        "X-Switchboard-Filename": "a.txt",
    }
    body = b"hello from alice"
    for answer in (False, RuntimeError("statvfs failed"), "yes"):
        check.answer = answer
        r = b.web.post("/api/rooms/build/files", content=body, headers=headers)
        assert r.status_code == 507, (answer, r.text)
        assert r.json() == {"error": "insufficient_storage", "message": web.DISK_FULL}
    assert check.asked[-1] == (b.home.resolve(), len(body))
    assert _left_on_disk(b) == [] and _file_rows(b) == 0
    check.answer = True
    ok = b.web.post("/api/rooms/build/files", content=body, headers=headers)
    assert ok.status_code == 200, ok.text
    assert _file_rows(b) == 1


async def test_a_full_disk_refuses_an_agents_upload_and_leaves_its_link_unused(
    disk: tuple[InProcBroker, Disk],
) -> None:
    """An agent's one-time upload is asked about the same way: 507 and nothing stored, and the link is
    not spent, so it works once the host says yes. Fails if the bytes are spooled first, or the refusal
    burns the link."""
    b, check = disk
    body = b"agent bytes"
    sha = hashlib.sha256(body).hexdigest()
    async with FakeAgent(b.home, "ada") as ada:
        assert (await ada.join("#build", "Ada"))["ok"]
        said = await ada.say(
            "#build", f"artifact: notes.txt | {len(body)} | sha256:{sha} | /Users/someone/notes.txt"
        )
        url = UPLOAD_RE.search(said["share"]).group(1)  # type: ignore[union-attr]
        check.answer = False
        refused = httpx.put(url, content=body, timeout=10.0)
        assert refused.status_code == 507 and refused.text == web.DISK_FULL + "\n"
        assert check.asked[-1] == (b.home.resolve(), len(body))
        assert [n for n in _left_on_disk(b) if n.endswith(".part")] == []
        check.answer = True
        stored = httpx.put(url, content=body, timeout=10.0)
        assert stored.status_code == 201, stored.text


def test_a_full_disk_refuses_an_avatar(disk: tuple[InProcBroker, Disk]) -> None:
    """An admin's avatar is asked about with its size before it is kept: 507 and no icon, then a yes keeps
    it. Fails if the avatar is stored without the check."""
    b, check = disk
    png = pictures.png(16, 16, (200, 30, 30, 255))
    headers = {**b.write_headers(), "Content-Type": "image/png"}
    check.answer = False
    r = b.web.put("/api/agent-icons/codex/light", content=png, headers=headers)
    assert (r.status_code, r.json()["error"]) == (507, "insufficient_storage"), r.text
    assert check.asked[-1] == (b.home.resolve(), len(png))
    assert b.web.get("/api/agent-icons").json()["icons"] == []
    check.answer = True
    assert b.web.put("/api/agent-icons/codex/light", content=png, headers=headers).status_code == 200


@pytest.mark.sqlite_only("the admin's backups archive SQLite's file (§57); a Postgres store refuses them")
def test_a_full_disk_refuses_a_backup_before_it_starts(disk: tuple[InProcBroker, Disk]) -> None:
    """An admin's background backup asks first, with about what it will write (the database's copy and
    the archive): a no is 507, with no job, no event, no archive and no five-minute wait, so a yes right
    after starts one. Fails if the job starts, or writes, before the check."""
    b, check = disk
    check.answer = False
    r = b.web.post("/api/backups", json={}, headers=b.write_headers())
    assert (r.status_code, r.json()["error"]) == (507, "insufficient_storage"), r.text
    home, size = check.asked[-1]
    assert home == b.home.resolve() and size >= 2 * b.paths.db.stat().st_size
    assert b.on_loop(lambda: b.state.backups.task) is None
    assert b.on_loop(lambda: b.state.store.recent_events(kinds=["backup"], limit=10)) == []
    backups = b.home / "backups"
    assert not backups.exists() or list(backups.iterdir()) == []
    check.answer = True
    started = b.web.post("/api/backups", json={}, headers=b.write_headers())
    assert started.status_code == 202, started.text

    async def done() -> None:
        await asyncio.shield(b.state.backups.task)

    asyncio.run_coroutine_threadsafe(done(), b.loop).result(15)  # type: ignore[arg-type]
