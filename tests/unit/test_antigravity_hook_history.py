"""What Antigravity's hook script takes from agy's ``history.jsonl`` (DESIGN.md §49.20, #1246): a prompt is a
new complete line of its own conversation whose ``display`` is not a slash command, and nothing else of a line
is looked at. The script's use of it while it waits is in
``tests/integration/test_antigravity_hook_script.py``; this is the reading itself, with no process and no
wait."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from typing import Any

import pytest

PATH = Path(__file__).resolve().parents[2] / "plugins" / "antigravity" / "lib" / "hook.py"
spec = importlib.util.spec_from_file_location("antigravity_hook_history_under_test", PATH)
assert spec is not None and spec.loader is not None
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

SID = "00000000-0000-4000-8000-0000000b1001"
OTHER = "00000000-0000-4000-8000-0000000b1002"


def conversation(tmp_path: Path, history: bytes | None) -> Any:
    """A conversation whose data folder is ``tmp_path`` (``<data>/brain/<id>``), and its history.jsonl."""
    artifacts = tmp_path / "brain" / SID
    if history is not None:
        (tmp_path / "history.jsonl").write_bytes(history)
    return hook.Conversation(str(artifacts), SID)


HALF = json.dumps({"conversationId": SID, "display": "half"}).encode()[:-1]  # up to its last brace


LATER = 4_000_000_000_000  # a time (ms) after any look this test makes


def append(tmp_path: Path, data: bytes) -> None:
    with open(tmp_path / "history.jsonl", "ab") as f:
        f.write(data)


def message(tmp_path: Path, name: str, body: Any, at: float) -> None:
    """A file in the conversation's ``messages/`` folder, written at ``at`` (seconds)."""
    path = tmp_path / "brain" / SID / ".system_generated" / "messages" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))
    os.utime(path, (at, at))


def line(sid: str = SID, display: Any = "hello", timestamp: Any = 5, **extra: Any) -> bytes:
    row: dict[str, Any] = {"conversationId": sid, "display": display, "timestamp": timestamp, **extra}
    return json.dumps(row).encode() + b"\n"


def test_a_prompt_is_a_complete_line_of_this_conversation_that_is_not_a_slash_command(tmp_path: Path) -> None:
    """Fails if a slash command, another conversation's line, a half-written line, or a line that is not an
    object or has no text counts as the person's prompt, or a prompt is missed: a long paste is one too."""
    data = (
        line(display="/compact")
        + line(OTHER, "elsewhere")
        + line(display=5)
        + line(display=None)
        + b"[1, 2]\n"
        + b"not json\n"
        + b"\n"
        + line(display="x" * 300_000, timestamp=6)
        + line(display="first", timestamp=7)
        + line(display=" /not a command, it has a space first", timestamp=8)
        + line(display="no time", timestamp="soon")
        + line(display="bool time", timestamp=True)
        + HALF  # no newline yet
    )
    history = conversation(tmp_path, data).history
    assert history.typed() == [6, 7, 8, None, None]
    assert history.typed() == []  # each line once


def test_each_look_goes_on_from_the_last_complete_line(tmp_path: Path) -> None:
    """The check at a Stop and the watch are looks at one history: a line half-written at the first is read
    whole at the next, and one added between them is not passed over. Fails if a look starts at the file's
    end, and the prompt waits behind the hook for up to an hour."""
    data = line(display="old", timestamp=1)
    conv = conversation(tmp_path, data + HALF)
    assert conv.queued_prompt(1000) is False
    append(tmp_path, b', "timestamp": 2000}\n')
    assert conv.history.typed() == [2000]
    append(tmp_path, line(timestamp=3000) + line(OTHER, timestamp=3001) + line(timestamp=3002))
    assert conv.history.typed() == [3000, 3002]
    assert conv.history.typed() == []


