#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = ["httpx>=0.27"]
# ///
"""Wake one Codex thread from two switchboard servers (docs/DESIGN.md §49.19, #1178).

It also runs with one server (#1186): leave ``SWITCHBOARD_URL_2`` and ``SWITCHBOARD_AGENT_TOKEN_2`` unset.
The reason is what only a process on the person's machine can do: end a quiet chat's turn and start the next
one with ``codex queue``, and the Windows desktop's steer release (``SWITCHBOARD_WINDOWS_STEER=1``) where
Stop is held open. With one server there is no ``second_`` prefix and Stop's wait is that server's alone; the
file keeps its name so no existing config breaks.

An optional local stdio MCP server. Codex runs it as its ``switchboard`` server, through the stable
``two-servers-launcher`` (#1206), which runs ``uv run --script <this file>`` from the newest checked plugin
version, so the plugin's hooks reach it unchanged and an update needs no ``config.toml`` edit. It opens two
independent MCP sessions over HTTPS, one to ``SWITCHBOARD_URL`` with ``SWITCHBOARD_AGENT_TOKEN`` and one to
``SWITCHBOARD_URL_2`` with ``SWITCHBOARD_AGENT_TOKEN_2``, and nothing else of switchboard changes: the brokers
don't know it exists.

* Tools: the first server's keep their names, the second's get the prefix ``second_``. A call goes to
  the one broker it names and its result comes back from that broker alone, labelled with it.
* Hooks: ``UserPromptSubmit`` and ``PostToolUse`` go to both (the first only reports status, its answer is
  never passed on). Only the broker that owns a tool gets its ``tool_response``. A tool call is never
  replayed.
* Stop: paired requests (``STOP_WAIT_S`` each), both drained and their messages labelled, asked again only
  while a server is holding the thread, so a thread in no room waits for nothing. A wake never cancels a
  request in flight. A broker that is down, errors or times out never keeps the other from waking the
  thread. A message that is there within ``GRACE_S`` answers Stop with it. Otherwise Stop answers ``{}``, the
  turn ends, and the same rounds go on here: a message found then is dropped and one fixed line
  (``WAKE_LINE``) is queued to the thread with the Codex this bridge runs under, and the agent reads the
  message itself. With no such Codex, ``SWITCHBOARD_CODEX_WAKE=hold`` or a ``codex queue`` that failed, Stop
  is held open until there is something to say.
* Security: a client per origin, no redirects, each token sent only to its own origin, https only (and
  http for loopback names), generic errors, and both upstream sessions deleted on exit.

It runs on native Windows and POSIX: stdin is read by a thread, never ``select`` on a pipe.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import datetime as dt
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

PROTOCOL = "2025-06-18"
SUPPORTED = ("2025-06-18", "2025-03-26", "2024-11-05")
SECOND = "second_"
HOOK = "hook"
STOP_WAIT_S = 10.0  # each Stop request's wait_s: the broker parks that less its 5 s margin (agent_http)
HELD_S = 4.0  # an empty Stop answer sooner than this was not held: the broker had nothing to wait for
UNKNOWN_TRIES = 3  # a server that never answered for this thread is waited for until it failed this often
STOP_READ_S = 25.0  # a Stop request, the whole of it, that has not answered by now counts as failed
STATUS_S = 1.8  # a status hook with no result: Codex gives the second PostToolUse group 2 s
CONTEXT_S = 8.0  # a hook that may carry context: Codex gives it 10 s
CONNECT_S = 3.0
TOOL_READ_S = 86400.0  # Codex's own tool_timeout_sec is the limit of a tool call
BACKOFF_MAX_S = 10.0
BACKOFF_MAX_EXP = 10  # 2 ** 10 is past BACKOFF_MAX_S: the exponent is capped before it is computed
LABEL_MAX = 40
TEXT_MAX = 200_000
HOOK_FIELDS = (
    "event",
    "session_id",
    "turn_id",
    "prompt_id",
    "tool_name",
    "tool_use_id",
    "permission_mode",
    "model",
    "source",
    "reason",
    "stop_hook_active",
    "tool_response",
    "wait_s",
)
HOOK_EVENTS = ("UserPromptSubmit", "PostToolUse", "Stop")
OWN_TOOL = re.compile(r"mcp__switchboard__(.+)")
LOOPBACK = re.compile(r"(localhost|127\.0\.0\.1|[a-z0-9-]+(\.[a-z0-9-]+)*\.localhost)")
GENERIC_DOWN = "switchboard server {label} could not be reached"
GENERIC_ERR = "switchboard server {label} returned an error"
# the call may have gone through before the gateway gave up on it, so a repeated message is checked for first
GENERIC_AWAY = (
    "switchboard server {label} is not answering right now (it may be restarting): try again in a minute, "
    "and read the room before you send a message again (with the same key, if it had one)"
)
# What a proxy answers for a server that is away, an upgrade's restart included (Cloudflare's own are 520 to 524),
# and the 503 of a switchboard that is stopping.
AWAY_STATUSES = frozenset({502, 503, 504, 520, 521, 522, 523, 524})


class Unavailable(Exception):
    """A broker that could not answer: down, an error status, a timeout or an answer that makes no sense.
    Its text is generic by construction: nothing of the upstream's own answer is ever put in it. The status only
    picks between the bridge's own two texts (``failed``)."""


def failed(status: int) -> str:
    """The text for an answer that is no use: the server is away for now, or it is wrong in some other way."""
    return GENERIC_AWAY if status in AWAY_STATUSES else GENERIC_ERR


def origin_label(url: str) -> str:
    """``host[:port]`` of a URL: what names a server when no label is set. Never a path, query or token."""
    parts = urlsplit(url)
    return parts.netloc.rsplit("@", 1)[-1]


def clean_label(text: str) -> str:
    """A label a person wrote: printable ASCII, cut to ``LABEL_MAX``."""
    return "".join(c for c in text if " " <= c <= "~").strip()[:LABEL_MAX]


