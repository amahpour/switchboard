#!/usr/bin/env python3
"""Antigravity CLI's command hook for switchboard over HTTPS (docs/DESIGN.md §49.20).

agy runs this for each event its plugin registers (``hooks.json``), with the event's JSON on stdin and the
plugin's folder as the working directory. It reports the session's status to the broker at ``/mcp/event`` and
prints only what the broker may answer:

- at ``PreInvocation``, before each call of the model, a busy session's priority messages as
  ``{"injectSteps": [{"systemMessage": {"systemMessage": text}}]}``, which agy gives the model as a system
  message;
- at ``Stop``, after waiting up to an hour for a message (in rounds of at most 900 s, on a connection with TCP
  keepalive, so nothing on the way forgets it), ``{"decision": "continue", "reason": text}``, which agy gives
  the model as a system message and goes on with. agy takes 10 continues in a row, so this waits only while
  the turn's ``executionNum`` is under 10 and ``terminationReason`` is ``NO_TOOL_CALL``; otherwise it
  reports a plain Stop and the session is idle and not listening until its person types.

It prints nothing else, ever: no permission decision and nothing agy could read as one. ``PreToolUse`` and
``PostInvocation`` are not registered, and ``PostToolUse`` is reported only for switchboard's own tools, to
confirm what was read; it prints nothing, since agy could only replace the tool's result with it. It never
reports a subagent's hook (its ``conversationId`` is not its ``rootConversationId``).

It steps aside: while it waits at Stop it checks about once a second, and ends at once with nothing printed
when (1) agy is gone, (2) a message is waiting in the conversation's ``messages/undelivered/`` folder (Alt+M,
a subagent's report), or (3) its person's prompt for this conversation was added to ``history.jsonl``
(a line whose ``display`` is not a slash command). agy then sends the prompt right away. Before it waits, it
looks for a prompt typed while the model was still working: one added to ``history.jsonl`` after the turn
began (its time written at ``PreInvocation`` 0), unless agy already sent it mid-turn (Alt+M: a later file in
``messages/`` from ``user``). Of ``history.jsonl`` it reads only each line's ``conversationId``, ``display``
(whether it starts with ``/``) and ``timestamp``, and of a message file only its ``sender``; it never prints,
sends or keeps any text.

What it sends is the event, the conversation's id, the two counters, the end's reason, the model's name, and,
for switchboard's own tools, the tool's name and the batch tokens in its answer. Never the prompt, a tool's
input or output, a path, the working directory or the transcript, all of which agy hands the hook: they are
the person's, and a hosted broker is another machine (§11).

The address and the token come from the plugin's own values in agy's ``config.json`` (two folders above the
plugin's) and from nowhere else: not the environment, where ``SWITCHBOARD_URL`` and
``SWITCHBOARD_AGENT_TOKEN`` may be another harness's (#1241, #1243). They go only to https, or plain http on
this machine, directly (no proxy of the environment), and never follow a redirect: a 3xx is a failure, so the
token never reaches an address the person did not set.

Everything it reads is bounded: its stdin, the file of values, ``history.jsonl`` and the broker's reply, and a
tool's answer is walked for batch tokens to a size and a depth, never serialized whole.
"""

import hashlib
import http.client
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

