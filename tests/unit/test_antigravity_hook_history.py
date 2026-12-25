"""What Antigravity's hook script takes from agy's ``history.jsonl`` (DESIGN.md §49.20, #1246): a prompt is
a new
complete line of its own conversation whose ``display`` is not a slash command, and nothing else of a line is
looked at. The script's use of it while it waits is in ``tests/integration/test_antigravity_hook_script.py``;
this is the reading itself, with no process and no wait."""

from __future__ import annotations

import importlib.util
import json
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


def line(sid: str = SID, display: Any = "hello", timestamp: Any = 5, **extra: Any) -> bytes:
    row: dict[str, Any] = {"conversationId": sid, "display": display, "timestamp": timestamp, **extra}
    return json.dumps(row).encode() + b"\n"


def test_a_prompt_is_a_complete_line_of_this_conversation_that_is_not_a_slash_command(tmp_path: Path) -> None:
    """Fails if a slash command, another conversation's line, a half-written line, a line that is not an
    object
    or has no text, or a line too long to read counts as the person's prompt, or a prompt is missed."""
    data = (
        line(display="/compact")
        + line(OTHER, "elsewhere")
        + line(display=5)
        + line(display=None)
        + b"[1, 2]\n"
        + b"not json\n"
        + b"\n"
        + line(display="x" * (hook.LINE_MAX + 10))
        + line(display="first", timestamp=7)
        + line(display=" /not a command, it has a space first", timestamp=8)
        + line(display="no time", timestamp="soon")
        + line(display="bool time", timestamp=True)
        + HALF  # no newline yet
    )
    conv = conversation(tmp_path, data)
    found, stop = conv.prompts_in(0, len(data))
    assert found == [7, 8, None, None]
    assert stop == len(data) - len(HALF)  # after the last complete line
    # the rest of the line, once complete, is read from where the last read stopped
    done = data + b', "timestamp": 9}\n'
    (tmp_path / "history.jsonl").write_bytes(done)
    found, stop = conv.prompts_in(stop, len(done))
    assert found == [9] and stop == len(done)


def test_only_what_was_added_is_read_and_never_more_than_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From a byte offset to the file's size, at most ``HISTORY_READ_MAX``: a huge append is read a bound at a
    time and never whole. Fails if the script reads the file from its start, or all of a large one."""
    old = line(display="old", timestamp=1)
    new = line(display="new", timestamp=2)
    conv = conversation(tmp_path, old + new)
    assert conv.prompts_in(len(old), len(old) + len(new))[0] == [2]
    monkeypatch.setattr(hook, "HISTORY_READ_MAX", len(old))
    found, stop = conv.prompts_in(0, len(old) + len(new))
    assert found == [1] and stop == len(old)
    assert conversation(tmp_path / "missing", None).prompts_in(0, 10) == ([], 0)


def test_the_conversations_folders_are_found_from_the_path_agy_gives(tmp_path: Path) -> None:
    """``artifactDirectoryPath`` is ``<data>/brain/<id>``: the messages are under it and history.jsonl is two
    folders up. Fails if the script looks for either anywhere else."""
    conv = conversation(tmp_path, None)
    assert conv.history == str(tmp_path / "history.jsonl")
    assert conv.undelivered == str(
        tmp_path / "brain" / SID / ".system_generated" / "messages" / "undelivered"
    )
    assert conv.messages == str(tmp_path / "brain" / SID / ".system_generated" / "messages")
    assert not conv.waiting_messages() and conv.history_size() == 0


def test_a_queued_prompt_needs_a_time_and_a_later_line_and_no_message_sent_since(tmp_path: Path) -> None:
    """The decision at a Stop: with no time, nothing is known; a line after the turn began is queued unless a
    file in ``messages/`` was written after it too. Fails if a missing time reads as 'queued'."""
    conv = conversation(tmp_path, line(timestamp=2000))
    assert conv.queued_prompt(None) is False
    assert conv.queued_prompt(1000) is True
    assert conv.queued_prompt(2000) is False  # not after
    sent = tmp_path / "brain" / SID / ".system_generated" / "messages"
    sent.mkdir(parents=True)
    (sent / "m.json").write_text("{}")
    import os

    os.utime(sent / "m.json", (3, 3))  # written at 3 000 ms, after the turn began at 1 000
    assert conv.queued_prompt(1000) is False
    os.utime(sent / "m.json", (0.5, 0.5))
    assert conv.queued_prompt(1000) is True