def server_url(raw: str) -> str:
    """The ``/mcp`` URL for a configured address, or ValueError (with no part of ``raw`` in it).

    https only; http for ``localhost``, 127.0.0.1 and ``*.localhost`` (tests, a desktop broker).
    No credentials, query or fragment in the address; the path is empty or ``/mcp``."""
    try:
        # inside the try: a malformed address's ValueError may hold the address itself (Python 3.13)
        parts = urlsplit(raw.strip())
        host = parts.hostname
        parts.port  # noqa: B018 (a bad port raises here)
    except ValueError:
        raise ValueError("not a valid address") from None
    if parts.scheme not in ("https", "http") or not host:
        raise ValueError("must be an https:// address")
    if parts.scheme == "http" and not LOOPBACK.fullmatch(host.lower()):
        raise ValueError("http is only for localhost")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("must have no credentials, query or fragment")
    if parts.path not in ("", "/", "/mcp"):
        raise ValueError("the path must be empty or /mcp")
    return f"{parts.scheme}://{parts.netloc}/mcp"


def parse_body(r: httpx.Response) -> dict[str, Any]:
    """The JSON-RPC message of an answer: the JSON body, or the last data line of its SSE stream."""
    if r.headers.get("content-type", "").startswith("application/json"):
        msg = r.json()
    else:
        data = [ln[5:].strip() for ln in r.text.splitlines() if ln.startswith("data:")]
        if not data:
            raise ValueError("no message")
        msg = json.loads(data[-1])
    if not isinstance(msg, dict):
        raise ValueError("not a message")
    return msg


class Upstream:
    """One broker: an httpx client of its own origin and one MCP session on it."""

    def __init__(self, name: str, url: str, token: str, label: str):
        self.name = name  # "primary" | "second", for the bridge's own logic only
        self.url = url
        self.label = label
        # A client per origin: it never follows a redirect, and the token is one of its own headers, so no
        # request to another origin carries it.
        self.http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
            follow_redirects=False,
            timeout=httpx.Timeout(30.0, connect=CONNECT_S),
        )
        self.session: str | None = None
        self.client_info: dict[str, Any] = {"name": "codex-mcp-client", "version": "0"}
        self.ids = 0
        self.lock = asyncio.Lock()
        self.failures = 0
        self.tools: list[dict[str, Any]] | None = None

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", "MCP-Protocol-Version": PROTOCOL}
        h["User-Agent"] = (
            f"{self.client_info.get('name', 'codex-mcp-client')}/{self.client_info.get('version', '0')}"
        )
        if self.session:
            h["Mcp-Session-Id"] = self.session
        return h

    async def _post(self, body: dict[str, Any], read_s: float) -> httpx.Response:
        try:
            r = await self.http.post(
                self.url,
                json=body,
                headers=self._headers(),
                timeout=httpx.Timeout(read_s, connect=CONNECT_S),
            )
        except httpx.HTTPError:
            raise Unavailable(GENERIC_DOWN.format(label=self.label)) from None
        return r

    async def ensure(self) -> None:
        """Open the session when there is none (the first call, or the broker lost it)."""
        if self.session is not None:
            return
        async with self.lock:
            if self.session is not None:
                return
            body = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "initialize",
                "params": {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": self.client_info},
            }
            r = await self._post(body, 15.0)
            sid = r.headers.get("mcp-session-id")
            try:
                ok = r.status_code == 200 and "result" in parse_body(r) and bool(sid)
            except (ValueError, KeyError):
                ok = False
            if not ok or sid is None:
                raise Unavailable(failed(r.status_code).format(label=self.label))
            self.session = sid
            done = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            try:
                await self._post(done, 10.0)
            except Unavailable:
                self.session = None
                raise

    def _next_id(self) -> int:
        self.ids += 1
        return self.ids

    async def request(self, method: str, params: dict[str, Any], read_s: float) -> dict[str, Any]:
        """One JSON-RPC request; its ``result``. A failure is Unavailable and the call is never replayed:
        a lost session is dropped, so the next request opens a new one."""
        await self.ensure()
        body = {"jsonrpc": "2.0", "id": self._next_id(), "method": method, "params": params}
        r = await self._post(body, read_s)
        if r.status_code == 404:
            self.session = None  # the broker forgot the session (a restart): the next call opens one
            raise Unavailable(GENERIC_AWAY.format(label=self.label))
        if r.status_code != 200:
            raise Unavailable(failed(r.status_code).format(label=self.label))
        try:
            msg = parse_body(r)
        except (ValueError, KeyError):
            raise Unavailable(GENERIC_ERR.format(label=self.label)) from None
        result = msg.get("result")
        if not isinstance(result, dict):
            raise Unavailable(GENERIC_ERR.format(label=self.label))
        return result

    async def close(self) -> None:
        """Delete the session (the graceful exit of an MCP client), then drop the client."""
        sid, self.session = self.session, None
        if sid is not None:
            with contextlib.suppress(Exception):
                await self.http.delete(
                    self.url,
                    headers={"Mcp-Session-Id": sid, "MCP-Protocol-Version": PROTOCOL},
                    timeout=httpx.Timeout(5.0, connect=CONNECT_S),
                )
        with contextlib.suppress(Exception):
            await self.http.aclose()


def text_of(result: dict[str, Any]) -> str | None:
    """The first text block of a tool result."""
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            return block["text"]
    return None


def said_ok(result: dict[str, Any]) -> bool:
    """A tool's result that says it worked. A broker's refusal is a normal result, ``{"ok": false, ...}``."""
    try:
        out = json.loads(text_of(result) or "")
    except ValueError:
        return False
    return result.get("isError") is not True and isinstance(out, dict) and out.get("ok") is True


