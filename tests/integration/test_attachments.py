"""Files a room holds (#544): a person uploads, an agent uploads with a one-time link and
downloads with another, a private room hides its files, delete and the sweep remove them,
and a token is never stored or logged.

Each case uses the in-process broker and a scripted agent. The clock is a ``FakeClock``:
expiry is an advance, never a sleep. A token in the database, the log or a message fails
the search at the end of the agent's upload.
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

import httpx
import pytest
from conftest import FakeClock, InProcBroker
from fakes.fake_agent import FakeAgent
from pg_suite import raw, stored_bytes
from test_passkeys import hosted_broker, stop
from test_people import join_as_bob, set_up

from switchboard.config import Config, FilesCfg

DAY = 86400.0
UPLOAD_RE = re.compile(r"(http://\S+/api/upload/([A-Za-z0-9_-]+))")
DOWNLOAD_RE = re.compile(r"download: (http://\S+/api/files/[0-9a-f]{32}\?t=([A-Za-z0-9_-]+))")


@pytest.fixture
def world(tmp_home: Path):
    clock = FakeClock()
    cfg = Config(human_name="alice", files=FilesCfg(max_mb=1)).with_delivery(quiet_s=0.0, max_hold_s=0.0)
    b = InProcBroker(tmp_home, cfg, clock=clock).start()
    web = b.web_client()
    made = web.post("/api/rooms", json={"name": "#build"}, headers=b.write_headers())
    assert made.status_code == 200, made.text
    b.web = web
    yield b, clock
    web.close()
    b.stop()


def _upload_headers(b: InProcBroker, name: str) -> dict[str, str]:
    headers = b.write_headers()
    headers["Content-Type"] = "application/octet-stream"
    headers["X-Switchboard-Filename"] = name
    return headers


def _put(url: str, body: bytes) -> httpx.Response:
    """The agent's curl: no Origin, no session. The token in the URL is the capability."""
    return httpx.put(url, content=body, timeout=10.0)


def _tokens_absent(b: InProcBroker, *tokens: str) -> None:
    """A token is a capability. The database keeps its hash, and no message holds the token."""
    blob = stored_bytes(b.paths.db)
    texts = raw(b.state.store).execute("SELECT text FROM messages").fetchall()
    for token in tokens:
        needle = token.encode()
        assert needle not in blob
        assert all(token not in row[0] for row in texts)


async def test_a_person_uploads_and_the_download_is_an_attachment(world) -> None:
    """The signed-in page posts the bytes, then the artifact line. The download is an
    attachment of opaque bytes. Fails if the file is missing, or served inline, or without
    nosniff and no-store."""
    b, _clock = world
    body = b"hello from alice"
    r = b.web.post("/api/rooms/build/files", content=body, headers=_upload_headers(b, "notes.txt"))
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["name"] == "notes.txt" and got["size"] == len(body)
    assert got["sha256"] == hashlib.sha256(body).hexdigest()
    down = b.web.get(f"/api/files/{got['id']}")
    assert down.status_code == 200
    assert down.content == body
    assert down.headers["content-disposition"].startswith("attachment;")
    assert "notes.txt" in down.headers["content-disposition"]
    assert down.headers["content-type"].split(";")[0] == "application/octet-stream"
    assert down.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in down.headers["cache-control"]
    line = f"artifact: notes.txt | {len(body)} | sha256:{got['sha256']} | switchboard:file/{got['id']}"
    said = b.web.post("/api/rooms/build/say", json={"text": line}, headers=b.write_headers())
    assert said.status_code == 200, said.text
    hist = b.web.get("/api/rooms/build/messages")
    assert hist.status_code == 200
    msg = next(m for m in hist.json()["messages"] if m["id"] == said.json()["id"])
    assert msg["files"] == [{"id": got["id"], "name": "notes.txt", "state": "stored"}]


