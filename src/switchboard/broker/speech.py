"""The speech model's files, for the Talk button (DESIGN.md §65, #1259).

A person's own browser turns their speech into text, so the broker never gets any sound: all it does is
serve files. The code (a worker, transformers.js and onnxruntime's WebAssembly) ships with switchboard. The
model's weights, 44 MB, would be in every clone and every wheel for a feature some never use, so the broker
gets each file the first time a signed-in person's browser asks for it, and keeps it in ``<home>/speech``.

- **What it may fetch is fixed here**: seven files of one revision of one model, each with its size and
  sha256. Nothing a request says reaches the address: a name that is not in ``FILES`` is not found.
- **A file is kept only once its hash matches.** It is written beside its place and moved in whole, so a
  download that was cut, or changed on the way, is thrown away and never served.
- **One download at a time**, however many browsers ask, with a deadline for each.

A broker with no way out to the internet says so in words (``SpeechError``); a person can put the files in
the folder themselves, and they are checked the same way.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from switchboard.paths import UnsafePathError, ensure_private_dir

log = logging.getLogger("switchboard.speech")

# OpenAI's Whisper Tiny for English (Apache-2.0), as onnx-community converted it, 8-bit. The name carries the
# revision, so a browser may keep a file for good: another revision is another address.
REVISION = "794207fec2761281fe63a23a94b7e9f53a4efbc1"
MODEL = "whisper-tiny.en-" + REVISION[:8]
ENGINE = "engine-06ba0577.wasm"  # onnxruntime's WebAssembly, shipped gzipped; named by its sha256
SOURCE = "https://huggingface.co/onnx-community/whisper-tiny.en/resolve/" + REVISION + "/"
DEADLINE_S = 180.0
CHUNK = 1024 * 1024


@dataclass(frozen=True)
class ModelFile:
    size: int
    sha256: str


FILES: dict[str, ModelFile] = {
    "config.json": ModelFile(2197, "251ea843b5901a99efa58c0b99b8052c6019aa3e7d2baf46693a1128ff606233"),
    "generation_config.json": ModelFile(
        1646, "7b2e8451ed5f118e75fdd991409d72119d21d2fef1eba9723f68fb9c57fe5dc9"
    ),
    "preprocessor_config.json": ModelFile(
        339, "a6a76d28c93edb273669eb9e0b0636a2bddbb1272c3261e47b7ca6dfdbac1b8d"
    ),
    "tokenizer.json": ModelFile(2405679, "5eb60cec1e77aeeb6869a2bb5a8e01a84c3fe5d072d75369343021fe6f5310d0"),
    "tokenizer_config.json": ModelFile(
        282662, "93879c3dccdd4b976f709acd85b44778873f30c275e67026f30ca1e4c975230c"
    ),
    "onnx/encoder_model_quantized.onnx": ModelFile(
        10124993, "e93ec822f16a8fd264e7de972ad17d615ea7334b75a52d54c50c2e18dd503a25"
    ),
    "onnx/decoder_model_merged_quantized.onnx": ModelFile(
        30718858, "c0592d0749413c960569e1c7fb806b060d5d18f3ebad4a95cbf9a77dc6e9be52"
    ),
}


class SpeechError(Exception):
    """A model file that could not be had; the message is for the person."""


UNREACHABLE = (
    "The switchboard server couldn't download the speech model. It needs to reach huggingface.co once. "
    "Try again, or ask whoever runs the server."
)
WRONG = (
    "The speech model that arrived isn't the one switchboard expects, so the server didn't keep it. "
    "Try again later."
)
UNWRITABLE = "The switchboard server couldn't store the speech model. Ask whoever runs it to check its disk."


def matches(path: Path, want: ModelFile) -> bool:
    """Whether the file at ``path`` is exactly ``want``. The size first, so a cut file costs no hashing."""
    try:
        if path.stat().st_size != want.size:
            return False
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest() == want.sha256
    except OSError:
        return False


class SpeechFiles:
    def __init__(
        self,
        folder: Path,
        files: dict[str, ModelFile] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        disk_room: Callable[[int], bool] = lambda size: True,
    ) -> None:
        self.folder = folder / MODEL
        self.files = FILES if files is None else files
        self._transport = transport  # a test's stand-in for the network
        self._disk_room = disk_room  # the host's check before a write that grows the disk (§3.3)
        self._lock = asyncio.Lock()
        self._checked: set[str] = set()  # files whose hash this process has seen match

    async def get(self, name: str) -> Path | None:
        """Where the model's file ``name`` is, downloaded first if this home has no good copy; None for a
        name that is not one of the model's. ``SpeechError`` when it can't be had."""
        want = self.files.get(name)
        if want is None:
            return None
        path = self.folder / name
        if name in self._checked and path.is_file():
            return path
        async with self._lock:
            if name in self._checked and path.is_file():  # another request got it while this one waited
                return path
            if not await asyncio.to_thread(matches, path, want):
                await self._download(name, want, path)
            self._checked.add(name)
        return path

    async def _download(self, name: str, want: ModelFile, path: Path) -> None:
        part = path.with_name(path.name + ".part")
        try:
            if not self._disk_room(want.size):
                log.warning("speech model: no room on the disk for %s", name)
                raise SpeechError(UNWRITABLE)
            await asyncio.to_thread(self._make_folder, path.parent)
            async with asyncio.timeout(DEADLINE_S):
                digest = await self._fetch(name, want.size, part)
            if digest != want.sha256:
                log.warning("speech model: %s is not the file switchboard expects; it was thrown away", name)
                raise SpeechError(WRONG)
            await asyncio.to_thread(os.replace, part, path)
            log.info("speech model: got %s (%d bytes)", name, want.size)
        except (httpx.HTTPError, TimeoutError) as e:  # a TimeoutError is an OSError: this one goes first
            log.warning("speech model: couldn't download %s (%s)", name, type(e).__name__)
            raise SpeechError(UNREACHABLE) from None
        except (OSError, UnsafePathError) as e:
            log.warning("speech model: couldn't store %s (%s)", name, type(e).__name__)
            raise SpeechError(UNWRITABLE) from None
        finally:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(part.unlink, True)

    async def _fetch(self, name: str, size: int, part: Path) -> str:
        """Write the file to ``part`` and answer its sha256. Never more than one chunk past ``size``: an
        answer that goes on is cut there, and its hash can't match."""
        digest, got = hashlib.sha256(), 0
        wait = httpx.Timeout(30.0, connect=10.0)
        client = httpx.AsyncClient(follow_redirects=True, timeout=wait, transport=self._transport)
        async with client, client.stream("GET", SOURCE + name) as answer:
            answer.raise_for_status()
            f = await asyncio.to_thread(part.open, "wb")
            try:
                async for chunk in answer.aiter_bytes(CHUNK):
                    digest.update(chunk)
                    await asyncio.to_thread(f.write, chunk)
                    got += len(chunk)
                    if got > size:
                        break
            finally:
                await asyncio.to_thread(f.close)
        return digest.hexdigest()

    def _make_folder(self, parent: Path) -> None:
        ensure_private_dir(self.folder.parent)
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