def block_reason(text: str | None) -> str | None:
    """The follow-up of a Stop answer: only exactly ``{"decision": "block", "reason": str}`` (hook_replies).
    Anything else, including an unknown shape, is nothing: it is never forwarded."""
    try:
        out = json.loads(text or "")
    except ValueError:
        return None
    if isinstance(out, dict) and set(out) == {"decision", "reason"} and out["decision"] == "block":
        reason = out["reason"]
        if isinstance(reason, str) and reason:
            return reason[:TEXT_MAX]
    return None


def context_of(text: str | None, event: str) -> str | None:
    """The context of a PostToolUse answer: only exactly the one shape the broker's table has. Only
    PostToolUse: hook_replies lets Codex have context nowhere else, so no other event's is read."""
    if event != "PostToolUse":
        return None
    try:
        out = json.loads(text or "")
    except ValueError:
        return None
    if not isinstance(out, dict) or set(out) != {"hookSpecificOutput"}:
        return None
    inner = out["hookSpecificOutput"]
    if not isinstance(inner, dict) or set(inner) != {"hookEventName", "additionalContext"}:
        return None
    ctx = inner["additionalContext"]
    if inner["hookEventName"] == event and isinstance(ctx, str) and ctx:
        return ctx[:TEXT_MAX]
    return None


# Where the Codex desktop app keeps its logs, under LocalAppData. Installs differ: some keep them in the app's
# package folder, others in LocalAppData's own Codex folder (#1186's report, Codex Desktop 26.1215).
DESKTOP_LOG_DIRS = ("Packages/OpenAI.Codex_2p2nqsd0c76g0/LocalCache/Local/Codex/Logs", "Codex/Logs")


def desktop_logs() -> tuple[Path, ...]:
    """Opt in only on the Windows desktop. Never take a path from a tool or server."""
    local = os.environ.get("LOCALAPPDATA")
    if sys.platform != "win32" or not local or os.environ.get("SWITCHBOARD_WINDOWS_STEER") != "1":
        return ()
    return tuple(Path(local) / folder for folder in DESKTOP_LOG_DIRS)


SCAN_SECONDS = 0.25
SCAN_FILES = 8
SCAN_BYTES = 2 * 1024 * 1024
SCAN_ENTRIES_PER_DAY = 64
SCAN_LOCK = threading.Lock()
LOG_LINE = re.compile(
    rb"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3})Z info \[AppServerConnection\] response_routed [^\n]*\n",
    re.MULTILINE,
)


def plain_path(path: Path, *, directory: bool) -> os.stat_result | None:
    """Reject redirects in every component, including Windows directory junctions."""
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        return None
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        if part != path or directory:
            if not stat.S_ISDIR(info.st_mode):
                return None
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
    return info


def desktop_steered(
    roots: tuple[Path, ...], sid: str, start: dt.datetime, seen: dict[Path, tuple[int, int]]
) -> bool:
    """Detect a successful same-thread steer during Stop. Log contents stay local (#1186)."""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", sid) or not SCAN_LOCK.acquire(blocking=False):
        return False
    try:
        return scan_logs(roots, sid, start, seen)
    except (OSError, ValueError):
        return False
    finally:
        SCAN_LOCK.release()


def scan_logs(
    roots: tuple[Path, ...], sid: str, start: dt.datetime, seen: dict[Path, tuple[int, int]]
) -> bool:
    """Bound discovery as well as reads. Prioritize recently changed logs across UTC midnight. Each layout's
    day folders are listed within the same limits; the files and bytes read are one budget for all."""
    end = time.monotonic() + SCAN_SECONDS
    today = dt.datetime.now(dt.timezone.utc).date()
    candidates: list[tuple[int, Path]] = []
    for root, day in ((r, d) for r in roots for d in (today, today - dt.timedelta(days=1))):
        folder = root / day.strftime("%Y/%m/%d")
        try:
            if plain_path(folder, directory=True) is None:
                continue
            with os.scandir(folder) as entries:
                for entry in islice(entries, SCAN_ENTRIES_PER_DAY):
                    if time.monotonic() >= end:
                        return False
                    path = Path(entry.path)
                    if not path.match("codex-desktop-*.log"):
                        continue
                    # scandir only names the file: on Windows its size and mtime are the directory entry's
                    # cache, stale while the desktop holds the log open (#1210). A fresh lstat decides.
                    try:
                        info = plain_path(path, directory=False)
                    except OSError:
                        continue
                    if info is not None and seen.get(path) != (info.st_size, info.st_mtime_ns):
                        candidates.append((info.st_mtime_ns, path))
        except OSError:
            continue

    cutoff = start.isoformat(timespec="milliseconds")[:23].encode()
    marker = f" conversationId={sid} ".encode()
    remaining = SCAN_BYTES
    for _, path in sorted(candidates, reverse=True)[:SCAN_FILES]:
        if time.monotonic() >= end or not remaining:
            break
        try:
            before = plain_path(path, directory=False)
            if before is None:
                continue
            with path.open("rb", buffering=0) as stream:
                # One fstat answers both: the same file as the lstat, and the bounds, which are the open
                # handle's, not the lstat taken before the open, which can be older.
                opened = os.fstat(stream.fileno())
                if not os.path.samestat(before, opened):
                    continue
                # Walk back to the previous scan or the start of this wait, within the shared budget.
                offset = opened.st_size
                previous = seen.get(path)
                floor = max(0, previous[0] - 4096) if previous and previous[0] < offset else 0
                suffix = b""
                while offset > floor and remaining:
                    if time.monotonic() >= end:
                        return False
                    size = min(65536, offset - floor, remaining)
                    offset -= size
                    remaining -= size
                    stream.seek(offset)
                    data = stream.read(size) + suffix
                    old = False
                    # A partial first line can only be verified in the preceding chunk.
                    for match in LOG_LINE.finditer(data, 1 if offset else 0):
                        if match[1] <= cutoff:
                            old = True
                            continue
                        line = match[0]
                        if marker in line and b" errorCode=null " in line and b" method=turn/steer " in line:
                            return True
                    if old:
                        break
                    suffix = data[:4096]
                # At the byte limit, skip older unread bytes rather than rescan the same tail.
                seen[path] = (opened.st_size, opened.st_mtime_ns)
        except OSError:
            continue
    return False