def test_a_line_longer_than_a_read_is_passed_over_and_the_next_prompt_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At most ``READ_MAX`` is held at a time. A longer line (past any prompt a model takes) is passed over in
    pieces, over as many looks as it is written in. Fails if a look stays on it, so every later prompt
    waits behind the hook, or the end of it is taken for a line."""
    monkeypatch.setattr(hook, "READ_MAX", 200)
    conv = conversation(tmp_path, line(timestamp=1))
    assert conv.history.typed() == [1]
    append(tmp_path, b"y" * 1000)
    assert conv.history.typed() == []
    append(tmp_path, b"y" * 333 + line(timestamp=2) + line(timestamp=3))
    assert conv.history.typed() == [3]  # the line that began with y ends where 2's does
    append(tmp_path, b"".join(line(timestamp=n) for n in range(4, 14)))  # more than one read
    assert conv.history.typed() == list(range(4, 14))


def test_a_history_that_was_cut_or_replaced_is_read_again_for_what_is_new(tmp_path: Path) -> None:
    """A shorter file, or another one of any length, is read again, and only prompts from after the first look
    count (those before it were counted then), even one whose line was half-written at that reading. Fails if a
    prompt already in the new file is passed over, or an old one there ends the hook."""
    old, new = line(display="old", timestamp=1), line(display="new", timestamp=LATER)
    conv = conversation(tmp_path, old * 4)
    assert len(conv.history.typed()) == 4
    (tmp_path / "history.jsonl").write_bytes(old + new)  # the same file, cut
    assert conv.history.typed() == [LATER]
    (tmp_path / "next").write_bytes(line(display="old", timestamp=1) + line(display="nex", timestamp=LATER))
    (tmp_path / "next").replace(tmp_path / "history.jsonl")  # another file, as long
    assert conv.history.typed() == [LATER]
    assert conv.history.typed() == []
    (tmp_path / "next").write_bytes(HALF)
    (tmp_path / "next").replace(tmp_path / "history.jsonl")
    assert conv.history.typed() == []
    append(tmp_path, b', "timestamp": 2}\n' + line(timestamp=LATER + 1))  # an old prompt, then a new one
    assert conv.history.typed() == [LATER + 1]


def test_a_history_that_does_not_exist_yet_is_read_once_it_does(tmp_path: Path) -> None:
    """The first prompt on a machine creates the file. Fails if a missing file raises or is never looked at
    again."""
    conv = conversation(tmp_path, None)
    assert conv.history.typed() == []
    append(tmp_path, line(timestamp=LATER))
    assert conv.history.typed() == [LATER]


def test_the_conversations_folders_are_found_from_the_path_agy_gives(tmp_path: Path) -> None:
    """``artifactDirectoryPath`` is ``<data>/brain/<id>``: the messages are under it and history.jsonl is two
    folders up. Fails if the script looks for either anywhere else."""
    conv = conversation(tmp_path, None)
    assert conv.history.path == str(tmp_path / "history.jsonl")
    assert conv.undelivered == str(
        tmp_path / "brain" / SID / ".system_generated" / "messages" / "undelivered"
    )
    assert conv.messages == str(tmp_path / "brain" / SID / ".system_generated" / "messages")
    assert not conv.waiting_messages() and conv.last_sent() == 0


def test_a_prompt_is_queued_when_it_was_typed_after_the_turn_began_and_after_agy_last_sent_any(
    tmp_path: Path,
) -> None:
    """The decision at a Stop. With no time, nothing is known. A prompt from after the turn began is queued,
    unless agy sent it since: Alt+M sends all that is queued, as one file in ``messages/`` from ``user``, so a
    prompt typed after that file is queued again. A subagent's report, agy's notices and its ``read.json`` are
    files there too and send no prompt. Fails if any file hides a queued prompt, or a sent one stops the
    wait."""

    def queued(began: int | None) -> bool:
        got: bool = hook.Conversation(str(tmp_path / "brain" / SID), SID).queued_prompt(began)
        return got

    conversation(tmp_path, line(timestamp=2000))
    assert queued(None) is False
    assert queued(1000) is True
    assert queued(2000) is False  # not after
    message(tmp_path, "report.json", {"sender": OTHER}, 3)
    message(tmp_path, "notice.json", {"sender": "system"}, 3)
    message(tmp_path, "read.json", {"m": True}, 3)
    message(tmp_path, "list.json", ["user"], 3)
    assert queued(1000) is True
    message(tmp_path, "early.json", {"sender": "user"}, 1.5)  # sent at 1 500 ms, before this one was typed
    assert queued(1000) is True
    message(tmp_path, "sent.json", {"sender": "user"}, 3)
    assert queued(1000) is False
    append(tmp_path, line(timestamp=4000))
    assert queued(1000) is True
