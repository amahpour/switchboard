"""What Talk reads aloud and what it takes for silence (DESIGN.md §65.4, #1259): the pure half of talk.js,
under node."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import child_env, node_for_tests

ROOT = Path(__file__).resolve().parents[2]
NODE, pytestmark = node_for_tests()


def run(call: str, *args: object) -> object:
    code = (
        "const t = require('./src/switchboard/web/static/talk.js');"
        "const args = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        f"process.stdout.write(JSON.stringify(t.{call}(...args)));"
    )
    done = subprocess.run(
        [NODE or "node", "-e", code],
        input=json.dumps(args),
        cwd=ROOT,
        env=child_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout)


@pytest.mark.parametrize(
    ("markdown", "aloud"),
    [
        ("**Done.** The `parse_port` tests pass.", "Done. The parse_port tests pass."),
        ("## Result\n\n- one thing\n- [x] another", "Result. one thing. another."),
        ("See [the run](https://example.com/runs/1).", "See the run."),
        ("It is at https://example.com/runs/1?x=2 now", "It is at a link now."),
        ("Fixed:\n```python\nx = 1\n```\nShip it?", "Fixed: There is code in the room. Ship it?"),
        ("```\nnever closed", "There is code in the room."),
        ("| a | b |\n|---|---|\n| 1 | 2 |", "a, b. 1, 2."),
        ("@alice it is *really* done 🎉", "alice it is really done."),
        ("Keep snake_case_names and 2 * 3 * 4.", "Keep snake_case_names and 2 * 3 * 4."),
        ("artifact: report.pdf | 2048 | sha256:ab | switchboard:file/1", "A file: report.pdf."),
        ("> quoted\n\nmine", "quoted. mine."),
        ("🎉", ""),
        ("", ""),
    ],
)
def test_a_message_is_read_as_words_not_as_markdown(markdown: str, aloud: str) -> None:
    """Marks, code, addresses and pictures are not words. Fails if a voice would say "asterisk", spell out
    an address or read a program."""
    assert run("speakable", markdown) == aloud


def test_a_long_message_stops_at_a_sentence_and_says_there_is_more() -> None:
    """About 40 seconds of a long message is read, to the end of a sentence. Fails if it is cut inside a word
    or read for minutes."""
    text = run("speakable", "This is one more sentence of it. " * 60)
    assert isinstance(text, str) and len(text) < 660
    assert text.endswith("sentence of it. The rest is in the room.")
    solid = run("speakable", "word " * 400)
    assert isinstance(solid, str) and solid.endswith("word. The rest is in the room.") and len(solid) < 660


def test_a_message_is_said_in_pieces_with_every_word_in_them() -> None:
    """Chrome drops the end of one long utterance, so none is over 200 characters, and joined they are the
    whole text: a number's point is not the end of a sentence. Fails if a word is lost or cut in two."""
    text = "It took 3.5 seconds. Was it slow? No! " + "a very long clause without an end " * 12 + "at last."
    pieces = run("pieces", text)
    assert isinstance(pieces, list) and max(map(len, pieces)) <= 200 and len(pieces) > 2
    assert " ".join(pieces).split() == text.split()
    assert pieces[0].startswith("It took 3.5 seconds. Was it slow? No!")


def test_silence_and_noises_are_not_words() -> None:
    """Whisper hears words in silence, and writes a noise as [MUSIC]: neither reaches the message box. Fails
    if an empty room is sent to the model, or a quiet voice is not."""
    quiet = [0.001, -0.001] * 8000
    voice = [*quiet[:8000], *([0.02, -0.02] * 1000), *quiet[:8000]]
    assert run("silent", quiet) is True and run("silent", voice) is False
    assert run("silent", []) is True
    assert run("cleaned", " [BLANK_AUDIO] ") == "" and run("cleaned", "(sighs) Ship  it.") == "Ship it."


def test_a_voice_of_the_devices_own_is_used_when_the_browser_also_has_online_ones() -> None:
    """Chrome lists Google's online voices beside the system's: the reply's text shouldn't go to them when the
    device can speak. An iPhone has only its own, and its choice stands. Fails if an online voice is picked,
    or a phone's own choice is overridden."""

    def voice(name: str, local: bool, lang: str = "en-US", default: bool = False) -> dict[str, object]:
        return {"name": name, "localService": local, "lang": lang, "default": default}

    online = voice("online", False)
    system, odd = voice("system", True, default=True), voice("odd", True)
    assert run("ownVoice", [online, odd, system], "en-US") == system
    british = voice("british", True, "en_GB")
    assert run("ownVoice", [online, odd, british], "en-GB") == british
    assert run("ownVoice", [odd, system], "en-US") is None
    assert run("ownVoice", [online, voice("hans", True, "de-DE")], "en-US") is None
    assert run("ownVoice", [], "en-US") is None