VERSION = re.compile(r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})")
# a delivery's batch token, as switchboard writes it into a tool's answer
TOKEN = re.compile(r"yk:b\d{1,12}\.[0-9a-f]{8}")
MAX_TOKENS = 20
SERVER = "switchboard_switchboard"  # the name agy gives the plugin's server: ``<plugin>_<server>``
EAGER_PREFIX = "mcp_switchboard_switchboard_"  # agy's name for a tool of it that is loaded eagerly
ID_MAX = 128  # an id or a tool's name longer than this is not relayed (the broker takes no more)
# the events this script reports, by agy's name for them (``hookEventName``)
EVENTS = frozenset({"SessionStart", "PreInvocation", "PostToolUse", "Stop"})
WAIT_S = 3630  # how long a Stop waits for a message; hooks.json gives the hook 3660 s
ROUND_S = 900  # one round of that wait: a request silent for longer than this is not sent
ROUND_ENV = "SWITCHBOARD_ANTIGRAVITY_ROUND_S"  # a shorter round, for tests; it can only lower ROUND_S
WATCH_S = 1.0  # how often a waiting Stop looks for its reasons to step aside
WATCH_ENV = "SWITCHBOARD_ANTIGRAVITY_WATCH_S"  # a shorter look, for tests; it can only lower WATCH_S
MIN_ROUND_S = 10  # the broker holds a round 5 s less than asked and takes no less than 5 s
KEEPALIVE_S = 60  # TCP keepalive: the first probe after this much silence, then one this often
MAX_EXECUTIONS = 10  # agy takes 10 continues in a row and ignores the 11th: listen while executionNum < 10
REPORT_TIMEOUT = 4  # under the 5 s hooks.json gives every other event
RETRY_STATUSES = (429, 500, 502, 503, 504, 520, 521, 522, 523, 524)
OUTAGE_LIMIT_S = 120
INPUT_MAX = 1024 * 1024  # a hook's stdin past this is not read as an event
REPLY_MAX = 1024 * 1024  # nor a broker's answer past this as an answer
CONFIG_MAX = 256 * 1024  # nor agy's file of values past this
READ_MAX = 4 * 1024 * 1024  # how much of history.jsonl, or a message file, is read at a time: past any prompt
SCAN_MAX = 256 * 1024  # characters of a switchboard tool's answer searched for batch tokens
SCAN_NODES = 10000  # values of that answer visited, at most
SCAN_DEPTH = 32  # and how deep


def plugin_root():
    """The plugin's folder: ``PLUGIN_ROOT`` in the hook's environment, else this script's folder's parent."""
    root = os.environ.get("PLUGIN_ROOT")
    if isinstance(root, str) and root:
        return root
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def plugin_version():
    """This plugin's own version, from its manifest, for X-Switchboard-Plugin-Version (DESIGN.md §49.13).
    Only ``X.Y.Z`` of digits is sent: a missing or odd manifest sends no header, and never breaks a hook."""
    try:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "plugin.json")
        with open(path, encoding="utf-8") as f:
            version = json.load(f).get("version")
    except (OSError, ValueError, AttributeError):
        return None
    return version if isinstance(version, str) and VERSION.fullmatch(version) else None


def settings():
    """The address and the token the person entered for this plugin, from agy's ``config.json`` (two folders
    above the plugin's own), or None when either is missing or anything about the file is odd: no report
    then. The environment is never read for them."""
    try:
        path = os.path.join(plugin_root(), "..", "..", "config.json")
        with open(path, "rb") as f:
            raw = f.read(CONFIG_MAX + 1)
        if len(raw) > CONFIG_MAX:
            return None
        node = json.loads(raw)
        for key in ("plugins", "switchboard", "mcp", SERVER, "variables"):
            if not isinstance(node, dict):
                return None
            node = node.get(key)
        if not isinstance(node, dict):
            return None
        url, token = node.get("SWITCHBOARD_URL"), node.get("SWITCHBOARD_AGENT_TOKEN")
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(url, str) or not isinstance(token, str) or not url or not token:
        return None
    return url.rstrip("/"), token


def set_keepalive(sock):
    """Turn on TCP keepalive on the hook's connection (first probe after ``KEEPALIVE_S`` of silence, one every
    ``KEEPALIVE_S`` after), so a NAT or proxy sees traffic on a round that is otherwise silent. Best effort,
    option by option: a platform without one keeps the rest, and no failure ever breaks a hook."""
    def option(level, name, value):
        try:
            sock.setsockopt(level, name, value)
        except (OSError, AttributeError, ValueError):
            pass

    option(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)  # Linux, macOS
    if idle is not None:
        option(socket.IPPROTO_TCP, idle, KEEPALIVE_S)
    interval, count = getattr(socket, "TCP_KEEPINTVL", None), getattr(socket, "TCP_KEEPCNT", None)
    if interval is not None:
        option(socket.IPPROTO_TCP, interval, KEEPALIVE_S)
    if count is not None:
        option(socket.IPPROTO_TCP, count, 5)
    vals = getattr(socket, "SIO_KEEPALIVE_VALS", None)  # Windows
    if vals is not None:
        try:
            sock.ioctl(vals, (1, KEEPALIVE_S * 1000, KEEPALIVE_S * 1000))
        except (OSError, AttributeError, ValueError):
            pass


class KeepaliveHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        set_keepalive(self.sock)


class KeepaliveHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        set_keepalive(self.sock)


class KeepaliveHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(KeepaliveHTTPConnection, req)


class KeepaliveHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(KeepaliveHTTPSConnection, req, context=self._context)


def opener():
    """urllib's handlers without its redirect handler and with no proxy: a 3xx answer is a failure
    (``HTTPError``) and is never followed, and no ``http_proxy`` or ``https_proxy`` of the environment is
    used, so the token in the request's header goes nowhere but the address the person entered, directly."""
    o = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler({}),
        KeepaliveHTTPHandler(),
        KeepaliveHTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        o.add_handler(handler)
    return o


def send(body, timeout, retry_stop=False, info=None):
    """POST one report to ``/mcp/event`` and return the broker's JSON answer, or None. Only https, or http to
    this machine, and only with a token: the token is never sent anywhere else. ``info``, when given, gets how
    a held Stop ended (``X-Switchboard-Park``), or None from a broker that doesn't say."""
    got = settings()
    if got is None:
        return None
    base, token = got
    u = urlsplit(base)
    if u.scheme != "https" and not (
        u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "switchboard.localhost")
    ):
        return None
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    version = plugin_version()
    if version:
        headers["X-Switchboard-Plugin-Version"] = version
    req = urllib.request.Request(
        base + "/mcp/event", data=json.dumps(body).encode(), headers=headers, method="POST"
    )
    try:
        with opener().open(req, timeout=timeout) as response:
            if response.status != 200:
                return None  # only a 200 answers; nothing else is read
            if info is not None:
                info["park"] = response.headers.get("X-Switchboard-Park")
            raw = response.read(REPLY_MAX + 1)
        return json.loads(raw) if len(raw) <= REPLY_MAX else None
    except urllib.error.HTTPError as err:
        err.close()
        if retry_stop and err.code in RETRY_STATUSES:
            raise
        return None
    except OSError:
        if retry_stop:
            raise
        return None
    except (ValueError, RecursionError):
        return None


def round_s():
    """The longest one round waits: ``ROUND_S``, or less when the environment says so (never more)."""
    try:
        return max(MIN_ROUND_S, min(ROUND_S, int(os.environ.get(ROUND_ENV, ROUND_S))))
    except ValueError:
        return ROUND_S


def watch_s():
    """How often a waiting Stop looks: ``WATCH_S``, or less when the environment says so (never more)."""
    try:
        return max(0.01, min(WATCH_S, float(os.environ.get(WATCH_ENV, WATCH_S))))
    except ValueError:
        return WATCH_S


def park(body):
    """Wait at Stop for a message, within the hook's own time, in rounds of at most ``round_s()`` seconds: a
    request that sends and receives nothing for longer is forgotten by a NAT or a proxy on the way (a wake
    that filled a park after 2287 s never arrived). A round that ran out with no message (``ran_out``) starts
    the next at once; a message, or a park ended early, ends the wait. A round cut short by a proxy is not an
    outage (#838); only time the broker could not be reached counts toward giving up."""
    stop_deadline = time.monotonic() + WAIT_S
    retry_deadline = None
    backoff = 1
    while True:
        began = time.monotonic()
        remaining = int(stop_deadline - began)
        if remaining < 10:
            return None
        wait = min(round_s(), remaining)
        info = {}
        try:
            reply = send({**body, "wait_s": wait}, wait + 10, retry_stop=True, info=info)
        except OSError as err:
            now = time.monotonic()
            if now - began >= 10:
                retry_deadline = None
                backoff = 1
                continue
            delay = backoff
            if isinstance(err, urllib.error.HTTPError):
                retry_deadline = None
            else:
                if retry_deadline is None:
                    retry_deadline = now + OUTAGE_LIMIT_S
                if now >= retry_deadline:
                    print(
                        "[switchboard] Switchboard has been unreachable for at least 2 minutes. "
                        "The listener stopped. Type in Antigravity to listen again.",
                        file=sys.stderr,
                    )
                    return None
                delay = min(delay, retry_deadline - now)
            time.sleep(min(delay, max(0, stop_deadline - now - 10)))
            backoff = min(backoff * 2, 60)
            continue
        retry_deadline, backoff = None, 1
        if reply == {} and ran_out(info.get("park")):
            continue  # the round ran out with no message: the next one parks
        return reply  # a message, or an answer that ended the park early (a pause, a newer Stop)


