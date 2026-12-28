"""The speech model's files, for the Talk button (DESIGN.md §65, #1259).

A person's own browser turns their speech into text, so the broker never gets any sound: all it does is
serve files. The code (a worker, transformers.js and onnxruntime's WebAssembly) ships with switchboard. The
model's weights, 44 MB, would be in every clone and every wheel for a feature some never use, so the broker
gets each file the first time a signed-in person's browser asks for it, and keeps it in ``<home>/speech``.

- **What it may fetch is fixed here**: seven files of one revision of one model, each with its size and
  sha256. Nothing a request says reaches the address: a name that is not in ``FILES`` is not found.
- **A file reaches the disk only once its hash matches.** Until then it is in memory, 30 MB at most, so a
  download that was cut, or changed on the way, is never on the disk. It is written under a new name of its
  own beside its place, and moved in whole, in one step that a request going away can't leave half done.
- **No link is followed**, not at the file and not at its folders: a link there is replaced or refused.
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
import stat
import tempfile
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


def there(path: Path, want: ModelFile, top: Path) -> bool:
    """Whether a file of the right size is at ``path``, and no link is, there or at a folder from ``top``."""
    try:
        if any(folder.is_symlink() for folder in path.parents if folder.is_relative_to(top)):
            return False
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == want.size


def matches(path: Path, want: ModelFile, top: Path) -> bool:
    """Whether the file at ``path`` is exactly ``want``. The size first, so a cut file costs no hashing."""
    try:
        if not there(path, want, top):
            return False
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest() == want.sha256
    except OSError:
        return False


def store(data: bytearray, path: Path, top: Path) -> None:
    """Put ``data`` at ``path``, whole or not at all; ``top`` is the one folder above the model's. Blocking,
    and one call: it runs on in its thread when the request that began it is gone, so it cleans up itself."""
    ensure_private_dir(top)
    for folder in (top / path.relative_to(top).parts[0], path.parent):
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink():
            raise UnsafePathError(f"{folder} is a link")
    fd, part = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(part, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(part)
        raise


class SpeechFiles:
    def __init__(
        self,
        folder: Path,
        files: dict[str, ModelFile] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        disk_room: Callable[[int], bool] = lambda size: True,
    ) -> None:
        self.top = folder  # <home>/speech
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
        if name in self._checked and there(path, want, self.top):
            return path
        async with self._lock:
            if name in self._checked and there(
                path, want, self.top
            ):  # another request got it while this one waited
                return path
            if not await asyncio.to_thread(matches, path, want, self.top):
                await self._download(name, want, path)
            self._checked.add(name)
        return path

    async def _download(self, name: str, want: ModelFile, path: Path) -> None:
        try:
            if not self._disk_room(want.size):
                log.warning("speech model: no room on the disk for %s", name)
                raise SpeechError(UNWRITABLE)
            async with asyncio.timeout(DEADLINE_S):
                data = await self._fetch(name, want.size)
            if await asyncio.to_thread(lambda: hashlib.sha256(data).hexdigest()) != want.sha256:
                log.warning("speech model: %s is not the file switchboard expects; it was thrown away", name)
                raise SpeechError(WRONG)
            await asyncio.to_thread(store, data, path, self.top)
            log.info("speech model: got %s (%d bytes)", name, want.size)
        except (httpx.HTTPError, TimeoutError) as e:  # a TimeoutError is an OSError: this one goes first
            log.warning("speech model: couldn't download %s (%s)", name, type(e).__name__)
            raise SpeechError(UNREACHABLE) from None
        except (OSError, UnsafePathError) as e:
            log.warning("speech model: couldn't store %s (%s)", name, type(e).__name__)
            raise SpeechError(UNWRITABLE) from None

    async def _fetch(self, name: str, size: int) -> bytearray:
        """The file, never more than one chunk past ``size``: an answer that goes on is cut there, and its
        hash can't match."""
        data = bytearray()
        wait = httpx.Timeout(30.0, connect=10.0)
        client = httpx.AsyncClient(follow_redirects=True, timeout=wait, transport=self._transport)
        async with client, client.stream("GET", SOURCE + name) as answer:
            answer.raise_for_status()
            async for chunk in answer.aiter_bytes(CHUNK):
                data += chunk
                if len(data) > size:
                    break
        return data