async def test_an_agent_uploads_once_and_reads_a_download_link(
    world, caplog: pytest.LogCaptureFixture
) -> None:
    """A local-path artifact line adds a curl line. That token stores the file once, then
    fails. The other agent's read gains a download link that works for 10 minutes.
    A sha256 that does not match is deleted. A body over the cap is refused. No token is
    stored, logged or written into a message. Fails if a second use or an expired link works,
    or the token is in the database."""
    b, clock = world
    caplog.set_level(logging.INFO, logger="switchboard")
    body = b"hello"
    sha = hashlib.sha256(body).hexdigest()
    line = f"artifact: notes.txt | {len(body)} | sha256:{sha} | /Users/someone/notes.txt"
    async with FakeAgent(b.home, "ada") as ada, FakeAgent(b.home, "bea") as bea:
        assert (await ada.join("#build", "Ada"))["ok"]
        assert (await bea.join("#build", "Bea"))["ok"]
        said = await ada.say("#build", line)
        assert "share" in said, said
        found = UPLOAD_RE.search(said["share"])
        assert found, said["share"]
        url, token = found.group(1), found.group(2)
        assert token not in said["share"].split(url)[0]
        put = _put(url, body)
        assert put.status_code == 201, put.text
        again = _put(url, body)
        assert again.status_code == 409, again.text
        read = await bea.read("#build")
        link = DOWNLOAD_RE.search(read["text"] or "")
        assert link, read["text"]
        down_url, down_token = link.group(1), link.group(2)
        got = httpx.get(down_url, timeout=10.0)
        assert got.status_code == 200 and got.content == body
        clock.advance(600)
        expired = httpx.get(down_url, timeout=10.0)
        missing = b.web.get("/api/files/" + "ab" * 16)
        assert expired.status_code == 404 and expired.json() == missing.json()
        _tokens_absent(b, token, down_token)
        assert token not in caplog.text and down_token not in caplog.text

        late = "artifact: later.txt | /Users/someone/later.txt"
        said_late = await ada.say("#build", late)
        late_url = UPLOAD_RE.search(said_late["share"]).group(1)
        late_token = UPLOAD_RE.search(said_late["share"]).group(2)
        clock.advance(600)
        refused = _put(late_url, b"x")
        assert refused.status_code == 410, refused.text
        _tokens_absent(b, late_token)
        assert late_token not in caplog.text

        wrong = "ab" * 32
        bad_line = f"artifact: bad.bin | 4 | sha256:{wrong} | /Users/someone/bad.bin"
        said_bad = await ada.say("#build", bad_line)
        bad_url, bad_token = (
            UPLOAD_RE.search(said_bad["share"]).group(1),
            UPLOAD_RE.search(said_bad["share"]).group(2),
        )
        mismatch = _put(bad_url, b"nope")
        assert mismatch.status_code == 400 and "sha256" in mismatch.text
        assert _put(bad_url, b"nope").status_code == 409
        file_id = raw(b.state.store).execute("SELECT id FROM files WHERE name='bad.bin'").fetchone()[0]
        assert b.state.store.file_get(file_id).state != "stored"
        assert not (b.paths.files_dir / file_id).is_file()
        _tokens_absent(b, bad_token)

        big = "artifact: big.bin | /Users/someone/big.bin"
        said_big = await ada.say("#build", big)
        big_url = UPLOAD_RE.search(said_big["share"]).group(1)
        over = _put(big_url, b"x" * (1024 * 1024 + 1))
        assert over.status_code == 413, over.text
        assert "larger than 1 MB" in over.text


def test_a_private_rooms_file_is_a_404_to_someone_outside_it() -> None:
    """Who may read the room may download. Anyone else gets the same 404 as a missing file.
    Fails if the admin, who is not in the room, can fetch it, or the 404 says it exists."""
    b = hosted_broker()
    try:
        admin = set_up(b)
        bob = join_as_bob(b, admin)
        made = bob.post("/api/rooms", {"name": "#secret", "private": True})
        assert made.status_code == 200, made.text
        headers = bob.headers(True)
        headers["Content-Type"] = "application/octet-stream"
        headers["X-Switchboard-Filename"] = "notes.txt"
        up = bob.c.post("/api/rooms/secret/files", content=b"secret", headers=headers)
        bob.take(up)
        assert up.status_code == 200, up.text
        file_id = up.json()["id"]
        own = bob.get(f"/api/files/{file_id}")
        assert own.status_code == 200 and own.content == b"secret"
        outsider = admin.get(f"/api/files/{file_id}")
        missing = admin.get("/api/files/" + "cd" * 16)
        assert outsider.status_code == 404 and outsider.json() == missing.json()
    finally:
        stop(b)