def ran_out(park):
    """Whether a round that brought nothing ran out, so the next one parks, rather than ended early (a newer
    Stop took the park, another hook of the session, a pause). Only the broker knows, and says so
    (``X-Switchboard-Park``: ``again`` or ``ended``, §49.15); anything but ``again`` ends the wait. A broker
    older than that says nothing, and then the wait ends after its first round: its empty answer is the same,
    and as late, whether the round ran out or a newer Stop took the park a second before its end, so no time
    held tells them apart, and parking again could take the park from the newer Stop (#1125's review)."""
    return park == "again"


def short(value):
    return value if isinstance(value, str) and 0 < len(value) <= ID_MAX else None


def counter(value):
    """An int counter of agy's: not a bool, not negative, and not absurd."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10**9 else None


def batch_tokens(value):
    """The batch tokens in a switchboard tool's answer, in the order they appear: its strings, walked to
    ``SCAN_DEPTH`` levels, ``SCAN_NODES`` values and ``SCAN_MAX`` characters in all, and never serialized
    whole, however large agy's ``result`` is."""
    found = []
    budget, nodes = SCAN_MAX, 0
    stack = [(value, 0)]
    while stack and budget > 0 and nodes < SCAN_NODES and len(found) < MAX_TOKENS:
        v, depth = stack.pop()
        nodes += 1
        if isinstance(v, str):
            chunk = v[:budget]
            budget -= len(chunk)
            found.extend(TOKEN.findall(chunk))
        elif depth < SCAN_DEPTH and isinstance(v, dict):
            stack.extend((x, depth + 1) for x in reversed(list(v.values())[:SCAN_NODES]))
        elif depth < SCAN_DEPTH and isinstance(v, list):
            stack.extend((x, depth + 1) for x in reversed(v[:SCAN_NODES]))
    return list(dict.fromkeys(found))[:MAX_TOKENS]


def own_tool(call):
    """The name of the switchboard tool a ``toolCall`` is (``say``), or None when it is any other tool:
    ``call_mcp_tool`` with this plugin's server named in its arguments, or agy's eager name for one."""
    if not isinstance(call, dict):
        return None
    name = call.get("name")
    if name == "call_mcp_tool":
        args = call.get("args")
        if isinstance(args, dict) and args.get("ServerName") == SERVER:
            return short(args.get("ToolName"))
        return None
    if isinstance(name, str) and name.startswith(EAGER_PREFIX):
        return short(name[len(EAGER_PREFIX) :])
    return None


# ------------------------------------------------------------------------- what a prompt looks like
def prompt_file(sid):
    """Where the time this conversation's turn began is kept: one small file a conversation under the plugin's
    data folder (``PLUGIN_DATA``), named by a hash so no id reaches a path. None without that folder."""
    data = os.environ.get("PLUGIN_DATA")
    if not isinstance(data, str) or not data:
        return None
    return os.path.join(data, "turns", hashlib.sha256(sid.encode()).hexdigest()[:32])


def note_turn(sid):
    """Write the time (ms) this turn began, durably enough to be read at its Stop: a temporary file and a
    rename. Best effort: a turn with no such file has no check for a queued prompt."""
    path = prompt_file(sid)
    if path is None:
        return
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"t": int(time.time() * 1000)}, f)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def turn_began(sid):
    """The time (ms) this conversation's turn began, or None when the file is missing, can't be read, or holds
    anything but an object with a number."""
    path = prompt_file(sid)
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8") as f:
            got = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None
    t = got.get("t") if isinstance(got, dict) else None
    return t if isinstance(t, (int, float)) and not isinstance(t, bool) else None


