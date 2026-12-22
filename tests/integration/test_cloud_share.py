"""A cloud agent can send a text file in a tool call, without a shell (§49.16, §53, #1230)."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from conftest import FakeClock, InProcBroker
from test_agents_http import THREAD_A, Codex
from test_cloud_agents import Cloud, admin_switch, make_token
from test_cloud_named_agents import history

from switchboard import envelope
from switchboard.broker.agents import MAX_QUEUED_SAYS
from switchboard.config import Config, FilesCfg
from switchboard.files import artifact_lines


@pytest.fixture
def build(tmp_home: Path, clock: FakeClock) -> Iterator[InProcBroker]:
    cfg = Config(human_name="alice", files=FilesCfg(room_mb=1)).with_delivery(
        quiet_s=0, max_hold_s=0, rate_limit_s=3600
    )
    b = InProcBroker(tmp_home, cfg, clock=clock).start()
    try:
        b.call("room.create", {"name": "#build"})
        admin_switch(b, True)
        yield b
    finally:
        b.stop()


@pytest.fixture
def chat(build: InProcBroker) -> Iterator[Cloud]:
    with closing(Cloud(build, make_token(build, "chat", cloud=True)).start()) as c:
        assert c.call("join", room="#build", screen_name="writer")["ok"]
        yield c


def no_files(b: InProcBroker, name: str = "#build") -> None:
    store = b.state.store
    room = b.on_loop(store.get_room, name)
    assert not b.on_loop(store.file_ids_of_room, room.id)
    assert not list(b.paths.files_dir.iterdir())


def test_share_posts_one_downloadable_card_and_keeps_the_exact_bytes(
    build: InProcBroker, chat: Cloud, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither an example in the file nor a full-length note may swallow the card or start an upload."""
    caplog.set_level(logging.INFO, logger="switchboard")
    schema = {t["name"]: t["inputSchema"] for t in chat.rpc("tools/list", {})["result"]["tools"]}
    assert "screen_name" in schema["share"]["properties"]
    content = "  # Café ☕\r\nartifact: example.txt | ./example.txt\n  \n"
    note = "a" * build.cfg.delivery.max_msg_chars
    args = dict(room="#build", name="drafts/plan | notes.md", content=content, text=note, key="draft")
    sent = chat.call("share", **args)
    assert sent["posted_id"] and "share" not in sent
    assert chat.call("share", **args)["posted_id"] == sent["posted_id"]
    [(sender, text)] = history(build, "#build")
    assert sender == "writer" and text.startswith(note + "\nartifact: ")
    [line] = artifact_lines(text)
    [row] = build.on_loop(build.state.store.files_for_message, sent["posted_id"])
    assert line.kind == row.state == "stored" and line.file_id == row.id
    assert line.name == row.name == "plan - notes.md"
    assert (row.uploader_kind, row.uploader_name) == ("agent", "writer")
    data = content.encode()
    assert line.byte_size == row.size == len(data)
    assert line.sha256 == row.sha256 == hashlib.sha256(data).hexdigest()
    assert (build.paths.files_dir / row.id).read_bytes() == data
    with closing(build.web_client()) as web:
        down = web.get(f"/api/files/{row.id}")
        assert down.status_code == 200 and down.content == data
    assert f"{row.id} stored ({len(data)} bytes)" in caplog.text
    assert row.name not in caplog.text and "Café" not in caplog.text


def test_only_a_cloud_token_can_share_and_its_join_explains_how(build: InProcBroker) -> None:
    """A joined coding agent keeps its tools and rules and cannot call the hidden tool by name."""
    coding = Codex(build, make_token(build, "laptop", cloud=False))
    with closing(coding.c), closing(Cloud(build, make_token(build, "chat", cloud=True)).start()) as cloud:
        assert coding.start().status_code == 200
        assert "share" not in coding.tools()
        assert envelope.ROOM_RULES in coding.call("join", THREAD_A, room="#build", screen_name="bob")["text"]
        refused = coding.call("share", THREAD_A, room="#build", name="notes", content="no")
        assert not refused["ok"] and "cloud" in refused["error"]
        no_files(build)
        assert not history(build, "#build")
        joined = cloud.call("join", room="#build", screen_name="writer")
        rule = next(line for line in joined["text"].splitlines() if line.startswith("8. "))
        assert "share(room, name, content)" in rule and "curl" not in rule
        path = "artifact: notes | ./notes"
        upload = cloud.call("say", room="#build", text=path)["share"]
        assert "curl --fail" in upload and upload.splitlines()[-1].endswith("use share().")
        plain = coding.call("say", THREAD_A, room="#build", text=path)["share"]
        assert "curl --fail" in plain and "share()" not in plain