@pytest.mark.sqlite_only("deleting a room takes a verified backup of SQLite's file first (§28.6)")
async def test_deleting_a_room_removes_its_files(world) -> None:
    """``switchboard rooms delete`` removes the rows and the bytes. Fails if the file is
    still in the table or still on disk after the room is gone."""
    b, _clock = world
    body = b"gone"
    r = b.web.post("/api/rooms/build/files", content=body, headers=_upload_headers(b, "gone.txt"))
    assert r.status_code == 200, r.text
    file_id = r.json()["id"]
    assert (b.paths.files_dir / file_id).is_file()
    plan = b.call("room.delete", {"room": "#build", "dry_run": True})
    removed = b.call(
        "room.delete",
        {
            "room": "#build",
            "room_id": plan["room_id"],
            "name": plan["name"],
            "created_at": plan["created_at"],
        },
    )
    assert removed["removed"]["files"] == 1
    assert b.state.store.file_get(file_id) is None
    assert not (b.paths.files_dir / file_id).is_file()


async def test_the_sweep_removes_expired_files_and_keeps_a_fresh_one(world) -> None:
    """Stored files past the retention setting go, and so does a pending upload whose token
    has expired. A file stored after that stays. Fails if the sweep uses wall time, or
    deletes a file that is still inside the window."""
    b, clock = world
    old = b.web.post("/api/rooms/build/files", content=b"old", headers=_upload_headers(b, "old.txt"))
    assert old.status_code == 200, old.text
    old_id = old.json()["id"]
    async with FakeAgent(b.home, "ada") as ada:
        assert (await ada.join("#build", "Ada"))["ok"]
        pending = await ada.say("#build", "artifact: wait.txt | /Users/someone/wait.txt")
        await ada.leave("#build")
    assert "share" in pending
    clock.advance(31 * DAY)
    # the page's session is bound to the broker clock, so a month later it signs in again
    b.web.close()
    b.web = b.web_client()
    fresh = b.web.post("/api/rooms/build/files", content=b"new", headers=_upload_headers(b, "new.txt"))
    assert fresh.status_code == 200, fresh.text
    fresh_id = fresh.json()["id"]
    gone = b.state.attachments.sweep()
    assert old_id in gone
    assert fresh_id not in gone
    assert b.state.store.file_get(old_id) is None
    assert not (b.paths.files_dir / old_id).is_file()
    kept = b.state.store.file_get(fresh_id)
    assert kept is not None and kept.state == "stored"
    assert (b.paths.files_dir / fresh_id).is_file()
    pending_left = raw(b.state.store).execute("SELECT id FROM files WHERE name='wait.txt'").fetchone()
    assert pending_left is None


async def test_two_uploads_on_one_link_at_once_keep_the_winner_whole(world) -> None:
    """Two PUTs on the same one-time link, overlapping: one is stored, the other is refused, and the
    stored bytes are exactly the winner's. Both once wrote the same partial file, so the slower one's
    bytes landed inside the file that had already been stored."""
    import asyncio

    b, _clock = world
    async with FakeAgent(b.home, "ada") as ada:
        assert (await ada.join("#build", "Ada"))["ok"]
        said = await ada.say("#build", "artifact: race.bin | /Users/someone/race.bin")
        url = UPLOAD_RE.search(said["share"]).group(1)
    release = asyncio.Event()

    async def slow_body():
        yield b"A" * 1000
        await release.wait()
        yield b"a" * 1000

    files = b.paths.files_dir
    async with httpx.AsyncClient(timeout=10.0) as client:
        first = asyncio.create_task(client.put(url, content=slow_body()))
        for _ in range(500):  # wait for the broker to start writing the first body
            if any(p.name.endswith(".part") for p in files.iterdir()):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("the first upload never started")
        second = await client.put(url, content=b"B" * 1500)
        release.set()
        late = await first
    assert second.status_code == 201, second.text
    assert late.status_code == 409, late.text
    (row,) = raw(b.state.store).execute("SELECT id FROM files WHERE name = 'race.bin'").fetchall()
    got = b.web.get(f"/api/files/{row[0]}")
    assert got.status_code == 200
    assert got.content == b"B" * 1500


async def test_a_person_uploads_a_file_whose_name_is_not_ascii(world) -> None:
    """The page sends the name percent-encoded, so "résumé.pdf" keeps its name. It once sent a
    name only when it was plain ASCII, and anything else became "file"."""
    from urllib.parse import quote

    b, _clock = world
    made = b.web.post(
        "/api/rooms/build/files", content=b"cv", headers=_upload_headers(b, quote("résumé.pdf", safe=""))
    )
    assert made.status_code == 200, made.text
    assert made.json()["name"] == "résumé.pdf"


