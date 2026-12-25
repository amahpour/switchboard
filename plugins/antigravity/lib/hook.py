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

**A second switchboard** (#1252) is the MCP entry named ``switchboard-2`` that its person added with ``agy mcp
add``, in ``mcp_config.json`` beside ``config.json``; without it nothing here changes. Each server gets its
own reports with its own token, in a thread each, and a switchboard tool is reported to its own server only. A
Stop waits on both, and the first message ends the wait. To the other server the turn that message starts was
not started by it, so its next report says that a turn began (``owed``, kept beside the turn's time): a
follow-up it sent into the same moment goes back to pending there, and is handed over at that model call. With
two servers each text begins with the name of the one it came from.

Everything it reads is bounded: its stdin, the files of values, ``history.jsonl`` and the broker's reply, and
a tool's answer is walked for batch tokens to a size and a depth, never serialized whole.
"""

import collections
import hashlib
import http.client
import json
import os
import queue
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
SECOND = "switchboard-2"  # the person's own MCP entry for a second switchboard (``agy mcp add``)
# agy's name for a tool of each that is loaded eagerly, before the tool's own name
EAGER_PREFIXES = (
    ("mcp_switchboard_switchboard_", SERVER),
    ("mcp_switchboard-2_", SECOND),
    ("mcp_switchboard_2_", SECOND),
)
BEARER = re.compile(r"Bearer ([^\s$]+)")  # a token as written: not one with a placeholder in it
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
REPORTS_S = 4.3  # and how long the reports to two servers are waited for, together
RETRY_STATUSES = (429, 500, 502, 503, 504, 520, 521, 522, 523, 524)
OUTAGE_LIMIT_S = 120
INPUT_MAX = 1024 * 1024  # a hook's stdin past this is not read as an event
REPLY_MAX = 1024 * 1024  # nor a broker's answer past this as an answer
CONFIG_MAX = 256 * 1024  # nor agy's file of values past this
READ_MAX = 4 * 1024 * 1024  # how much of history.jsonl, or a message file, is read at a time: past any prompt
SCAN_MAX = 256 * 1024  # characters of a switchboard tool's answer searched for batch tokens
SCAN_NODES = 10000  # values of that answer visited, at most
SCAN_DEPTH = 32  # and how deep

Server = collections.namedtuple("Server", "name base token")  # a switchboard: agy's name for it, and where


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


def values_file(name):
    """The object in one of agy's files of values, two folders above the plugin's own, or None when it is
    missing, too large or anything but an object."""
    try:
        with open(os.path.join(plugin_root(), "..", "..", name), "rb") as f:
            raw = f.read(CONFIG_MAX + 1)
        node = json.loads(raw) if len(raw) <= CONFIG_MAX else None
    except (OSError, ValueError, RecursionError):
        return None
    return node if isinstance(node, dict) else None


def within(node, *keys):
    """The object at ``keys`` inside ``node``, or None when any step of it is not one."""
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node if isinstance(node, dict) else None


def may_send_to(base):
    """Whether a token may go to this address: only https, or plain http to this machine."""
    try:
        u = urlsplit(base)
    except ValueError:
        return False
    return u.scheme == "https" or (
        u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "switchboard.localhost")
    )


def first_server():
    """The server whose address and token the person entered for this plugin, in agy's ``config.json``, or
    None when either is missing or anything about the file is odd: no report then. The environment is never
    read for them."""
    node = within(values_file("config.json"), "plugins", "switchboard", "mcp", SERVER, "variables")
    if node is None:
        return None
    url, token = node.get("SWITCHBOARD_URL"), node.get("SWITCHBOARD_AGENT_TOKEN")
    if not isinstance(url, str) or not isinstance(token, str) or not url or not token:
        return None
    return Server(SERVER, url.rstrip("/"), token)


def second_server():
    """The second switchboard: the entry ``switchboard-2`` in agy's ``mcp_config.json``, as ``agy mcp add``
    writes it, turned on, at one address that ends in ``/mcp``, with one ``Authorization: Bearer`` header.
    None when it is missing or anything about it is odd, a placeholder included. A project's own MCP file is
    never read: a repository can't name where a report goes."""
    entry = within(values_file("mcp_config.json"), "mcpServers", SECOND)
    if entry is None or entry.get("disabled", False) is not False:
        return None
    urls = [entry[key] for key in ("serverUrl", "url") if key in entry]
    headers = within(entry, "headers") or {}
    auth = [value for key, value in headers.items() if key.lower() == "authorization"]
    if len(urls) != 1 or len(auth) != 1 or not isinstance(urls[0], str) or not isinstance(auth[0], str):
        return None
    url, bearer = urls[0].rstrip("/"), BEARER.fullmatch(auth[0])
    if bearer is None or "$" in url or not url.endswith("/mcp"):
        return None
    base = url[: -len("/mcp")].rstrip("/")
    return Server(SECOND, base, bearer.group(1)) if may_send_to(base) else None


def servers():
    """The switchboards this session reports to: the plugin's own, and the person's second one unless it is
    the same address again."""
    first, second = first_server(), second_server()
    if first is not None and second is not None and first.base.lower() == second.base.lower():
        second = None
    return [server for server in (first, second) if server is not None]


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


def send(server, body, timeout, retry_stop=False, info=None):
    """POST one report to a server's ``/mcp/event`` and return its JSON answer, or None. Only https, or http
    to this machine: its token is never sent anywhere else. ``info``, when given, gets how a held Stop ended
    (``X-Switchboard-Park``), or None from a broker that doesn't say."""
    if not may_send_to(server.base):
        return None
    headers = {"Authorization": "Bearer " + server.token, "Content-Type": "application/json"}
    version = plugin_version()
    if version:
        headers["X-Switchboard-Plugin-Version"] = version
    req = urllib.request.Request(
        server.base + "/mcp/event", data=json.dumps(body).encode(), headers=headers, method="POST"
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


def park(server, body):
    """Wait at Stop for a server's message, within the hook's own time, in rounds of at most ``round_s()``
    seconds: a request that sends and receives nothing for longer is forgotten by a NAT or a proxy on the way
    (a wake that filled a park after 2287 s never arrived). A round that ran out with no message (``ran_out``) starts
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
            reply = send(server, {**body, "wait_s": wait}, wait + 10, retry_stop=True, info=info)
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
                        "[switchboard] Switchboard%s has been unreachable for at least 2 minutes. "
                        "The listener stopped. Type in Antigravity to listen again."
                        % ("" if server.name == SERVER else " (%s)" % server.name),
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


def each(ours, ask, seconds=None):
    """Ask every server at once, in a thread each, and yield ``(server, answer)`` as they come, for at most
    ``seconds``. A thread that failed answers None, so a wait on all of them always ends."""
    answers = queue.Queue()

    def run(server):
        got = None
        try:
            got = ask(server)
        finally:
            answers.put((server, got))

    for server in ours:
        threading.Thread(target=run, args=(server,), daemon=True).start()
    deadline = None if seconds is None else time.monotonic() + seconds
    for _ in ours:
        try:
            yield answers.get(timeout=None if deadline is None else max(0, deadline - time.monotonic()))
        except queue.Empty:
            return


def report(ours, body, own=None):
    """Report one event to every server, with what ``own`` says of each for it alone, and yield ``(server,
    answer)`` as they come (a server that gave none in time isn't there)."""

    def ask(server):
        return send(server, {**body, **(own(server) if own else {})}, REPORT_TIMEOUT)

    if len(ours) == 1:
        return [(ours[0], ask(ours[0]))]
    return each(ours, ask, REPORTS_S)


def tell(ours, body):
    """Report one event whose answers say nothing to the model."""
    for _ in report(ours, body):
        pass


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
    """The server and the name of the switchboard tool a ``toolCall`` is (``say``), or None when it is any
    other tool: ``call_mcp_tool`` with one of the two servers named in its arguments, or agy's eager name for
    a tool of one."""
    if not isinstance(call, dict):
        return None
    name = call.get("name")
    server, tool = None, None
    if name == "call_mcp_tool":
        args = call.get("args")
        if isinstance(args, dict) and args.get("ServerName") in (SERVER, SECOND):
            server, tool = args["ServerName"], short(args.get("ToolName"))
    elif isinstance(name, str):
        for prefix, of in EAGER_PREFIXES:
            if name.startswith(prefix):
                server, tool = of, short(name[len(prefix) :])
    return None if tool is None else (server, tool)


# ------------------------------------------------------------------------- what a prompt looks like
def prompt_file(sid):
    """Where the time this conversation's turn began is kept: one small file a conversation under the plugin's
    data folder (``PLUGIN_DATA``), named by a hash so no id reaches a path. None without that folder."""
    data = os.environ.get("PLUGIN_DATA")
    if not isinstance(data, str) or not data:
        return None
    return os.path.join(data, "turns", hashlib.sha256(sid.encode()).hexdigest()[:32])


def read_turn(sid):
    """What is kept of this conversation's turn, or an empty object when the file is missing, can't be read,
    or holds anything else."""
    path = prompt_file(sid)
    if path is None:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            got = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}
    return got if isinstance(got, dict) else {}


def write_turn(sid, turn):
    """Write it, durably enough to be read by the conversation's next hook: a temporary file and a rename.
    Whether it was written."""
    path = prompt_file(sid)
    if path is None:
        return False
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(turn, f)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
    return True


def note_turn(sid):
    """Write the time (ms) this turn began, to be read at its Stop. Best effort: a turn with no such file has
    no check for a queued prompt."""
    write_turn(sid, {**read_turn(sid), "t": int(time.time() * 1000)})


def turn_began(sid):
    """The time (ms) this conversation's turn began, or None when nothing usable says so."""
    t = read_turn(sid).get("t")
    return t if isinstance(t, (int, float)) and not isinstance(t, bool) else None


def owed(sid):
    """The names of the servers that have not been told that this turn began: a message of the other one
    started it."""
    names = read_turn(sid).get("owed")
    return [name for name in (SERVER, SECOND) if name in names] if isinstance(names, list) else []


def unprinted(sid):
    """What a server had for the model at a call whose hook agy ended before it printed: the server counts it
    as read, and no model saw it."""
    texts = read_turn(sid).get("unprinted")
    return [text for text in texts if isinstance(text, str) and text] if isinstance(texts, list) else []


def keep(sid, **lists):
    """Keep those two lists (``owed``, ``unprinted``) beside the turn's time; an empty one is taken out.
    Whether it was written."""
    turn = {k: v for k, v in read_turn(sid).items() if k not in lists}
    return write_turn(sid, {**turn, **{k: v for k, v in lists.items() if v}})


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


def named(ours, server, text):
    """The text as agy's model reads it: with two servers, under the name of the one it came from, which is
    also the name of the MCP server whose tools answer it."""
    return text if len(ours) == 1 else "[switchboard server: %s]\n%s" % (server, text)


def model_call(ours, sid, body, n):
    """Report a call of the model to each server and print what the ones with something to say answered, as
    one system message. A server that is owed the turn's start is told that a turn began (``invocation_num``
    0) until it answers: it takes back a follow-up it sent while the other server's was the one agy ran. A
    text that waits for the other server's answer is kept meanwhile, since agy may end the hook (Esc): the
    next call prints it."""
    if n == 0:
        note_turn(sid)  # the time this turn began, for its Stop to look for a prompt typed since
    late, before = owed(sid), unprinted(sid)
    kept, texts, replies = bool(before), before, {}
    for server, reply in report(ours, body, lambda s: {"invocation_num": 0 if s.name in late else n}):
        replies[server.name] = reply
        if not is_valid_context(reply):
            continue
        texts = before + [
            named(ours, s.name, replies[s.name]["injectSteps"][0]["systemMessage"]["systemMessage"])
            for s in ours
            if is_valid_context(replies.get(s.name))
        ]
        if len(replies) < len(ours):
            kept = keep(sid, unprinted=texts) or kept
    if texts:
        step = {"systemMessage": {"systemMessage": "\n\n".join(texts)}}
        print(json.dumps({"injectSteps": [step]}), flush=True)
    still = [s.name for s in ours if s.name in late and replies.get(s.name) is None]
    if kept or still != late:
        keep(sid, owed=still, unprinted=[])


def listen(ours, sid, body):
    """Wait at Stop for a message of any server, and print the first. Before two are waited on, both are
    owed the next turn's start, and the one that starts it no longer is: without a place to keep that, only
    the first is waited on, and the other is told that the session is idle."""
    waits = ours
    if len(ours) > 1 and not keep(sid, owed=[s.name for s in ours]):
        tell(ours[1:], body)
        waits = ours[:1]
    parks = [(s, park(s, body)) for s in waits] if len(waits) < 2 else each(waits, lambda s: park(s, body))
    for server, reply in parks:
        if is_valid_continue(reply):
            if len(waits) > 1:
                keep(sid, owed=[s.name for s in ours if s is not server])
            print(json.dumps({**reply, "reason": named(ours, server.name, reply["reason"])}))
            return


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
    ours = servers()
    if event == "PreInvocation":
        n = counter(p.get("invocationNum"))
        if n is None:
            return
        model_call(ours, sid, body, n)
        return
    if event == "PostToolUse":
        tool = own_tool(p.get("toolCall"))
        if tool is None:
            return  # one of agy's own tools, or another server's: nothing of it leaves the machine
        name, body["tool_name"] = tool
        # to its own server, unless that one has yet to hear that the turn began: a tool of the turn would
        # confirm a follow-up of its own that never ran
        ours = [s for s in ours if s.name == name and name not in owed(sid)]
        # only the batch tokens: the broker reads nothing else of the answer
        body["tool_response"] = " ".join(batch_tokens(p.get("result")))
        tell(ours, body)
        return
    if event == "SessionStart":
        tell(ours, body)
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
        tell(ours, body)
        return
    step_aside_when_needed(conv, os.getppid())
    listen(ours, sid, body)


if __name__ == "__main__":
    main()
    sys.stdout.flush()
    os._exit(0)  # now, with whatever is still waiting on the other server: the broker sees its request close
