"""What the page takes for a picture, from its first bytes (DESIGN.md §53, #1266): the pure half of
pictures.js, under node. What it draws is in tests/e2e/test_attachments_ui.py."""

from __future__ import annotations

import json
import struct
import subprocess
from pathlib import Path

import pytest
from conftest import child_env, node_for_tests

ROOT = Path(__file__).resolve().parents[2]
NODE, pytestmark = node_for_tests()


def run(call: str, *args: object) -> object:
    code = (
        "const p = require('./src/switchboard/web/static/pictures.js');"
        "const args = JSON.parse(require('fs').readFileSync(0, 'utf8'))"
        # one byte into its buffer: a view that forgets its offset reads the wrong numbers
        ".map(a => a && a.hex !== undefined"
        " ? new Uint8Array(Buffer.from('00' + a.hex, 'hex')).subarray(1) : a);"
        f"process.stdout.write(JSON.stringify(p.{call}(...args)));"
    )
    done = subprocess.run(
        [NODE or "node", "-e", code],
        input=json.dumps([{"hex": a.hex()} if isinstance(a, bytes) else a for a in args]),
        cwd=ROOT,
        env=child_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout)


PNG = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 640, 480) + bytes(9)


def gif(screen: tuple[int, int], frame: tuple[int, int, int, int], colors: int = 0) -> bytes:
    """A GIF's first bytes: its screen, ``2 ** (colors + 1)`` shared colours, a comment and a timing block,
    then the first picture's place and size."""
    table = bytes(3 << (colors + 1)) if colors else b""
    head = b"GIF89a" + struct.pack("<HHBBB", *screen, 0x80 | colors if colors else 0, 0, 0) + table
    notes = b"\x21\xfe\x03\x2c\x2c\x2c\x02\x2c\x2c\x00" + b"\x21\xf9\x04\x00\x00\x00\x00\x00"
    return head + notes + b"\x2c" + struct.pack("<HHHHB", *frame, 0) + bytes(8)


GIF = gif((640, 480), (0, 0, 640, 480), colors=7)
# an APP0, a fill byte, a Huffman table (0xc4 is no frame), then the frame: height before width
JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(9)
    + b"\xff\xff\xc4\x00\x04\x11\x22"
    + b"\xff\xc2\x00\x11\x08" + struct.pack(">HH", 480, 640) + bytes(10)
)  # fmt: skip


def webp(kind: bytes, body: bytes) -> bytes:
    return b"RIFF" + struct.pack("<I", 100) + b"WEBP" + kind + struct.pack("<I", len(body)) + body + bytes(20)


LOSSY = webp(b"VP8 ", b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", 640 | 0x4000, 480))
LOSSLESS = webp(b"VP8L", b"\x2f" + struct.pack("<I", (640 - 1) | (480 - 1) << 14))
EXTENDED = webp(b"VP8X", bytes(4) + (639).to_bytes(3, "little") + (479).to_bytes(3, "little"))


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        (PNG, "png"),
        (GIF, "gif"),
        (JPEG, "jpeg"),
        (LOSSY, "webp"),
        (LOSSLESS, "webp"),
        (EXTENDED, "webp"),
    ],
    ids=["png", "gif", "jpeg", "webp", "webp lossless", "webp extended"],
)
def test_a_pictures_kind_and_size_come_from_its_header(data: bytes, kind: str) -> None:
    """The size decides whether it is decoded at all, so each format's own header is read. Fails if a width
    and a height are swapped, or an offset is off."""
    assert run("read", data) == {"type": f"image/{kind}", "width": 640, "height": 480}


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x89PNG\r\n\x1a\n",  # the signature and nothing after it
        b"\x89PNG\r\n\x1a\n" + bytes(60),  # no IHDR
        PNG[:16] + bytes(8) + PNG[24:],  # no width and no height
        b"\xff\xd8\xff\xda" + b"\x00\x02" + bytes(60),  # a JPEG whose frame never comes
        b"\xff\xd8\xff\xe0\x00\x00" * 20,  # a segment with no length
        webp(b"ALPH", bytes(10)),
        b'<svg xmlns="http://www.w3.org/2000/svg" width="640" height="480"></svg>',
        b"%PDF-1.7" + bytes(60),
        b"<!doctype html><script>alert(1)</script>" + bytes(20),
    ],
    ids=["empty", "cut", "no IHDR", "zero", "no frame", "no length", "webp chunk", "svg", "pdf", "html"],
)
def test_anything_else_is_not_a_picture(data: bytes) -> None:
    """SVG is markup, not pixels, and a damaged header has no size to trust: neither is given to the decoder.
    Fails if a kind is taken from less than the header, or the scan of a JPEG never ends."""
    assert run("read", data) is None


@pytest.mark.parametrize("colors", [0, 1, 7])
def test_a_gif_is_as_large_as_its_first_picture(colors: int) -> None:
    """A GIF states a screen, then its first picture's own place and size, and a decoder makes room for the
    larger. Fails if only the screen is read: 1 by 1 px could be 65535 by 65535 once decoded, past the
    limit. A GIF cut off before its first picture has no size to trust."""
    big = gif((1, 1), (5, 6, 60000, 50000), colors)
    assert run("read", big) == {"type": "image/gif", "width": 60005, "height": 50006}
    small = gif((640, 480), (10, 10, 20, 20), colors)
    assert run("read", small) == {"type": "image/gif", "width": 640, "height": 480}
    assert run("read", big[: -(8 + 10)] + b"\x3b" + bytes(20)) is None


def test_a_picture_is_shrunk_to_fit_and_never_stretched() -> None:
    assert run("fit", 100, 50, [720, 600]) == [100, 50]
    assert run("fit", 1440, 600, [720, 600]) == [720, 300]
    assert run("fit", 100, 6000, [720, 600]) == [10, 600]
    assert run("fit", 1, 60000, [720, 600]) == [1, 600]


@pytest.mark.parametrize(
    ("name", "drawn"),
    [("a.png", True), ("A.JPEG", True), ("x.jpg", True), ("x.webp", True), ("x.gif", True), ("x.svg", False),
     ("x.png.txt", False), ("png", False), ("notes.pdf", False)],
)  # fmt: skip
def test_which_names_are_tried(name: str, drawn: bool) -> None:
    """Only a file that says it is a picture is fetched to be drawn. Fails if every file is, or an SVG is."""
    assert run("isPicture", name) is drawn
