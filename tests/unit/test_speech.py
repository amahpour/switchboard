"""The speech model's files (DESIGN.md §65.3, #1259): fetched once from one pinned address, checked, kept.

Nothing here reaches the network: ``httpx.MockTransport`` stands in for huggingface.co.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import os
import re
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest

from switchboard.broker import speech
from switchboard.broker.speech import MODEL, SOURCE, ModelFile, SpeechError, SpeechFiles

STATIC = Path(speech.__file__).resolve().parents[1] / "web" / "static"
GOOD = b"the model's bytes" * 1000
NAME = "onnx/tiny.onnx"
FILES = {NAME: ModelFile(len(GOOD), hashlib.sha256(GOOD).hexdigest())}


def files(tmp_path: Path, answer: Callable[[httpx.Request], httpx.Response], **kw: object) -> SpeechFiles:
    return SpeechFiles(tmp_path / "speech", FILES, httpx.MockTransport(answer), **kw)  # type: ignore[arg-type]


def left(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "speech").rglob("*") if p.is_file())


async def test_a_file_is_downloaded_once_from_the_pinned_revision_and_kept(tmp_path: Path) -> None:
    """Many browsers ask at once and later: one request, to the address with the revision in it, and the file
    is in a folder only the broker's user can open. A new process checks the copy it finds and doesn't ask
    again. Fails if each request downloads, or the address is one that can change under the hash."""
    asked: list[str] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        await asyncio.sleep(0)  # let the others in
        return httpx.Response(200, content=GOOD)

    got = files(tmp_path, answer)  # type: ignore[arg-type]
    paths = await asyncio.gather(*(got.get(NAME) for _ in range(5)))
    assert asked == [SOURCE + NAME] and "/resolve/" + speech.REVISION + "/" in SOURCE
    assert {p.read_bytes() for p in paths if p} == {GOOD} and None not in paths
    assert (tmp_path / "speech").stat().st_mode & 0o077 == 0
    assert left(tmp_path) == ["tiny.onnx"]
    assert await files(tmp_path, answer).get(NAME) == paths[0]  # type: ignore[arg-type]
    assert len(asked) == 1


async def test_a_name_that_is_not_the_models_reaches_no_address(tmp_path: Path) -> None:
    """Only the listed names are files; anything else, a path out of the folder too, is not found and asks
    for nothing. Fails if a request can choose what the broker fetches or reads."""

    def answer(request: httpx.Request) -> httpx.Response:
        raise AssertionError(str(request.url))

    got = files(tmp_path, answer)
    for name in (
        "",
        "tiny.onnx",
        "../" + NAME,
        "onnx/../onnx/tiny.onnx",
        "https://example.com/x",
        NAME + "?",
    ):
        assert await got.get(name) is None
    assert not (tmp_path / "speech").exists()


@pytest.mark.parametrize("body", [GOOD[:-1] + b"X", GOOD[:-1], GOOD + b"X", b""])
async def test_a_file_that_is_not_the_pinned_one_is_thrown_away(tmp_path: Path, body: bytes) -> None:
    """Changed, cut or longer than it should be: refused in words, and nothing is left to be served later.
    Fails if a file is kept before its hash is known."""
    got = files(tmp_path, lambda r: httpx.Response(200, content=body))
    with pytest.raises(SpeechError, match="isn't the one"):
        await got.get(NAME)
    assert left(tmp_path) == []


async def test_a_spoiled_copy_on_disk_is_downloaded_again(tmp_path: Path) -> None:
    """A copy a full disk or a person cut short is replaced, not served. Fails if a file is trusted for being
    there."""
    at = tmp_path / "speech" / MODEL / NAME
    at.parent.mkdir(parents=True)
    (tmp_path / "speech").chmod(0o700)
    at.write_bytes(GOOD[:-1] + b"X")
    got = files(tmp_path, lambda r: httpx.Response(200, content=GOOD))
    assert await got.get(NAME) == at and at.read_bytes() == GOOD


@pytest.mark.parametrize("link", ["the old .part name", "the file", "the model's folder", "a folder in it"])
async def test_a_link_left_in_the_folder_is_never_followed(tmp_path: Path, link: str) -> None:
    """Something else that writes in the home leaves a link where a file or a folder of the model's goes: what
    it points at is not written, and not served as the model. Fails if a download can overwrite another file
    of the person's, or land outside ``speech/``."""
    outside = tmp_path / "outside"
    (outside / "onnx").mkdir(parents=True)
    for spare in (outside / "tiny.onnx", outside / "onnx" / "tiny.onnx"):
        spare.write_bytes(GOOD)  # the right bytes: a link to them isn't the model's file either
    victim = outside / "notes"
    victim.write_bytes(b"the person's own")
    at = tmp_path / "speech" / MODEL / NAME
    (tmp_path / "speech").mkdir(mode=0o700)
    if link in ("the old .part name", "the file"):
        at.parent.mkdir(parents=True)
        spot = at.with_name("tiny.onnx.part") if link != "the file" else at
        spot.symlink_to(victim if link != "the file" else outside / "tiny.onnx")
    else:
        spot = at.parent if link == "a folder in it" else at.parent.parent
        spot.parent.mkdir(exist_ok=True)
        spot.symlink_to(outside, target_is_directory=True)
    got = files(tmp_path, lambda r: httpx.Response(200, content=GOOD))
    before = sorted(outside.rglob("*"))
    if link in ("the model's folder", "a folder in it"):
        with pytest.raises(SpeechError, match="couldn't store"):
            await got.get(NAME)
    else:
        assert await got.get(NAME) == at and at.read_bytes() == GOOD and not at.is_symlink()
    assert sorted(outside.rglob("*")) == before and victim.read_bytes() == b"the person's own"