class Conversation:
    """Where agy keeps this conversation's files, from the ``artifactDirectoryPath`` it hands the hook:
    ``<data>/brain/<id>``, so the data folder, which holds ``history.jsonl``, is two folders up. The path is
    only walked, never sent or kept."""

    def __init__(self, artifacts, sid):
        self.sid = sid
        self.messages = os.path.join(artifacts, ".system_generated", "messages")
        self.undelivered = os.path.join(self.messages, "undelivered")
        data = os.path.dirname(os.path.dirname(artifacts))
        self.history = History(os.path.join(data, "history.jsonl"), sid)

    def waiting_messages(self):
        """Whether a message is waiting in this conversation's ``undelivered/`` folder (Alt+M, a subagent's
        report): agy sends it when the hook ends."""
        try:
            with os.scandir(self.undelivered) as entries:
                return any(True for _ in entries)
        except OSError:
            return False

    def last_sent(self):
        """When (ms) agy last sent this conversation's person's queued prompts mid-turn (Alt+M): it writes them
        all to one file in ``messages/`` whose ``sender`` is ``user``. A subagent's report is a file there too,
        from another sender, and so is agy's own ``read.json``. Only ``sender`` is looked at. 0 for never."""
        last = 0
        try:
            with os.scandir(self.messages) as entries:
                for e in entries:
                    t = e.stat().st_mtime * 1000 if e.is_file() else 0
                    if t > last and self.from_person(e.path):
                        last = t
        except OSError:
            pass
        return last

    @staticmethod
    def from_person(path):
        try:
            with open(path, "rb") as f:
                row = json.loads(f.read(READ_MAX))
        except (OSError, ValueError, RecursionError):
            return False
        return isinstance(row, dict) and row.get("sender") == "user"

    def queued_prompt(self, began):
        """Whether its person typed a prompt while the model was working (before this Stop), which agy holds
        behind the hook: one added to ``history.jsonl`` after the turn began (``began``, ms) and after agy last
        sent what was queued. With no time, or one that can't be read, nothing is known: False. It is the first
        look at the history, so the watch goes on from where it stopped."""
        typed = self.history.typed()
        if began is None:
            return False
        after = max(began, self.last_sent())
        return any(t is not None and t > after for t in typed)


class History:
    """agy's ``history.jsonl``, read forward: each look takes the complete lines added since the last one, so a
    line half-written at one look is read whole at the next, and none is passed over between the check at a
    Stop and the watch. The first look, and one that finds the file cut or replaced, starts near its end."""

    def __init__(self, path, sid):
        self.path = path
        self.sid = sid
        self.at = 0  # the byte after the last line read
        self.file = None  # which file that was: another inode, or a shorter one, is read again
        self.long = False  # inside a line longer than READ_MAX, which is passed over in pieces
        self.looked = None  # when (ms) the first look was
        self.since = None  # in a file read again, only prompts after this time (the first look's) are new

    def typed(self):
        """The ``timestamp``s of the prompts this conversation's person typed since the last look (None for one
        with none). A prompt is a line of this ``conversationId`` whose ``display`` does not start with ``/``
        (a slash command runs at once and doesn't wait behind the hook). Nothing else of a line is looked at,
        and no text leaves this function."""
        found = []
        try:
            with open(self.path, "rb") as f:
                now = os.fstat(f.fileno())
                if now.st_ino != self.file or now.st_size < self.at:
                    self.since = self.looked
                    self.file, self.long = now.st_ino, False
                    # a cut through the first line there is not valid JSON, and is skipped
                    self.at = max(0, now.st_size - READ_MAX)
                f.seek(self.at)
                while True:
                    data = f.read(READ_MAX)
                    end = data.rfind(b"\n") + 1
                    if not end:
                        if len(data) < READ_MAX:
                            break  # nothing more, or a line not finished yet
                        self.at, self.long = self.at + len(data), True
                        continue
                    lines = data[: end - 1].split(b"\n")
                    if self.long:
                        lines = lines[1:]  # the end of the line passed over
                    found += [self.prompt(line) for line in lines]
                    self.at, self.long = self.at + end, False
                    f.seek(self.at)
        except OSError:
            pass
        self.looked = self.looked or time.time() * 1000
        times = [row.get("timestamp") for row in found if row is not None]
        times = [t if isinstance(t, (int, float)) and not isinstance(t, bool) else None for t in times]
        # a file read again holds prompts from before the first look, which were counted then
        return [t for t in times if self.since is None or (t is not None and t > self.since)]

    def prompt(self, line):
        """The row of a line that is this person's prompt, or None."""
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(row, dict) or row.get("conversationId") != self.sid:
            return None
        display = row.get("display")
        return row if isinstance(display, str) and not display.startswith("/") else None