# ------------------------------------------------- a message with its files (#1266)
def _upload(b: InProcBroker, name: str, body: bytes = b"bytes", room: str = "build") -> dict:
    r = b.web.post(f"/api/rooms/{room}/files", content=body, headers=_upload_headers(b, name))
    assert r.status_code == 200, r.text
    return r.json()


def _say(b: InProcBroker, text: str, files: object, room: str = "build") -> httpx.Response:
    return b.web.post(
        f"/api/rooms/{room}/say", json={"text": text, "files": files}, headers=b.write_headers()
    )


def _last(b: InProcBroker, room: str = "#build") -> dict:
    return b.state.service.history(room)[-1]


def _card(up: dict) -> str:
    return f"artifact: {up['name']} | {up['size']} | sha256:{up['sha256']} | switchboard:file/{up['id']}"


async def test_words_and_files_are_one_message_and_the_agent_gets_both(world) -> None:
    """The page sends the words and the ids of its uploads: one message, the words first, a card for each
    file under them, each file bound to that message. The agent's read has the words and both links. Fails if
    the files are left out, posted on their own, or not bound (then no download line)."""
    b, _clock = world
    async with FakeAgent(b.home, "ada") as ada:
        assert (await ada.join("#build", "Ada"))["ok"]
        one, two = _upload(b, "before.png"), _upload(b, "after.png", b"other")
        before = len(b.state.service.history("#build"))
        r = _say(b, "@ada which one is right?  \n", [one["id"], two["id"]])
        assert r.status_code == 200, r.text
        assert len(b.state.service.history("#build")) == before + 1
        msg = _last(b)
        assert msg["text"] == f"@ada which one is right?\n{_card(one)}\n\n{_card(two)}"
        assert msg["mentions"] == ["ada"]
        assert [f["id"] for f in msg["files"]] == [one["id"], two["id"]]
        got = (await ada.read("#build"))["text"] or ""
        assert "which one is right?" in got and len(DOWNLOAD_RE.findall(got)) == 2


async def test_a_file_needs_no_words_and_no_file_still_needs_some(world) -> None:
    """A picture can go alone. A message with neither is refused as before. Fails if either rule goes."""
    b, _clock = world
    up = _upload(b, "shot.png")
    assert _say(b, " \n", [up["id"]]).status_code == 200
    assert _last(b)["text"] == _card(up)
    for files in ([], None):
        r = _say(b, "  ", files)
        assert r.status_code == 400 and "empty message" in r.text


async def test_a_card_is_outside_an_unfinished_code_block_and_a_table(world) -> None:
    """Words that end inside a fence or a table would swallow the card's line: it would be code, or a row.
    Fails if the line is only joined on (no file is found in the text, so it is not bound)."""
    b, _clock = world
    for words in ("look:\n```py\nx = 1", "| a | b |\n|---|---|\n| 1 | 2 |"):
        up = _upload(b, "shot.png")
        assert _say(b, words, [up["id"]]).status_code == 200
        msg = _last(b)
        assert [f["id"] for f in msg["files"]] == [up["id"]], msg["text"]
        assert msg["text"].startswith(words)
        assert msg["text"].splitlines()[-2] in {"```", ""}