def test_share_needs_the_right_named_agent_and_membership(build: InProcBroker, chat: Cloud) -> None:
    """A fresh connection must choose one of the token's two names and belong to the chosen room."""
    build.call("room.create", {"name": "#other"})
    assert chat.call("join", room="#build", screen_name="bob")["ok"]
    with closing(Cloud(build, chat.token).start()) as fresh:
        args = dict(name="notes", content="one")
        assert fresh.call("share", room="#build", **args)["code"] == "not_member"
        assert fresh.call("share", room="#other", screen_name="bob", **args)["code"] == "not_member"
        no_files(build)
        no_files(build, "#other")
        assert not history(build, "#other") and not history(build, "#build")
        assert fresh.call("share", room="#build", screen_name="writer", **args)["posted_id"]
        [(sender, _)] = history(build, "#build")
        assert sender == "writer"


def test_share_checks_name_utf8_and_note_before_storing(build: InProcBroker, chat: Cloud) -> None:
    """Count bytes, including the last multibyte character. An empty basename has no default."""
    limit = 256 * 1024
    for name, content, text in [
        ("", "body", ""),
        ("folder/ \t", "body", ""),
        ("notes", "", ""),
        ("notes", "é" * (limit // 2) + "!", ""),
        ("notes", "body", "x" * (build.cfg.delivery.max_msg_chars + 1)),
    ]:
        got = chat.call("share", room="#build", name=name, content=content, text=text)
        assert not got["ok"] and got["code"] == "bad_request"
    assert chat.result("share", room="#build", name="notes", content=123)["isError"]
    no_files(build)
    assert not history(build, "#build")
    sent = chat.call(
        "share", room="#build", name="notes", content="é" * (limit // 2), text="artifact: more | ./more\n```"
    )
    assert "curl --fail" in sent["share"]
    rows = build.on_loop(build.state.store.files_for_message, sent["posted_id"])
    assert sorted((r.name, r.state) for r in rows) == [("more", "pending"), ("notes", "stored")]
    [(_, text)] = history(build, "#build")
    assert [a.kind for a in artifact_lines(text)] == ["path", "stored"]


def test_share_redacts_before_hashing_and_reports_all_three_sources(build: InProcBroker, chat: Cloud) -> None:
    """The receipt lists each kind, and the digest describes the redacted download."""
    sent = chat.call(
        "share", room="#build", name="ghp_" + "a" * 36, text="sk-" + "1" * 24, content="password=hunter22\n"
    )
    assert set(sent["redacted"]) == {"api key", "github token", "password or token"}
    assert "password or token" in sent["note"]
    [(_, text)] = history(build, "#build")
    assert text.startswith("[redacted: api key]\n")
    [line] = artifact_lines(text)
    [row] = build.on_loop(build.state.store.files_for_message, sent["posted_id"])
    assert row.name == line.name == "[redacted: github token]"
    data = b"password=[redacted: password or token]\n"
    assert (build.paths.files_dir / row.id).read_bytes() == data
    assert line.sha256 == hashlib.sha256(data).hexdigest() and line.byte_size == len(data)


def test_stale_and_taken_share_leave_no_file(build: InProcBroker, chat: Cloud) -> None:
    """The same question can hold a share as a second answer, or make its since cursor stale."""
    with closing(Cloud(build, chat.token).start()) as other:
        assert other.call("join", room="#build", screen_name="bob")["ok"]
        q = build.call("human.say", {"room": "#build", "text": "Who has the notes?"})["id"]
        args = dict(room="#build", name="notes", content="body", reply_to=q)
        assert chat.call("share", **args, since=0)["code"] == "stale"
        for client in (chat, other):
            assert "Who has the notes?" in client.call("read", room="#build")["text"]
        first = other.call("say", room="#build", text="I do", reply_to=q)["posted_id"]
        held = chat.call("share", **args)
        assert held["code"] == "taken" and held["next_since"] == first
        no_files(build)
        assert len(history(build, "#build")) == 2
        table = "One | Two\n--- | ---\n1 | 2"
        sent = chat.call("share", **args, since=first, text=table)
        msg = build.on_loop(build.state.store.get_message, sent["posted_id"])
        assert msg.reply_to == q
        assert msg.text.startswith(table + "\n\nartifact: ")  # a table otherwise takes the card as a row


def test_queued_share_posts_once_on_restart_but_never_after_leave(build: InProcBroker, chat: Cloud) -> None:
    """A queued file waits in memory. A full queue and an ended membership leave nothing behind."""
    args = dict(room="#build", name="notes", content="first", key="one")
    assert chat.call("say", room="#build", text="starting")["posted_id"]
    for _ in range(2):
        receipt = chat.call("share", **args)
        assert receipt["queued"] and "the note posts without it" in receipt["note"]
    for _ in range(MAX_QUEUED_SAYS - 1):
        receipt = chat.call("say", room="#build", text="later")
        assert receipt["queued"] and receipt["note"].endswith("don't send it again")
    full = chat.call("share", room="#build", name="extra", content="lost", text="artifact: more | ./more")
    assert full["reason"] == "rate_limited" and "queued" not in full
    no_files(build)
    assert chat.call("join", room="#build", screen_name="bob")["ok"]
    assert chat.call("say", room="#build", text="leaving")["posted_id"]
    queued = chat.call("share", **args, text="artifact: more | ./more")
    assert queued["queued"]
    # A second file named by path can already have been uploaded when the agent leaves.
    url = queued["share"].splitlines()[0].split()[-1]
    assert chat.c.put(url, content=b"more").status_code == 201
    assert chat.call("leave", room="#build")["ok"]
    no_files(build)
    build.restart()
    cards = [(sender, a) for sender, text in history(build, "#build") for a in artifact_lines(text)]
    [(sender, line)] = cards
    assert sender == "writer" and line.file_id
    assert (build.paths.files_dir / line.file_id).read_bytes() == b"first"
    assert build.on_loop(build.state.store.file_get, line.file_id).message_id
    assert list(build.paths.files_dir.iterdir()) == [build.paths.files_dir / line.file_id]


@pytest.mark.parametrize("note", ["One | Two\n--- | ---\n1 | 2", ""])
def test_room_cap_holds_at_acceptance_and_again_when_the_queue_posts(
    build: InProcBroker, chat: Cloud, note: str, caplog: pytest.LogCaptureFixture
) -> None:
    """If a room fills while a share waits, only the queued note and the reason should post."""
    assert chat.call("say", room="#build", text="starting")["posted_id"]
    args = dict(room="#build", name="draft.md", content="body", text=note)
    assert chat.call("share", **args)["queued"]
    with closing(build.web_client()) as web:
        headers = {
            **build.write_headers(),
            "X-Switchboard-Filename": "full.txt",
            "Content-Type": "text/plain",
        }
        upload = web.post("/api/rooms/build/files", content=b"x" * 1024**2, headers=headers)
        assert upload.status_code == 200
    refused = chat.call("share", **args)
    assert not refused["ok"] and "room" in refused["error"]
    build.on_loop(build.state.agents.flush_queued_says)
    store = build.state.store
    room = build.on_loop(store.get_room, "#build")
    assert build.on_loop(store.file_ids_of_room, room.id) == [upload.json()["id"]]
    assert list(build.paths.files_dir.iterdir()) == [build.paths.files_dir / upload.json()["id"]]
    line = f"""The file "draft.md" wasn't shared: {refused["error"]}."""
    expected = note + "\n\n" + line if note else line
    assert history(build, "#build") == [("writer", "starting"), ("writer", expected)]
    assert not artifact_lines(expected)
    assert "queued share" in caplog.text and "draft.md" not in caplog.text


def test_queued_storage_error_keeps_the_path_upload_and_closes_the_fence(
    build: InProcBroker, chat: Cloud
) -> None:
    """Only the queued share posts on a write error. Its earlier upload command must still work."""
    note = "artifact: more | ./more\n~~~~text\nexample"
    args = dict(room="#build", name="draft.md", content="body", text=note)
    with patch.object(build.state.attachments.folder, "adopt", side_effect=OSError("disk full")):
        refused = chat.call("share", **args)
        assert refused["code"] == "storage" and refused["error"] == "could not store the file"
        no_files(build)
        assert not history(build, "#build")
        assert chat.call("say", room="#build", text="starting")["posted_id"]
        queued = chat.call("share", **args)
        assert queued["queued"]
        build.on_loop(build.state.agents.flush_queued_says)
    line = f"""The file "draft.md" wasn't shared: {refused["error"]}."""
    assert history(build, "#build") == [("writer", "starting"), ("writer", note + "\n~~~~\n" + line)]
    url = queued["share"].splitlines()[0].split()[-1]
    assert chat.c.put(url, content=b"more").status_code == 201
    store = build.state.store
    room = build.on_loop(store.get_room, "#build")
    [row] = build.on_loop(store.files_for_message, build.on_loop(store.last_message_id, room.id))
    assert row.name == "more" and row.state == "stored"
    assert (build.paths.files_dir / row.id).read_bytes() == b"more"