def step_aside_when_needed(conv, parent):
    """End this hook, at once and with nothing printed, when agy is gone (it quit, or dropped the hook), a
    message is waiting in the conversation's ``undelivered/`` folder, or its person's prompt for the
    conversation was added to ``history.jsonl``: agy then sends it. The broker sees the request close and ends
    the wait, so no message is answered to nobody."""

    def run():
        while True:
            time.sleep(watch_s())
            if os.getppid() != parent or conv.waiting_messages() or conv.history.typed():
                os._exit(0)

    threading.Thread(target=run, daemon=True).start()


def is_valid_continue(reply):
    return (
        isinstance(reply, dict)
        and set(reply) == {"decision", "reason"}
        and reply["decision"] == "continue"
        and isinstance(reply["reason"], str)
        and bool(reply["reason"])
    )


def is_valid_context(reply):
    if not isinstance(reply, dict) or set(reply) != {"injectSteps"}:
        return False
    steps = reply["injectSteps"]
    if not isinstance(steps, list) or len(steps) != 1 or not isinstance(steps[0], dict):
        return False
    step = steps[0]
    if set(step) != {"systemMessage"} or not isinstance(step["systemMessage"], dict):
        return False
    inner = step["systemMessage"]
    text = inner.get("systemMessage")
    return set(inner) == {"systemMessage"} and isinstance(text, str) and bool(text)


def main():
    try:
        raw = sys.stdin.buffer.read(INPUT_MAX + 1)
        if len(raw) > INPUT_MAX:
            return  # past any event agy sends: not read as one
        p = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return
    if not isinstance(p, dict):
        return
    event = p.get("hookEventName")
    if event not in EVENTS:
        return
    sid, root = short(p.get("conversationId")), short(p.get("rootConversationId"))
    if sid is None or sid != root:
        return  # a subagent's hook (or one that names no conversation): it is not in the room
    body = {"harness": "antigravity", "event": event, "session_id": sid}
    model = short(p.get("modelName"))
    if model is not None:
        body["model"] = model
    if event == "PreInvocation":
        n = counter(p.get("invocationNum"))
        if n is None:
            return
        body["invocation_num"] = n
        if n == 0:
            note_turn(sid)  # the time this turn began, for its Stop to look for a prompt typed since
        reply = send(body, REPORT_TIMEOUT)
        if is_valid_context(reply):
            print(json.dumps(reply))
        return
    if event == "PostToolUse":
        tool = own_tool(p.get("toolCall"))
        if tool is None:
            return  # one of agy's own tools, or another server's: nothing of it leaves the machine
        body["tool_name"] = tool
        # only the batch tokens: the broker reads nothing else of the answer
        body["tool_response"] = " ".join(batch_tokens(p.get("result")))
        send(body, REPORT_TIMEOUT)
        return
    if event == "SessionStart":
        send(body, REPORT_TIMEOUT)
        return
    # Stop
    reason = short(p.get("terminationReason"))
    if reason is not None:
        body["reason"] = reason
    executions = counter(p.get("executionNum"))
    if executions is not None:
        body["execution_num"] = executions
    artifacts = p.get("artifactDirectoryPath")
    listening = reason == "NO_TOOL_CALL" and executions is not None and executions < MAX_EXECUTIONS
    conv = Conversation(artifacts, sid) if isinstance(artifacts, str) and artifacts else None
    if listening and conv is not None:
        if conv.waiting_messages() or conv.queued_prompt(turn_began(sid)):
            listening = False  # agy sends it as soon as this hook ends: don't hold the turn for a wake
    elif listening:
        listening = False  # no folder to watch: a hook that couldn't step aside never waits
    if not listening:
        # idle, and not listening: the person's next prompt starts again (or, past 10 continues, it must)
        send(body, REPORT_TIMEOUT)
        return
    step_aside_when_needed(conv, os.getppid())
    reply = park(body)
    if is_valid_continue(reply):
        print(json.dumps(reply))


if __name__ == "__main__":
    main()