async def test_only_this_rooms_own_unsent_uploads_go_with_a_message(world) -> None:
    """Another room's file, an agent's, another person's, an unknown id and a malformed list are refused, and
    nothing is posted. Every miss reads the same. The person's own file that is in a message already is
    refused by that message's number, since that send's reply may have been lost. Fails if a person can post,
    or learn of, a file by its id alone, or if one upload goes out twice."""
    b, _clock = world
    made = b.web.post("/api/rooms", json={"name": "#other"}, headers=b.write_headers())
    assert made.status_code == 200, made.text
    async with FakeAgent(b.home, "ada") as ada:
        assert (await ada.join("#build", "Ada"))["ok"]
        said = await ada.say("#build", "artifact: build.log | /Users/someone/build.log")
        url = UPLOAD_RE.search(said["share"])
        assert url and _put(url.group(1), b"log").status_code == 201
    agents = _last(b)["files"][0]["id"]
    # an agent's file whose message is still to come (a cloud agent's share()), and one with no bytes yet
    loose, pending = "a" * 32, "b" * 32
    room = b.state.store.get_room("#build")
    for file_id, kind, state in ((loose, "agent", "stored"), (pending, "human", "pending")):
        b.state.store.file_insert(
            file_id=file_id, room_id=room.id, name="loose.png", size=3, sha256="0" * 64, content_type="",
            uploader_name="alice", uploader_kind=kind, state=state, created_at=1.0, stored_at=1.0,
            message_id=None,
        )  # fmt: skip
    elsewhere = _upload(b, "elsewhere.png", room="other")["id"]
    sent = _upload(b, "sent.png")["id"]
    posted = _say(b, "once", [sent])
    assert posted.status_code == 200
    fresh = _upload(b, "fresh.png")["id"]
    before = len(b.state.service.history("#build"))
    misses = {
        _say(b, "hi", [fresh, x]).text for x in (agents, loose, pending, elsewhere, "0" * 32, "../x", 7)
    }
    assert len(misses) == 1 and "not on this switchboard any more" in misses.pop()
    again = _say(b, "once", [sent])
    assert again.status_code == 409 and f"#{posted.json()['id']}:" in again.json()["message"]
    for bad in ("x", {"a": 1}, [fresh, fresh], [f"{n:032x}" for n in range(11)]):
        r = _say(b, "hi", bad)
        assert r.status_code == 400 and "at most 10" in r.text, r.text
    assert len(b.state.service.history("#build")) == before
    assert _say(b, "still good", [fresh]).status_code == 200


def test_another_persons_upload_is_not_mine_to_send() -> None:
    """Two people in one room. Bob uploads a picture and has not sent it: alice, who learns its id, is
    answered as for a file that isn't there, and bob's own send still works. Fails if any person's upload
    will do: it would go out as alice's, and bob's send would find it gone."""
    b = hosted_broker()
    try:
        admin = set_up(b)
        bob = join_as_bob(b, admin)
        made = admin.post("/api/rooms", {"name": "#build"})
        assert made.status_code == 200, made.text
        headers = bob.headers(True) | {"X-Switchboard-Filename": "shot.png"}
        headers["Content-Type"] = "application/octet-stream"
        up = bob.c.post("/api/rooms/build/files", content=b"bytes", headers=headers)
        bob.take(up)
        file_id = up.json()["id"]
        taken = admin.post("/api/rooms/build/say", {"text": "mine", "files": [file_id]})
        missing = admin.post("/api/rooms/build/say", {"text": "mine", "files": ["0" * 32]})
        assert taken.status_code == 409 and taken.json() == missing.json()
        own = bob.post("/api/rooms/build/say", {"text": "mine", "files": [file_id]})
        assert own.status_code == 200, own.text
        assert [f["id"] for f in _last(b)["files"]] == [file_id]
    finally:
        stop(b)


async def test_a_file_name_wakes_nobody_and_holds_no_secret(world) -> None:
    """The words address people; a file's name doesn't, whatever it holds, and an obvious secret in it is cut
    out as it is from the words: in the card, beside the message and in the download's own name. Fails if
    the name is read for mentions, or goes out anywhere as it came."""
    b, _clock = world
    async with FakeAgent(b.home, "ada") as ada:
        assert (await ada.join("#build", "Ada"))["ok"]
        secret = "ghp_" + "a1B2" * 9
        up = _upload(b, f"@ada @everyone {secret}.png")
        r = _say(b, "just a picture", [up["id"]])
        assert r.status_code == 200 and r.json()["redacted"], r.text
        msg = _last(b)
        assert msg["mentions"] == [] and secret not in str(msg)
        assert [f["id"] for f in msg["files"]] == [up["id"]]
        down = b.web.get(f"/api/files/{up['id']}")
        assert down.status_code == 200 and secret not in down.headers["content-disposition"]


async def test_the_length_limit_is_for_the_words(world) -> None:
    """A message as long as one may be still takes its files; a longer one is refused and its file stays
    unsent. Fails if the cards count, which would refuse a long message for its picture."""
    b, _clock = world
    most = b.state.cfg.delivery.max_msg_chars
    up = _upload(b, "shot.png")
    assert _say(b, "x" * (most + 1), [up["id"]]).status_code == 400
    assert _say(b, "x" * most, [up["id"]]).status_code == 200
    assert _last(b)["text"].endswith(_card(up))