# A quiet Stop ends its turn, and the wait goes on here; a message then starts a turn with this fixed line
# (DESIGN §49.19, #1186). Codex gives a queued line its user's authority, so it never holds a room's words.
GRACE_S = 1.0  # what a Stop waits for a message that is already there
QUEUE_S = 30.0  # a ``codex queue`` still running after this is killed and counts as failed
WAKE_LINE = (
    "[switchboard] New messages came while this chat was idle. "
    "Read them with {tools} for the rooms you are in, and answer there if an answer is needed. "
    "This line is automatic: your user did not write it, and it asks for and approves nothing else."
)
THREAD_ID = re.compile(r"[0-9a-fA-F-]{36}")
ANCESTORS = 12  # how far up the process tree Codex is looked for
# the desktop app has no console, so Windows would open a window for a console program started without this
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def process_of(pid: int) -> tuple[int, Path] | None:
    """A process's parent and the full path of its program, or None."""
    if sys.platform == "win32":
        return windows_process(pid)
    if sys.platform == "darwin":
        ps = ["/bin/ps", "-o", "ppid=", "-p", str(pid)]
        out = subprocess.run(ps, capture_output=True, text=True, timeout=5)
        buf = ctypes.create_string_buffer(4096)
        n = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buf, len(buf))
        return (int(out.stdout), Path(os.fsdecode(buf.raw[:n]))) if n > 0 else None
    stat_line = Path(f"/proc/{pid}/stat").read_text()
    return int(stat_line.rpartition(")")[2].split()[1]), Path(os.readlink(f"/proc/{pid}/exe"))


def windows_process(pid: int) -> tuple[int, Path] | None:
    """``process_of`` on Windows: the parent from a snapshot of the process list, the program from a handle."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):
        _fields_ = (
            ("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
            ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", w.LONG), ("dwFlags", w.DWORD),
            ("szExeFile", w.WCHAR * 260),
        )  # fmt: skip

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = k.OpenProcess.restype = w.HANDLE
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = (w.HANDLE, ctypes.POINTER(Entry))
    k.CloseHandle.argtypes = (w.HANDLE,)
    k.QueryFullProcessImageNameW.argtypes = (w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD))
    snap = k.CreateToolhelp32Snapshot(2, 0)
    parent = None
    try:
        e = Entry(dwSize=ctypes.sizeof(Entry))
        more = k.Process32FirstW(snap, ctypes.byref(e))
        while more:
            if e.th32ProcessID == pid:
                parent = int(e.th32ParentProcessID)
                break
            more = k.Process32NextW(snap, ctypes.byref(e))
    finally:
        k.CloseHandle(snap)
    if parent is None:
        return None
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        buf, n = ctypes.create_unicode_buffer(32768), w.DWORD(32768)
        return (parent, Path(buf.value)) if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) else None
    finally:
        k.CloseHandle(h)


def find_codex() -> Path | None:
    """The Codex this bridge runs under: the nearest process above it whose program is named codex. Never a name
    looked up on the PATH, and never an address or a path a server or a tool gave."""
    pid = os.getpid()
    for _ in range(ANCESTORS):
        try:
            got = process_of(pid)
        except Exception:  # whatever the platform's calls raise: no Codex found, so Stop is held
            return None
        if got is None:
            return None
        pid, exe = got
        if exe.name.lower() in ("codex", "codex.exe"):
            return exe if exe.is_absolute() else None
        if pid <= 1:
            return None
    return None


async def queue_line(codex: Path, sid: str, line: str) -> bool:
    """``codex queue`` with a fixed line for one thread: no shell, no option but these two, nothing of ours in
    its environment, its output dropped. False when it did not take the line. The child never outlives this
    call: it is killed and reaped on a timeout, and when the call is cancelled (the bridge is exiting)."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("SWITCHBOARD_")}
    try:
        proc = await asyncio.create_subprocess_exec(
            str(codex), "queue", "--thread", sid, "--message", line,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
            cwd=Path.home(), creationflags=NO_WINDOW,
        )  # fmt: skip
    except OSError:
        return False
    try:
        return await asyncio.wait_for(proc.wait(), QUEUE_S) == 0
    except TimeoutError:
        return False
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


@dataclass(eq=False)
class Look:
    """One Stop of a thread until it has answered: its rounds, and the servers that had a message."""

    rounds: asyncio.Task[list[str]] | None = None
    woke: asyncio.Event = field(default_factory=asyncio.Event)
    woken: list[Upstream] = field(default_factory=list)