async def test_a_folder_swapped_for_a_link_after_the_file_was_checked_is_not_served(tmp_path: Path) -> None:
    """A file whose hash was seen to match is served without hashing it again, so its folder must still be the
    broker's own. Fails if a link put there later serves another file of the same size as the model."""
    got = files(tmp_path, lambda r: httpx.Response(200, content=GOOD))
    path = await got.get(NAME)
    assert path is not None
    outside = tmp_path / "outside"
    path.parent.rename(outside)
    (outside / path.name).write_bytes(b"X" * len(GOOD))
    path.parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(SpeechError, match="couldn't store"):
        await got.get(NAME)
    assert (outside / path.name).read_bytes() == b"X" * len(GOOD)


async def test_a_request_that_goes_away_leaves_the_next_download_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first request is cancelled while its thread is moving the file into place, and the thread finishes
    in the middle of the next request's download. Fails if two downloads share a file, so that the late one
    moves away what the other is still writing."""
    started, release, moved = threading.Event(), threading.Event(), threading.Event()
    replace = os.replace

    def slow(src: str, dst: str) -> None:
        if started.is_set():
            return replace(src, dst)
        started.set()
        release.wait(20)
        try:
            replace(src, dst)
        finally:
            moved.set()

    async def halves() -> AsyncIterator[bytes]:
        yield GOOD[: len(GOOD) // 2]
        release.set()
        assert await asyncio.to_thread(moved.wait, 20)
        yield GOOD[len(GOOD) // 2 :]

    bodies: list[bytes | AsyncIterator[bytes]] = [GOOD, halves()]
    monkeypatch.setattr(speech, "CHUNK", 1000)
    monkeypatch.setattr(speech.os, "replace", slow)
    got = files(tmp_path, lambda r: httpx.Response(200, content=bodies.pop(0)))
    first = asyncio.create_task(got.get(NAME))
    assert await asyncio.to_thread(started.wait, 20)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    path = await got.get(NAME)
    assert path is not None and path.read_bytes() == GOOD and not bodies
    assert left(tmp_path) == ["tiny.onnx"]


async def test_no_way_out_is_said_in_words_and_tried_again_next_time(tmp_path: Path) -> None:
    """No internet, or a refusal from the other end: the message says what the server needs, holds no address
    or error text of the library's, and the next request tries again. Fails if a failure is remembered."""
    answers: list[httpx.Response | Exception] = [
        httpx.ConnectError("no route to 10.0.0.1"),
        httpx.Response(404),
        httpx.Response(200, content=GOOD),
    ]

    def answer(request: httpx.Request) -> httpx.Response:
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    got = files(tmp_path, answer)
    for _ in range(2):
        with pytest.raises(SpeechError) as e:
            await got.get(NAME)
        assert str(e.value) == speech.UNREACHABLE and "10.0.0.1" not in str(e.value)
    path = await got.get(NAME)
    assert path is not None and path.read_bytes() == GOOD


async def test_the_hosts_disk_check_is_asked_before_a_byte_is_written(tmp_path: Path) -> None:
    """A host that has no room for the file refuses it (§3.3), as for an upload. Fails if it is not asked, or
    asked after the download."""
    sizes: list[int] = []

    def room(size: int) -> bool:
        sizes.append(size)
        return False

    got = files(tmp_path, lambda r: httpx.Response(200, content=GOOD), disk_room=room)
    with pytest.raises(SpeechError, match="couldn't store"):
        await got.get(NAME)
    assert sizes == [len(GOOD)] and not (tmp_path / "speech").exists()


def test_the_worker_asks_for_the_files_the_broker_has() -> None:
    """The names are written on both sides: the model's folder, the engine's (named by its own sha256), and
    the total the percentage is of. Fails if one side is updated alone, which would be a 404 for everyone."""
    worker = (STATIC / "speech-worker.js").read_text()
    engine = gzip.decompress((STATIC / "vendor/speech/ort-wasm-simd-threaded.wasm.gz").read_bytes())
    assert f"const MODEL = '{MODEL}';" in worker and f"const ENGINE = '/speech/{speech.ENGINE}';" in worker
    assert speech.ENGINE == f"engine-{hashlib.sha256(engine).hexdigest()[:8]}.wasm"
    total = re.search(r"const BYTES = (\d+);", worker)
    assert total and int(total[1]) == len(engine) + sum(f.size for f in speech.FILES.values())