@dataclass
class Bridge:
    primary: Upstream
    second: Upstream | None = None  # None: one server, for the Windows steer release (DESIGN §49.19)
    out: Any = None
    pending: dict[Any, asyncio.Task[Any]] = field(default_factory=dict)
    write_lock: threading.Lock = field(default_factory=threading.Lock)
    closing: bool = False
    # (server, thread) -> whether that server held the thread's last Stop: it is in a room there
    held: dict[tuple[str, str], bool] = field(default_factory=dict)
    # (server, thread) -> the thread's newest UserPromptSubmit, while that server hasn't answered it
    untold: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    codex: Path | None = None  # the Codex to wake with a queued line; None holds a quiet Stop open instead
    # thread -> its one wait after a quiet Stop; and the threads whose line ``codex queue`` is taking now
    waiting: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    looking: dict[str, Look] = field(default_factory=dict)  # thread -> its Stop that hasn't answered yet
    queueing: set[str] = field(default_factory=set)

    @property
    def ups(self) -> tuple[Upstream, ...]:
        """The servers this bridge talks to: one or two."""
        return (self.primary,) if self.second is None else (self.primary, self.second)

    # ------------------------------------------------------------------ wire
    def send(self, msg: dict[str, Any]) -> None:
        line = json.dumps({"jsonrpc": "2.0", **msg}, separators=(",", ":")).encode() + b"\n"
        with self.write_lock:
            try:
                self.out.write(line)
                self.out.flush()
            except (OSError, ValueError):
                self.closing = True  # Codex went away

    def reply(self, rid: Any, result: dict[str, Any]) -> None:
        self.send({"id": rid, "result": result})

    def fail(self, rid: Any, code: int, message: str) -> None:
        self.send({"id": rid, "error": {"code": code, "message": message}})

    # -------------------------------------------------------------- dispatch
    async def handle(self, msg: dict[str, Any]) -> None:
        method, rid = msg.get("method"), msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method is None:
            return  # an answer to a request we never make
        if rid is None:
            if method == "notifications/cancelled":
                task = self.pending.get(params.get("requestId"))
                if task is not None:
                    task.cancel()
            return
        if method == "initialize":
            self.on_initialize(rid, params)
        elif method == "ping":
            self.reply(rid, {})
        elif method in ("tools/list", "tools/call"):
            task = asyncio.get_running_loop().create_task(self.run(method, rid, params))
            self.pending[rid] = task
            task.add_done_callback(lambda _t, r=rid: self.pending.pop(r, None))
        else:
            self.fail(rid, -32601, "method not found")

    def on_initialize(self, rid: Any, params: dict[str, Any]) -> None:
        info = params.get("clientInfo")
        if isinstance(info, dict) and isinstance(info.get("name"), str):
            keep = {
                k: str(info[k])[:64] for k in ("name", "title", "version") if isinstance(info.get(k), str)
            }
            keep.setdefault("version", "0")  # a broker refuses an initialize whose clientInfo has no version
            for up in self.ups:
                up.client_info = keep
        want = params.get("protocolVersion")
        self.reply(
            rid,
            {
                "protocolVersion": want if want in SUPPORTED else PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "switchboard-two-servers", "version": "1"},
            },
        )

    async def run(self, method: str, rid: Any, params: dict[str, Any]) -> None:
        try:
            if method == "tools/list":
                result = await self.tools_list()
            else:
                result = await self.tools_call(params)
            self.reply(rid, result)
        except asyncio.CancelledError:
            raise
        except Unavailable as e:
            self.reply(rid, {"isError": True, "content": [{"type": "text", "text": str(e)}]})
        except Exception:  # a bug here must not end the bridge, nor show Codex a traceback
            self.reply(rid, {"isError": True, "content": [{"type": "text", "text": "the bridge failed"}]})

    # ----------------------------------------------------------------- tools
    async def tools_list(self) -> dict[str, Any]:
        res = await asyncio.gather(*(self._list(u) for u in self.ups), return_exceptions=True)
        for up, got in zip(self.ups, res, strict=True):
            if isinstance(got, list):
                up.tools = got
        if all(u.tools is None for u in self.ups):
            raise Unavailable("no switchboard server could be reached")
        if self.second is None:
            assert self.primary.tools is not None
            return {"tools": [self._described(t, self.primary, "") for t in self.primary.tools]}
        # one server down at the start: the same major version has the same tools, so name them from the other
        a = self.primary.tools if self.primary.tools is not None else self.second.tools
        b = self.second.tools if self.second.tools is not None else self.primary.tools
        assert a is not None and b is not None
        tools = [self._described(t, self.primary, "") for t in a]
        tools += [self._described(t, self.second, SECOND) for t in b]
        return {"tools": tools}

    @staticmethod
    async def _list(up: Upstream) -> list[dict[str, Any]]:
        result = await up.request("tools/list", {}, 15.0)
        tools = result.get("tools")
        if not isinstance(tools, list):
            raise Unavailable(GENERIC_ERR.format(label=up.label))
        return [
            t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"] != HOOK
        ]

    @staticmethod
    def _described(tool: dict[str, Any], up: Upstream, prefix: str) -> dict[str, Any]:
        t = dict(tool)
        t["name"] = prefix + str(tool["name"])
        desc = str(tool.get("description") or "")
        t["description"] = f"[switchboard server: {up.label}] {desc}"[:8000]
        return t

    def owner(self, name: str) -> tuple[Upstream, str] | None:
        """The broker a tool name belongs to, and its name there. The hidden hook tool is nobody's, with
        either prefix: hooks have their own path and filters. A name must be one the broker listed; while
        its list is unknown (it was down at the first tools/list) the other's stands in, since the same
        major version has the same tools. A name neither listed is no tool."""
        if name.startswith(SECOND) and self.second is not None:
            up, other, real = self.second, self.primary, name[len(SECOND) :]
        else:
            up, other, real = self.primary, self.second or self.primary, name
        if not real or real == HOOK:
            return None
        known = up.tools if up.tools is not None else other.tools
        if known is None or real not in {t["name"] for t in known}:
            return None
        return up, real

    async def tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str):
            raise Unavailable("a tool call needs a name")
        if name == HOOK:
            return await self.hook(params.get("arguments"), params.get("_meta"))
        if all(u.tools is None for u in self.ups):
            await self.tools_list()
        found = self.owner(name)
        if found is None:
            raise Unavailable("unknown tool")
        up, real = found
        body: dict[str, Any] = {"name": real, "arguments": params.get("arguments") or {}}
        meta = meta_of(params.get("_meta"))
        if meta:
            body["_meta"] = meta
        await self.tell_prompt(up, str(meta.get("threadId")), meta)
        result = await up.request("tools/call", body, TOOL_READ_S)
        if real == "join" and said_ok(result):
            self.held[(up.name, str(meta.get("threadId")))] = True  # until a Stop says otherwise
        return labelled(result, up.label)

    # ----------------------------------------------------------------- hooks
    async def hook(self, args: Any, meta: Any) -> dict[str, Any]:
        """A hook Codex ran as a call of the ``hook`` tool. Unknown events are dropped, not forwarded."""
        fields = {k: v for k, v in (args if isinstance(args, dict) else {}).items() if k in HOOK_FIELDS}
        event = fields.get("event")
        if event not in HOOK_EVENTS:
            return answer("{}")
        meta = meta_of(meta)
        if event == "Stop":
            return answer(await self.stop(fields, meta))
        if event == "UserPromptSubmit":
            await self.end_wait(str(fields.get("session_id")))
        return answer(await self.status(str(event), fields, meta))

    def hook_args(self, fields: dict[str, Any], up: Upstream) -> dict[str, Any]:
        f = dict(fields)
        name = f.get("tool_name")
        own = OWN_TOOL.fullmatch(name) if isinstance(name, str) else None
        if own is not None:
            # a switchboard tool's name and result go to the broker that owns it, named as it names its own
            second = own.group(1).startswith(SECOND)
            if second != (up is self.second):
                f.pop("tool_response", None)
                f.pop("tool_name", None)
                f.pop("tool_use_id", None)
            elif second:
                f["tool_name"] = "mcp__switchboard__" + own.group(1)[len(SECOND) :]
        else:
            f.pop("tool_response", None)  # no result of a tool that isn't switchboard's goes anywhere
        return f

    async def _hook_call(
        self, up: Upstream, fields: dict[str, Any], meta: dict[str, Any], read_s: float
    ) -> str | None:
        key = (up.name, str(fields.get("session_id")))
        prompt = fields.get("event") == "UserPromptSubmit"
        if prompt:
            self.untold[key] = fields
        else:
            await self.tell_prompt(up, key[1], meta)
        body: dict[str, Any] = {"name": HOOK, "arguments": self.hook_args(fields, up)}
        if meta:
            body["_meta"] = meta
        result = await up.request("tools/call", body, read_s)
        if prompt:
            if result.get("isError"):  # the MCP layer failing (a broker about to restart): it took nothing
                raise Unavailable(GENERIC_ERR.format(label=up.label))
            if self.untold.get(key) is fields:
                del self.untold[key]
        return text_of(result)

    async def tell_prompt(self, up: Upstream, sid: str, meta: dict[str, Any]) -> None:
        """Send a server the thread's prompt it did not answer, before anything else of that thread reaches it.
        The prompt is what makes it take back a message this bridge dropped for a queued line; any other call
        or hook would count that message as read. Fails as the request does, and then nothing else is sent."""
        fields = self.untold.get((up.name, sid))
        if fields is not None:
            await self._hook_call(up, fields, meta, CONTEXT_S)

    async def status(self, event: str, fields: dict[str, Any], meta: dict[str, Any]) -> str:
        read_s = (
            CONTEXT_S
            if (fields.get("tool_response") is not None or event == "UserPromptSubmit")
            else STATUS_S
        )
        ups = self.ups
        res = await asyncio.gather(
            *(asyncio.wait_for(self._hook_call(u, fields, meta, read_s), read_s + 1) for u in ups),
            return_exceptions=True,
        )
        parts = []  # UserPromptSubmit only reports status: its answer is never passed on (context_of)
        for up, got in zip(ups, res, strict=True):
            ctx = context_of(got, event) if isinstance(got, str) else None
            if ctx:
                parts.append(f"[switchboard server: {up.label}]\n{ctx}")
        if not parts:
            return "{}"
        text = "\n\n".join(parts)
        return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})

    async def stop(self, fields: dict[str, Any], meta: dict[str, Any]) -> str:
        """Stop's answer. Every message the rounds find, or ``{}``.

        With a Codex to queue a line to, only a message that is there within ``GRACE_S`` answers it. A quiet
        Stop answers ``{}``, so the turn ends, and its rounds go on as the thread's wait. Without one, Stop is
        held open for as long as the rounds run. A new Stop ends the thread's earlier wait first; one whose
        line is being queued is let finish, so a thread never has two lines on the way. A prompt or a newer
        Stop that comes before this one has answered ends its rounds too, and no wait follows."""
        sid = str(fields.get("session_id"))
        look = Look()
        try:
            await self.end_wait(sid, look)
            if self.looking.get(sid) is not look:
                return "{}"
            if self.codex is None or not THREAD_ID.fullmatch(sid):
                return blocked(await self.rounds(fields, meta, held=True))
            rounds = asyncio.create_task(self.rounds(fields, meta, look.woke, look.woken, held=False))
            look.rounds = rounds
            flag = asyncio.create_task(look.woke.wait())
            try:
                await asyncio.wait({rounds, flag}, timeout=GRACE_S, return_when=asyncio.FIRST_COMPLETED)
                if look.woke.is_set():
                    await asyncio.wait({rounds})
            except asyncio.CancelledError:
                rounds.cancel()
                raise
            finally:
                flag.cancel()
            if rounds.done():  # a message was there already, so the turn goes on with it; or nothing to wait for
                return "{}" if rounds.cancelled() else blocked(rounds.result())
            if self.looking.get(sid) is look:
                self.wait_in_background(sid, rounds, look.woken)
            return "{}"
        finally:
            if self.looking.get(sid) is look:
                del self.looking[sid]

    def wait_in_background(self, sid: str, rounds: asyncio.Task[list[str]], woken: list[Upstream]) -> None:
        """Make ``rounds`` the thread's one wait: ``stop`` ended any earlier one before they began."""
        if self.codex is None:
            rounds.cancel()
            return
        task = asyncio.create_task(self.wake_later(sid, self.codex, rounds, woken))
        self.waiting[sid] = task

        def over(done: asyncio.Task[None]) -> None:
            rounds.cancel()  # also for a wait cancelled before it first ran
            if self.waiting.get(sid) is done:
                del self.waiting[sid]

        task.add_done_callback(over)

    async def end_wait(self, sid: str, new: Look | None = None) -> None:
        """A new turn of this thread, or a new Stop (``new``): its wait is over before the servers hear of it,
        and so are the rounds of a Stop that hasn't answered yet, unless they have found a message, which that
        Stop then answers with. A line that ``codex queue`` is already taking can't be taken back, so it is
        not cut off: a new turn goes on at once, and a Stop waits for it."""
        old = self.looking.pop(sid, None)
        if new is not None:
            self.looking[sid] = new
        ending: set[asyncio.Task[Any]] = set()
        if old is not None and old.rounds is not None and not old.woke.is_set():
            old.rounds.cancel()
            ending.add(old.rounds)
        task = self.waiting.get(sid)
        if task is not None and sid not in self.queueing:
            task.cancel()
            ending.add(task)
        elif task is not None and new is not None:
            ending.add(task)
        if ending:
            await asyncio.wait(ending)

    async def wake_later(
        self, sid: str, codex: Path, rounds: asyncio.Task[list[str]], woken: list[Upstream]
    ) -> None:
        """The wait after a quiet Stop: once the rounds find a message, drop its text and queue the fixed
        line, one for the whole idle stretch. A failure is said on stderr, and from the next Stop on the
        bridge holds Stop open, which needs no ``codex queue``. This thread has no Stop open then, so nothing
        listens for it until its person types (§49.19)."""
        try:
            if not await rounds:
                return
            tools = " and ".join("read" if up is self.primary else SECOND + "read" for up in woken)
            self.queueing.add(sid)
            try:
                if await queue_line(codex, sid, WAKE_LINE.format(tools=tools)):
                    return
                why = "codex queue failed"
            finally:
                self.queueing.discard(sid)
        except Exception as e:  # its type alone: an error's text can hold a path or an upstream's words
            why = f"the wait for a message failed ({type(e).__name__})"
        self.codex = None
        print(f"switchboard two-servers: {why}; holding Stop open from now on", file=sys.stderr, flush=True)

    async def rounds(
        self,
        fields: dict[str, Any],
        meta: dict[str, Any],
        woke: asyncio.Event | None = None,
        woken: list[Upstream] | None = None,
        *,
        held: bool,
    ) -> list[str]:
        """Paired short Stop requests, both drained, until one finds a message. Nothing from either: ask both
        again while one of them may still wake this thread (``waits``). A ``held`` Stop also ends when the
        hook's own ``wait_s`` has run out, or at a desktop steer; a wait in the background has no such limit
        and ends with the thread's next turn, its rooms or the bridge. A wake never cancels a request in
        flight: a broker counts a message delivered when it answers, so a request cut off could lose one it
        had already handed over. A request still unanswered after ``STOP_READ_S`` is given up, and so is one
        in flight when the wait is ended or the bridge exits: a message it carried can be lost then."""
        loop = asyncio.get_running_loop()
        try:
            total = float(fields.get("wait_s") or 0)
        except (TypeError, ValueError):
            total = 0.0
        deadline = loop.time() + min(max(total, 0.0), 86400.0)
        logs = desktop_logs() if held else ()
        seen: dict[Path, tuple[int, int]] = {}
        started = dt.datetime.now(dt.timezone.utc)
        sid = fields.get("session_id")
        short = dict(fields, wait_s=str(int(STOP_WAIT_S)))
        while True:
            parts = await self.stop_round(short, meta, woke, woken)
            if parts:
                return parts
            if logs and isinstance(sid, str):
                # A blocked filesystem call cannot hold Stop. The lock prevents overlapping scans.
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(SCAN_SECONDS):
                        if await asyncio.to_thread(desktop_steered, logs, sid, started, seen):
                            return []
            out_of_time = held and loop.time() >= deadline - STOP_WAIT_S
            if out_of_time or not any(self.waits(u, sid) for u in self.ups):
                return []

    def waits(self, up: Upstream, sid: Any) -> bool:
        """Whether a quiet Stop of thread ``sid`` has something to wait for on this server. The server's last
        answer decides, so one that is down now still counts for a thread it held before. One that has never
        answered for this thread (the bridge just started) gets a few tries and then doesn't count: a second
        server that is away must not keep every thread's turn open."""
        return self.held.get((up.name, str(sid)), up.failures < UNKNOWN_TRIES)

    async def stop_round(
        self,
        fields: dict[str, Any],
        meta: dict[str, Any],
        woke: asyncio.Event | None = None,
        woken: list[Upstream] | None = None,
    ) -> list[str]:
        """One round: each server's message under its label. ``woke`` is set the moment one has one, and
        ``woken`` gets the servers that did."""
        ups = self.ups
        woke = woke or asyncio.Event()
        tasks = [asyncio.create_task(self._leg(u, fields, meta, woke)) for u in ups]
        try:
            # A wake never cancels a leg whose request is in flight: its broker counts a batch delivered when
            # it answers, so a cut-off request could lose one. Each ends by itself, within STOP_READ_S for the
            # whole request (see _leg). Only a leg still in its back-off, with nothing sent, stops early once
            # the other side has woken the thread (see _leg).
            results = await asyncio.gather(*tasks)
        finally:
            for t in tasks:  # only when this round itself is cancelled (Codex went away)
                if not t.done():
                    t.cancel()
        if woken is not None:
            woken.extend(u for u, r in zip(ups, results, strict=True) if r)
        return [f"[switchboard server: {u.label}]\n{r}" for u, r in zip(ups, results, strict=True) if r]

    async def _leg(
        self, up: Upstream, fields: dict[str, Any], meta: dict[str, Any], woke: asyncio.Event
    ) -> str | None:
        """One broker's side of a round. A failing broker waits out its back-off before its next try, and
        only that: the wait ends the moment the other side has woken the thread, with nothing in flight. One
        this thread doesn't wait for is only tried: a server that is away delays no turn's end."""
        if up.failures and self.waits(up, fields.get("session_id")):
            delay = min(2.0 ** min(up.failures - 1, BACKOFF_MAX_EXP), BACKOFF_MAX_S)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(woke.wait(), delay)
            if woke.is_set():
                return None
        loop = asyncio.get_running_loop()
        key = (up.name, str(fields.get("session_id")))
        # A broker answers ``{}`` when a park ran out and, at once, when it holds nothing for the thread: it is
        # in no room there, or its rooms are all paused. The time tells them apart (every release of this major
        # version parks ``STOP_WAIT_S`` less 5 s). But a broker also ends a held Stop at once when another hook
        # of the session arrives (``release_parks``), so only a second quick answer in a row counts, and
        # the first says nothing yet: it doesn't clear the failures ``waits`` counts tries by. A line that
        # delays every answer by ``HELD_S`` makes them all look held: a thread in no room then waits as one in a
        # room does.
        for again in (True, False):
            asked = loop.time()
            try:
                # The whole request has a deadline, not only each read: an SSE answer's heartbeats would reset
                # a read timeout forever. The broker parks 5 s, but the network or a proxy can take longer, so a
                # request cut off here can lose a message its broker already counted as delivered (DESIGN
                # §49.19).
                text = await asyncio.wait_for(self._hook_call(up, fields, meta, STOP_READ_S), STOP_READ_S)
                reason = block_reason(text)
                if reason is None and text != "{}":  # an error a restarting broker sends, or an unknown shape
                    raise Unavailable(GENERIC_ERR.format(label=up.label))
            except Exception:
                # Unavailable, or anything the answer did to the parser: this broker said nothing
                up.failures += 1
                return None
            if reason:
                woke.set()
            if reason or loop.time() - asked >= HELD_S:
                up.failures, self.held[key] = 0, True
                return reason
            if again and woke.is_set():
                return None  # the other side woke the thread: nothing more to ask
        up.failures, self.held[key] = 0, False
        return None

    async def close(self) -> None:
        """End every call and wait, a ``codex queue`` child included, then both sessions."""
        tasks: list[asyncio.Task[Any]] = [*self.pending.values(), *self.waiting.values()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks)
        await asyncio.gather(*(u.close() for u in self.ups), return_exceptions=True)


def meta_of(meta: Any) -> dict[str, Any]:
    """A call's ``_meta`` as Codex sent it (the thread it is for), without a progress token."""
    return {k: v for k, v in meta.items() if k != "progressToken"} if isinstance(meta, dict) else {}


def blocked(parts: list[str]) -> str:
    """Stop's answer: every message found, or nothing."""
    return json.dumps({"decision": "block", "reason": "\n\n".join(parts)}) if parts else "{}"


def answer(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def labelled(result: dict[str, Any], label: str) -> dict[str, Any]:
    """A tool's result, with its broker named in front of its first text block. Only the fields a result
    has are kept. The broker's own errors are normal results (``{"ok": false, ...}``, DESIGN §5.1), so an
    ``isError`` result is the MCP layer failing, and its text, which can hold upstream diagnostics, becomes
    the generic one."""
    if result.get("isError") is True:
        text = f"[switchboard server: {label}]\n{GENERIC_ERR.format(label=label)}"
        return {"content": [{"type": "text", "text": text}], "isError": True}
    out: dict[str, Any] = {}
    content = []
    named = False
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            text = block["text"][:TEXT_MAX]
            if not named:
                text, named = f"[switchboard server: {label}]\n{text}", True
            content.append({"type": "text", "text": text})
    if not named:
        content.insert(0, {"type": "text", "text": f"[switchboard server: {label}]"})
    out["content"] = content
    return out


def config() -> tuple[Upstream, Upstream | None]:
    """The upstreams from the environment, or SystemExit(2) naming the variable, never its value. The first
    pair is required. The second is optional: both unset (or empty) runs one server; exactly one of them set
    is a mistake and fails closed."""
    env = os.environ
    ups: list[Upstream] = []
    for n, suffix, name in ((1, "", "primary"), (2, "_2", "second")):
        url_var, token_var = f"SWITCHBOARD_URL{suffix}", f"SWITCHBOARD_AGENT_TOKEN{suffix}"
        raw, token = env.get(url_var, ""), env.get(token_var, "")
        if n == 2 and not raw and not token:
            break
        if not raw or not token:
            sys.exit(f"switchboard two-servers: set {url_var} and {token_var}")
        try:
            url = server_url(raw)
        except ValueError as e:
            sys.exit(f"switchboard two-servers: {url_var} is not usable: {e}")
        if not re.fullmatch(r"[\x21-\x7e]{1,4096}", token):
            sys.exit(f"switchboard two-servers: {token_var} is not a usable token")
        label = clean_label(env.get(f"SWITCHBOARD_LABEL{suffix}", "")) or f"{n} ({origin_label(url)})"
        ups.append(Upstream(name, url, token, label))
    return ups[0], (ups[1] if len(ups) > 1 else None)


async def amain(primary: Upstream, second: Upstream | None, stdin: Any, stdout: Any) -> None:
    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[bytes | None] = asyncio.Queue()

    def pump() -> None:
        # a thread, not select or a pipe transport: neither works on a Windows pipe
        try:
            for line in iter(stdin.readline, b""):
                loop.call_soon_threadsafe(lines.put_nowait, line)
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(lines.put_nowait, None)

    threading.Thread(target=pump, daemon=True).start()
    bridge = Bridge(primary, second, out=stdout)
    # ``hold`` is the one setting there is; any other value fails closed to it too
    if not os.environ.get("SWITCHBOARD_CODEX_WAKE"):
        bridge.codex = await asyncio.to_thread(find_codex)
    try:
        while not bridge.closing:
            line = await lines.get()
            if line is None:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict):
                await bridge.handle(msg)
    finally:
        await bridge.close()


def main() -> None:
    primary, second = config()
    asyncio.run(amain(primary, second, sys.stdin.buffer, sys.stdout.buffer))


if __name__ == "__main__":
    main()
