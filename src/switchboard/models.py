"""Plain dataclasses for rows the store returns, and the delivery engine's
value types (DESIGN.md §4, §8).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

ROOM_RE = re.compile(r"^#[a-z0-9][a-z0-9_-]{0,31}$")
# A closed room keeps its row under ``#<name>~closed-<its id>`` (DESIGN.md §28.2). '~' is
# outside ROOM_RE, so the name is free again and nothing an agent, an MCP call, a web route
# or remotes.toml names can reach it. Use it with fullmatch only (a trailing '\n' must fail).
CLOSED_ROOM_RE = re.compile(r"(#[a-z0-9][a-z0-9_-]{0,31})~closed-([1-9][0-9]{0,18})")
SCREEN_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")
NAME_REUSE_S = 24 * 3600.0  # a departed agent's screen name is reserved for a day


def join_code_hash(code: str) -> str:
    """What a membership keeps of the join code it was given (#304): only the session that read
    the code can give it back as ``resume``."""
    return hashlib.sha256(code.encode()).hexdigest()


# An agent device's name (DESIGN.md §49.1): the host of its sessions, as an agent token names it.
# It never contains '@' or ':', so it can't be confused with a session key's parts. The empty host
# '' is no device: the scripted test agent of a test-mode broker (§9.6), and the sessions an older
# release kept on this machine (all ended when schema 30 ran, #385).
HOST_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
LOCAL_HOST = ""

SENDER_KINDS = ("human", "agent", "system")
VIAS = ("web", "cli", "mcp", "system")
MSG_KINDS = ("chat", "join", "leave", "notice")
STATUSES = ("starting", "idle", "busy", "waiting-approval", "offline")
HARNESSES = ("claude", "codex", "cursor", "devin", "opencode", "grok", "antigravity", "test", "unknown")


def tier_label(tier: str | None, note: str | None) -> str:
    """A member's delivery tier as people read it: ``codex:https (over HTTPS: woken at stop)``."""
    return (tier or "-") + (f" ({note})" if note else "")


class InvalidName(ValueError):
    pass


def normalize_room(name: str) -> str:
    """'#Build' / 'build' -> '#build'; raises InvalidName if it can't be valid."""
    if not isinstance(name, str):
        raise InvalidName("room name must be a string")
    n = name.strip().lower()
    if not n.startswith("#"):
        n = "#" + n
    if not ROOM_RE.match(n):
        raise InvalidName("room names look like #build: a-z, 0-9, '_' or '-', at most 32 characters")
    return n


def room_slug(name: str) -> str:
    return name[1:] if name.startswith("#") else name


def closed_room_name(name: str, room_id: int) -> str:
    """The name a closed room keeps (DESIGN.md §28.2): ``'#build', 7 -> '#build~closed-7'``.
    Its own id makes it unique, so ``UNIQUE(name)`` never blocks a close."""
    out = f"{name}~closed-{room_id}"
    if split_closed(out) != (name, room_id):
        raise ValueError(f"not an open room name and id: {name!r}, {room_id!r}")
    return out


def split_closed(name: str) -> tuple[str, int] | None:
    """``(base, id)`` for a closed room's name, None for any other string."""
    m = CLOSED_ROOM_RE.fullmatch(name) if isinstance(name, str) else None
    return (m.group(1), int(m.group(2))) if m else None


def display_room(name: str) -> str:
    """The name people see: a closed room's base name, an open name unchanged."""
    s = split_closed(name)
    return s[0] if s else name


def room_ref(ref: str) -> str:
    """A room the human typed (``report --room``, ``rooms delete``; DESIGN.md §28.5): a closed
    room's full name as is (lower-cased), else ``normalize_room`` (which raises InvalidName)."""
    n = ref.strip().lower() if isinstance(ref, str) else ref
    if split_closed(n) is not None:
        return n
    return normalize_room(ref)


def valid_host(host: str) -> bool:
    """A remote host name (``HOST_RE``); the local host '' is not one."""
    return isinstance(host, str) and HOST_RE.fullmatch(host) is not None


def session_key(harness: str, host: str, rest: str) -> str:
    """A participant's session key (DESIGN.md §27.5.4): ``<harness>:<rest>`` on this
    machine (the keys every earlier version wrote), ``<harness>@<host>:<rest>`` for a
    remote host. ``UNIQUE(harness, session_key)`` then keeps hosts apart."""
    if host == LOCAL_HOST:
        return f"{harness}:{rest}"
    if not valid_host(host):
        raise ValueError(f"not a host name: {host!r}")
    return f"{harness}@{host}:{rest}"


def split_session_key(key: str) -> tuple[str, str, str] | None:
    """The inverse of ``session_key``: ``(harness, host, rest)``, or None for a key in
    neither form. Neither a harness nor a host name contains ':', so the first ':'
    ends the head (a Codex thread id may contain ':' itself)."""
    head, sep, rest = key.partition(":")
    if not sep or not head:
        return None
    harness, at, host = head.partition("@")
    if not harness or (at and not valid_host(host)):
        return None
    return harness, host, rest


@dataclass(frozen=True)
class Room:
    id: int
    name: str
    created_at: float
    created_by: str
    paused: bool
    paused_reason: str | None
    budget_per_hour: int
    budget_remaining: int
    budget_window_start: float
    budget_notice_window: float | None
    hop_count: int
    hop_limit: int
    last_msg_at: float | None
    rules_text: str = ""
    rules_version: int = 1
    private: bool = False  # seen only by its people (§44, #74)
    call_voice: bool = False  # every call here starts with Voice on (§52.3)
    call_listen: bool = False  # every agent here listens on calls (§52.3)
    quiet: bool = False  # agents that join here join quiet (§50.1, #975)
    review_on_link: bool = False  # an agent's new PR or MR link asks for a review (§37.16, #816)
    cloud_agents: bool = False  # a cloud agent may join here (§49.16, #1054): only a stored 1 is on

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Room":
        return cls(
            id=r["id"],
            name=r["name"],
            created_at=r["created_at"],
            created_by=r["created_by"],
            paused=bool(r["paused"]),
            paused_reason=r["paused_reason"],
            budget_per_hour=r["budget_per_hour"],
            budget_remaining=r["budget_remaining"],
            budget_window_start=r["budget_window_start"],
            budget_notice_window=r["budget_notice_window"],
            hop_count=r["hop_count"],
            hop_limit=r["hop_limit"],
            last_msg_at=r["last_msg_at"],
            rules_text=r["rules_text"] if "rules_text" in r.keys() else "",  # read-only old-schema reports
            rules_version=r["rules_version"] if "rules_version" in r.keys() else 1,
            private=bool(r["private"]) if "private" in r.keys() else False,
            call_voice=bool(r["call_voice"]) if "call_voice" in r.keys() else False,
            call_listen=bool(r["call_listen"]) if "call_listen" in r.keys() else False,
            quiet=bool(r["quiet"]) if "quiet" in r.keys() else False,
            review_on_link=bool(r["review_on_link"]) if "review_on_link" in r.keys() else False,
            cloud_agents=r["cloud_agents"] == 1 if "cloud_agents" in r.keys() else False,
        )

    @property
    def slug(self) -> str:
        return room_slug(self.name)

    @property
    def closed(self) -> bool:
        """Closed by ``/close`` (DESIGN.md §28): its name is ``#<name>~closed-<id>``."""
        return split_closed(self.name) is not None

    @property
    def display_name(self) -> str:
        return display_room(self.name)

    @property
    def budget_reset_at(self) -> float:
        return self.budget_window_start + 3600.0

    @property
    def budget_on(self) -> bool:
        """A wake budget is set (§8.5, #965). 0 an hour is no limit: nothing is spent or refilled."""
        return self.budget_per_hour > 0

    @property
    def budget_spent(self) -> bool:
        """The room has a budget and this hour's wakes are all used."""
        return self.budget_on and self.budget_remaining <= 0


# An agent's look (#1281, DESIGN.md §29.12): a colour from this fixed list and one or two letters, which an
# admin gives one agent, in every room it is in. Stored as ``<colour>:<letters>``; the CHECK on
# ``memberships.look`` holds only that shape, so another colour here is never a migration.
LOOK_COLORS = ("blue", "teal", "green", "olive", "orange", "red", "pink", "violet")
_LOOK_LETTERS_RE = re.compile(r"[A-Za-z0-9]{1,2}")
# An agent's own picture (#1281, §29.12): ``memberships.picture`` is a random id the broker makes, which the
# ``agent_pictures`` rows of its files share. Where an agent has one it is shown instead of the colour and
# letters, so the store hands the page's readers the id in the look's place.
_PICTURE_ID_RE = re.compile(r"[0-9a-f]{32}")
AGENT_PICTURES_MAX = 100  # how many pictures (ids) a server holds; a connection's agents may share one


def parse_picture(value: object) -> str | None:
    """``value`` if it is a picture's id, else None (fail closed)."""
    return value if isinstance(value, str) and _PICTURE_ID_RE.fullmatch(value) else None


def _shown(stored: object) -> str | None:
    """What a tile shows of a stored value: a picture's id, a look, or None for neither."""
    return parse_picture(stored) or parse_look(stored)


def parse_look(value: object) -> str | None:
    """The stored form of a look, from the stored text (``teal:DL``) or a sent ``{"color", "letters"}``:
    letters in upper case. Anything else is None, no look, never an error (fail closed)."""
    colour: object = None
    letters: object = None
    if isinstance(value, str):
        colour, _, letters = value.partition(":")
    elif isinstance(value, dict):
        colour, letters = value.get("color"), value.get("letters")
    if not isinstance(colour, str) or colour not in LOOK_COLORS:
        return None
    if not isinstance(letters, str) or not _LOOK_LETTERS_RE.fullmatch(letters):
        return None
    return f"{colour}:{letters.upper()}"


def one_look(stored: Iterable[object]) -> str | None:
    """The look of a row that folds one session's rooms (§29.12), where it may use another name, so be another
    agent, in each: the one they give it, a room with none not counting. Two that differ give None: the
    harness's icon."""
    got = {look for value in stored if (look := _shown(value)) is not None}
    return got.pop() if len(got) == 1 else None


def look_field(stored: object) -> dict[str, dict[str, str]]:
    """``{"look": {"color", "letters"}}``, or ``{"look": {"picture": id}}`` for an agent with a picture, for
    what the page is sent, or ``{}``: the key is there only when one of the two is set."""
    got = _shown(stored)
    if got is None:
        return {}
    if parse_picture(got):
        return {"look": {"picture": got}}
    colour, _, letters = got.partition(":")
    return {"look": {"color": colour, "letters": letters}}


@dataclass(frozen=True)
class Message:
    id: int
    room_id: int
    ts: float
    sender_membership_id: int | None
    sender_name: str
    sender_harness: str | None
    sender_kind: str
    via: str
    kind: str
    text: str
    reply_to: int | None
    mentions: list[str] = field(default_factory=list)
    # the device host of an agent sender (schema v2); None on this machine. A call line pushed by a hosted
    # call (§54) has the host that heard it, so the page can say "via <host>".
    sender_host: str | None = None
    sender_person_id: int | None = None  # a human sender other than the owner (schema v4, §32.2)
    # the sender's membership's picture id, else its look as stored (#1281), in the reads the page is sent;
    # None elsewhere
    sender_look: str | None = None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Message":
        try:
            mentions = json.loads(r["mentions"] or "[]")
        except ValueError:
            mentions = []
        return cls(
            id=r["id"],
            room_id=r["room_id"],
            ts=r["ts"],
            sender_membership_id=r["sender_membership_id"],
            sender_name=r["sender_name"],
            sender_harness=r["sender_harness"],
            sender_kind=r["sender_kind"],
            via=r["via"],
            kind=r["kind"],
            text=r["text"],
            reply_to=r["reply_to"],
            mentions=list(mentions),
            sender_host=r["sender_host"] if "sender_host" in r.keys() else None,
            sender_person_id=r["sender_person_id"] if "sender_person_id" in r.keys() else None,
            sender_look=r["sender_look"] if "sender_look" in r.keys() else None,
        )


@dataclass(frozen=True)
class Meeting:
    """One call transcribed into a room (DESIGN.md §52). The link itself is not a column:
    only the platform is kept. ``error`` is a short fixed phrase, never a URL.

    A hosted call (§54, #623) is one whose lines a person's machine pushes in: ``source`` says so,
    ``token_id``, ``owner_person_id`` (None: the owner) and ``host`` (the token's device name when it
    began) say whose machine, ``key_hash`` is the sha256 of its key (never the key), ``model`` is
    what the host claimed it transcribes with, and ``lines_pushed`` counts the lines it has posted
    (``started_at`` is when its key was registered). A call the broker's own bot follows has
    ``source`` ``server`` and none of the rest."""

    id: int
    room_id: int
    state: str  # joining, live, ended
    started_at: float
    ended_at: float | None
    started_by: str
    platform: str  # zoom, meet, teams, or unknown (a hosted call that did not say)
    error: str | None
    source: str = "server"  # server, hosted
    key_hash: str | None = None
    token_id: int | None = None
    owner_person_id: int | None = None
    host: str | None = None
    model: str | None = None
    lines_pushed: int = 0
    # when the call went from joining to live (None while it is joining, and for a call that was live
    # before schema 43 recorded it): "Live since" in the call's details (§54)
    live_at: float | None = None

    @property
    def hosted(self) -> bool:
        return self.source == "hosted"

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Meeting":
        return cls(
            id=r["id"],
            room_id=r["room_id"],
            state=r["state"],
            started_at=r["started_at"],
            ended_at=r["ended_at"],
            started_by=r["started_by"],
            platform=r["platform"],
            error=r["error"],
            source=r["source"],
            key_hash=r["key_hash"],
            token_id=r["token_id"],
            owner_person_id=r["owner_person_id"],
            host=r["host"],
            model=r["model"],
            lines_pushed=r["lines_pushed"],
            live_at=r["live_at"],
        )


MAX_PINS = 5  # a room's pinned decisions (#292, DESIGN.md §48)
# the avatars an admin may upload (#498, DESIGN.md §29.11): for these harnesses, in these two schemes, as
# these types, at most this big; ``db.SCHEMA`` says the same in its CHECKs
ICON_HARNESSES = ("claude", "codex", "cursor", "devin", "opencode")
# and for the platforms a call can be on (#623, §29.9): the page shows each platform's own logo
# (static/calls/), and an admin may upload another image over it, in the same table
ICON_PLATFORMS = ("zoom", "meet", "teams")
# every name ``agent_icons.harness`` may hold, in the order Settings lists them
ICON_SLOTS = ICON_HARNESSES + ICON_PLATFORMS
ICON_SCHEMES = ("light", "dark")
ICON_TYPES = ("image/png", "image/webp")
ICON_MAX_BYTES = 256 * 1024
ICON_MAX_SIDE = 512


@dataclass(frozen=True)
class Pin:
    """A message a person pinned in its room (#292): shown to every agent that joins, and in the
    web UI's room header."""

    message: Message
    pinned_by: str
    pinned_at: float


@dataclass(frozen=True)
class Member:
    """An active membership joined with its participant: the buddy-list row."""

    membership_id: int
    participant_id: int
    room_id: int
    name: str
    harness: str
    status: str
    tier: str | None
    tier_note: str | None
    away: str | None
    approval_mode: str
    held: bool
    joined_at: float
    listen: bool = False  # call chatter may start a turn (§52.1)
    call_voice: str | None = None  # the voice a person pinned for it on calls; None: its default (§52.6)
    quiet: bool = False  # wake only for what is addressed (#548, §50); off until a person sets it
    # the room's coordinator (#976, §50.2): the room actions a person ticked for it, a tuple of the fixed keys
    # (possibly empty); None for every other member
    coordinator: tuple[str, ...] | None = None
    queued: int = 0
    inflight: int = 0
    parked: bool = False
    parked_reason: str | None = None
    host: str = ""  # the participant's device (DESIGN.md §49.1); '' only for a scripted test agent
    wakes_at: float | None = None  # when held chatter wakes it (#137), from the engine
    status_line: str | None = None
    status_line_at: float | None = None
    status_line_stale: bool = False
    status_line_remaining_s: float | None = None
    claims: tuple[dict[str, Any], ...] = ()  # advisory outside work held by this membership (§46)
    # the display name of the person it belongs to (#496, §29.10): its device's token's person. None
    # when that can't be worked out, and the page and who() then say nothing. Set by member_rows
    owner: str | None = None
    # the plugin's version as its calls reported it, and how its major compares to the server's (§49.13):
    # "" when nothing was seen of it or its harness has no versioned plugin, else current, major or unknown
    plugin_state: str = ""
    plugin_version: str | None = None
    plugin_note: str = ""  # one sentence when the major differs or the version is unknown
    # its newest sign of life (a hook, a call, a say, a status report), and, when no wait is open and it has
    # been quiet too long, the time it was last heard from (#814, §49.14); None: connected, or nothing known
    heard_at: float | None = None
    not_connected_since: float | None = None
    # a cloud agent its Claude routine wakes (§49.17, #1060): ``{at, ok, result, broken}`` of its last fire
    # (``at`` None before the first); None for every other member
    routine: dict[str, Any] | None = None
    # the avatar a cloud agent shows in place of the cloud tile (#1072): a harness's slot, from where its
    # token's connector sign-in answered; None for every other member. A picture only
    avatar: str | None = None
    # the colour and letters an admin gave it (#1281, §29.12), as stored; None: its harness's icon
    look: str | None = None
    own_look: str | None = None  # the stored look alone, where ``look`` is a picture's id (the Inspector's)
    # a cloud agent's waiting messages as a neutral line (§8.5, §49.16), and what its connection said it is
    # (a claim, cut to 80): ``shown_as`` is the harness a Claude Code client name shows it as, label and tile
    # only (the tier stays cloud). None for every other member
    unread_note: str | None = None
    client_name: str | None = None
    client_version: str | None = None
    shown_as: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Event:
    id: int
    ts: float
    room_id: int | None
    membership_id: int | None
    participant_id: int | None
    kind: str
    data: dict[str, Any]

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Event":
        try:
            data = json.loads(r["data"] or "{}")
        except ValueError:
            data = {}
        return cls(
            id=r["id"],
            ts=r["ts"],
            room_id=r["room_id"],
            membership_id=r["membership_id"],
            participant_id=r["participant_id"],
            kind=r["kind"],
            data=data,
        )


@dataclass(frozen=True)
class PasskeyRow:
    """A ``passkeys`` row (DESIGN.md §31.2): one of the owner's passkeys, as WebAuthn
    registered it: the credential id, its COSE public key, the signature counter last seen,
    the name the owner gave it and the authenticator's AAGUID."""

    credential_id: bytes
    public_key: bytes
    sign_count: int
    name: str
    aaguid: str | None
    created_at: float
    last_used_at: float | None
    person_id: int | None = None  # whose (schema 4, §32.2): None is the owner's

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "PasskeyRow":
        return cls(**{k: r[k] for k in r.keys()})


@dataclass(frozen=True)
class AgentTokenRow:
    """An ``agent_tokens`` row (DESIGN.md §49.1): a person's token for the agents on one device.
    Only the token's sha256 is kept. Live until revoked, by its person or by their removal."""

    id: int
    person_id: int | None  # whose: None is the owner
    device: str
    token_hash: str
    created_at: float
    last_used_at: float | None
    revoked_at: float | None
    via: str = "token"  # how it was made: typed in Settings ("token"), or a browser sign-in ("oauth", §49.9)
    client_name: str | None = None  # a sign-in: what the agent called itself (a claim, cut to 80)
    cloud: int = 0  # a cloud agent's token (§49.16, #1054): 1, set when it was made; anything else is not
    signed_in_from: str | None = (
        None  # a cloud agent's sign-in (#1055): the host of the https address it answered
    )

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "AgentTokenRow":
        return cls(**{k: r[k] for k in r.keys()})

    @property
    def is_cloud(self) -> bool:
        """A cloud agent's token: only a stored 1 says so (§49.16)."""
        return self.cloud == 1


@dataclass(frozen=True)
class ListenerKeyRow:
    """A ``listener_keys`` row (DESIGN.md §49.11): the sha256 of a key that the plugin's helper scripts
    made on the machine and claimed over a signed-in connection, the agent token that claimed it, and
    the one session it is for (None until the first one is named)."""

    id: int
    token_id: int
    key_hash: str
    session_id: str | None
    created_at: float
    last_used_at: float
    harness: str

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "ListenerKeyRow":
        return cls(**{k: r[k] for k in r.keys()})


@dataclass(frozen=True)
class McpSessionRow:
    """An ``mcp_sessions`` row (DESIGN.md §49.2, #823): the client that opened one of a token's MCP
    sessions (its own name and version, and the protocol it asked for), kept under the sha256 of the
    session's ID, so the broker can open that session again after a restart."""

    token_id: int
    sid_hash: str
    client_name: str
    client_version: str
    protocol: str
    opened_at: float

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "McpSessionRow":
        return cls(**{k: r[k] for k in r.keys()})


@dataclass(frozen=True)
class OAuthClientRow:
    """An ``oauth_clients`` row (DESIGN.md §49.9): an agent that registered to sign in through the
    browser (RFC 7591). A public client: no secret, and loopback redirect URIs or https ones an admin
    allows (#1055; ``redirect_uris`` is a JSON list, checked again at every step). The name is its own
    claim, shown on the consent page and nowhere trusted."""

    client_id: str
    client_name: str
    redirect_uris: list[str]
    created_at: float

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "OAuthClientRow":
        return cls(
            client_id=r["client_id"],
            client_name=r["client_name"],
            redirect_uris=json.loads(r["redirect_uris"]),
            created_at=r["created_at"],
        )


@dataclass(frozen=True)
class AgentIcon:
    """An ``agent_icons`` row without its bytes (DESIGN.md §29.11): the avatar an admin uploaded for one
    harness in one scheme. ``version`` is the start of the image's hash, the cache key in its URL. An
    ``agent_pictures`` row (§29.12) is the same thing for one agent: ``harness`` is then the picture's id."""

    harness: str
    scheme: str
    mime: str
    width: int
    height: int
    size: int  # the file's length in bytes
    sha256: str
    updated_at: float

    @property
    def version(self) -> str:
        return self.sha256[:12]


@dataclass(frozen=True)
class StoredFile:
    """A ``files`` row (DESIGN.md §53). The bytes are not in the database. ``sha256`` on a pending
    row is the hash the artifact line claimed, when it gave one; on a stored row it is the bytes."""

    id: str
    room_id: int
    name: str
    size: int | None
    sha256: str | None
    content_type: str
    uploader_name: str
    uploader_kind: str
    message_id: int | None
    state: str
    created_at: float
    stored_at: float | None
    upload_expires_at: float | None = None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "StoredFile":
        keys = r.keys()
        return cls(
            id=r["id"],
            room_id=r["room_id"],
            name=r["name"],
            size=r["size"],
            sha256=r["sha256"],
            content_type=r["content_type"],
            uploader_name=r["uploader_name"],
            uploader_kind=r["uploader_kind"],
            message_id=r["message_id"],
            state=r["state"],
            created_at=r["created_at"],
            stored_at=r["stored_at"],
            upload_expires_at=r["upload_expires_at"] if "upload_expires_at" in keys else None,
        )


@dataclass(frozen=True)
class FileGrant:
    """A one-time upload, or a short-lived download, stored as the sha256 of the token."""

    token_hash: str
    file_id: str
    kind: str
    expires_at: float
    used_at: float | None
    membership_id: int | None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "FileGrant":
        return cls(
            token_hash=r["token_hash"],
            file_id=r["file_id"],
            kind=r["kind"],
            expires_at=r["expires_at"],
            used_at=r["used_at"],
            membership_id=r["membership_id"],
        )


@dataclass(frozen=True)
class PersonRow:
    """A ``people`` row (DESIGN.md §32.2): someone other than the owner, added by the owner in
    the admin section. They sign in with their name and a password (the first one is a
    one-time password the owner hands them, ``must_reset`` until they choose their own) or a
    passkey of their own (``handle`` is their WebAuthn user id). A removed person keeps the
    row, so their messages keep their name, and loses their password, passkeys and sessions."""

    id: int
    name: str
    handle: bytes
    password_hash: str | None
    must_reset: bool
    password_expires_at: float | None  # a one-time password's end; None once they chose their own
    created_at: float
    removed_at: float | None
    email: str | None = None  # who they are: they sign in with it, Google too (#192, §39)
    first_name: str | None = None  # shown in People, Members and the invite (#192, §39.6)
    last_name: str | None = None
    admin: bool = False  # an admin has every privilege the owner has, except the owner's own (#569, §51)

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "PersonRow":
        d = {k: r[k] for k in r.keys()}
        d["handle"] = bytes(d["handle"] or b"")
        d["must_reset"] = bool(d["must_reset"])
        d["admin"] = bool(d["admin"])
        return cls(**d)

    @property
    def active(self) -> bool:
        return self.removed_at is None


# --------------------------------------------------------------------- agents
# "here", "everyone", "all" and "channel" are reserved too (issue #111): "here" and "everyone"
# are broadcast mentions (delivery/rules.py parse_broadcast); "all" and "channel" match nothing
# (there is no @all, no @channel) but are reserved against the day they might. "humans" is the
# @humans mention (delivery/rules.py mentions_humans, issue #138); "people" joins it reserved,
# though nothing is wired to it, the same way "all" and "channel" are. "call" is the @call a spoken
# line starts with in a live call (meeting/speech.py, DESIGN.md §52) and the sender of a call line
# when joinly gave no speaker, so it can never be an agent's name.
RESERVED_NAMES = frozenset(
    {
        "system",
        "user",
        "human",
        "admin",
        "root",
        "here",
        "everyone",
        "all",
        "channel",
        "humans",
        "people",
        "call",
    }
)

# a room's wake budget and hop limit (/budget, /hops, the room's wake dialog and a person's
# defaults, #131): 0..MAX_BUDGET and 0..MAX_HOPS; a hop limit of 0 turns the loop guard off.
# db.py's CHECKs on preferences repeat these numbers in SQL.
MAX_BUDGET = 1_000_000
MAX_HOPS = 1000

PULL_PATHS = frozenset({"wait", "read", "say"})
# A turn continuation a hook returns at Stop (DESIGN.md §9.4, §9.5, §49.4): a follow-up from a parked
# Stop hook, or a Devin Stop block. Two-phase: the hook's ack, then the next hook of that session.
CONTINUE_PATHS = frozenset({"stop_followup", "stop_block"})
HOOK_PATHS = frozenset({"hook_ctx", "hook_ups"}) | CONTINUE_PATHS
PRIO_LABEL = {2: "human", 1: "mention", 0: "chatter"}
# deliveries.reminders counts watchdog reminders; this is added once the watchdog is
# done with the item (escalated to the human, or answered with say()/pass())
WATCHDOG_DONE = 100


def _row_dict(r: sqlite3.Row) -> dict[str, Any]:
    return {k: r[k] for k in r.keys()}


@dataclass(frozen=True)
class Participant:
    """One agent session (DESIGN.md §4 ``participants``). The human is not one."""

    id: int
    harness: str
    session_key: str
    session_id: str | None
    status: str
    status_at: float | None
    status_src: str | None
    tier: str | None
    tier_note: str | None
    approval_mode: str
    away: str | None
    boundary_seq: int
    gen: str | None
    gen_tainted: bool
    rearms_in_gen: int
    hooks_seen_at: float | None
    last_say_at: float | None
    created_at: float
    last_seen: float | None
    ended_at: float | None
    # the agent's device (the host of the token it connects with, DESIGN.md §49.1); '' only for a
    # scripted test agent
    host: str = LOCAL_HOST
    status_line: str | None = None
    status_line_at: float | None = None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Participant":
        d = _row_dict(r)
        d["gen_tainted"] = bool(d["gen_tainted"])
        return cls(**d)

    @property
    def active(self) -> bool:
        return self.ended_at is None

    @property
    def idle_at_restart(self) -> bool:
        return self.status == "offline" and self.status_src == "restart:idle"


@dataclass(frozen=True)
class Membership:
    id: int
    room_id: int
    participant_id: int
    screen_name: str
    joined_at: float
    join_msg_id: int
    left_at: float | None
    left_reason: str | None
    kicked: bool
    held: bool
    held_at: float | None
    cursor_id: int
    peer_batch_boundary: int
    rules_seen: int = 0
    join_code_hash: str | None = None  # the join code it was given, hashed (#304)
    listen: bool = False  # call chatter may start a turn (§52.1)
    quiet: bool = False  # wake only for what is addressed (#548, §50)
    listen_call_id: int | None = None
    listen_wakes: int = 0
    call_voice: str | None = None  # the Kokoro voice a person pinned for its lines on calls (§52.6)
    look: str | None = None  # ``<colour>:<letters>``, the tile an admin gave it (#1281, §29.12)
    picture: str | None = None  # the id of the picture an admin gave it, shown instead of the look (§29.12)

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Membership":
        d = _row_dict(r)
        d["kicked"] = bool(d["kicked"])
        d["held"] = bool(d["held"])
        d["quiet"] = bool(d["quiet"])
        d["listen"] = bool(d["listen"])
        return cls(**d)

    @property
    def active(self) -> bool:
        return self.left_at is None


@dataclass(frozen=True)
class Coordinator:
    """A room's coordinator (#976, §50.2): the one membership a person named to run the room actions they
    ticked. ``actions`` are keys of ``commands.COORDINATOR_ACTIONS``; ``named_by`` is the person's name."""

    room_id: int
    membership_id: int
    name: str  # its screen name now
    actions: tuple[str, ...]
    named_by: str
    named_by_person: int | None
    named_at: float


@dataclass(frozen=True)
class Item:
    """A delivery row joined with its message: what an envelope renders."""

    membership_id: int
    message_id: int
    prio: int
    mentioned: bool
    state: str
    batch_id: int | None
    attempts: int
    notified_at: float | None
    ts: float
    sender_name: str
    sender_kind: str
    sender_harness: str | None
    text: str
    reply_to: int | None
    mentions: tuple[str, ...] = ()
    redelivered: bool = False  # re-delivered once after a turn ended unanswered (§8.5)
    # the watchdog's state for an unanswered @mention (§8.5): the number of
    # reminders sent, plus WATCHDOG_DONE once it is finished (escalated or answered)
    reminders: int = 0
    in_context_at: float | None = None
    sender_host: str | None = None  # a remote agent sender's host (DESIGN.md §27.11)
    meeting_id: int | None = None  # the call that supplied this line (§52.1)
    reply_to_me: bool = False  # a reply to the recipient's own message (#137, §8.2)

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Item":
        try:
            mentions = tuple(json.loads(r["mentions"] or "[]"))
        except (ValueError, IndexError, KeyError):
            mentions = ()
        opt: dict[str, Any] = {}
        for k in ("redelivered", "reminders", "in_context_at", "sender_host", "reply_to_me", "meeting_id"):
            try:
                opt[k] = r[k]
            except (IndexError, KeyError):
                pass
        return cls(
            membership_id=r["membership_id"],
            message_id=r["message_id"],
            prio=r["prio"],
            mentioned=bool(r["mentioned"]),
            state=r["state"],
            batch_id=r["batch_id"],
            attempts=r["attempts"],
            notified_at=r["notified_at"],
            ts=r["ts"],
            sender_name=r["sender_name"],
            sender_kind=r["sender_kind"],
            sender_harness=r["sender_harness"],
            text=r["text"],
            reply_to=r["reply_to"],
            mentions=mentions,
            redelivered=bool(opt.get("redelivered") or 0),
            reminders=int(opt.get("reminders") or 0),
            in_context_at=opt.get("in_context_at"),
            sender_host=opt.get("sender_host"),
            reply_to_me=bool(opt.get("reply_to_me") or 0),
            meeting_id=opt.get("meeting_id"),
        )

    @property
    def prio_label(self) -> str:
        return PRIO_LABEL.get(self.prio, "chatter")

    @property
    def reminded(self) -> bool:
        """The watchdog brought this @mention back at least once and it is still
        unanswered (§8.5): shown as ``reminder=yes``."""
        return self.reminders % WATCHDOG_DONE > 0

    @property
    def watch_done(self) -> bool:
        return self.reminders >= WATCHDOG_DONE


@dataclass(frozen=True)
class Answer:
    """Another agent's chat message that may have answered a person's question (DESIGN.md §8.8): who
    posted it and when, what it replied to and @mentioned, and when its author had the question in
    context (None: never, so the post is not an answer to it)."""

    message_id: int
    sender: str
    ts: float
    reply_to: int | None
    mentions: tuple[str, ...]
    seen_at: float | None


@dataclass(frozen=True)
class Batch:
    id: int
    membership_id: int
    path: str
    kind: str
    wake_kind: str | None
    wake_reason: str | None
    budget_counted: bool
    state: str
    created_at: float
    posted_at: float | None
    confirmed_at: float | None
    expired_at: float | None
    expire_reason: str | None
    turn_start_at: float | None
    first_action_at: float | None
    evidence: str | None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Batch":
        d = _row_dict(r)
        d["budget_counted"] = bool(d["budget_counted"])
        return cls(**d)


@dataclass(frozen=True)
class Release:
    """What ``rules.releasable`` decided may go out now (DESIGN.md §8.2)."""

    items: tuple[Item, ...]
    kind: str  # 'priority' (mid-task) | 'wake' (idle) | 'pull'
    counted: bool  # decrements the room's wake budget
    reason: str  # 'human' | 'reminder' | 'mention' | 'chatter' (report split)
    listen_wake: bool = False  # listening, rather than ordinary chatter, drove this offer (§52.1)

    @property
    def has_chatter(self) -> bool:
        return any(i.prio == 0 for i in self.items)

    @property
    def has_human(self) -> bool:
        return any(i.prio == 2 for i in self.items)


@dataclass(frozen=True)
class Route:
    """An adapter's pure routing verdict: sink(id, path) | pull |
    defer (nothing now, not parked: re-evaluated on the next status change or
    tick) | none(reason) (parked)."""

    kind: str
    path: str | None = None
    sink_id: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class HookEvent:
    """The allowlisted fields a hook relays (DESIGN.md §7.2 step 4, §49.4)."""

    harness: str
    event: str
    sid: str | None = None
    gen: str | None = None
    tool: str | None = None
    tool_use_id: str | None = None
    ok: bool | None = None
    stop_hook_active: bool | None = None
    source: str | None = None
    reason: str | None = None
    permission_mode: str | None = None
    notification: str | None = None  # a Notification hook's type (``permission_prompt``), §7.4
    tokens: tuple[tuple[int, str], ...] = ()
    subagent_bg: bool = False
    t: float | None = None
    max_wait_s: float | None = None
    # a turn's end that was not a completed turn: Grok Build's StopCancelled and StopFailure, which the broker
    # reads as a Stop (``ev``) but which say the continued turn never ran its follow-up (§49.15)
    aborted: bool = False
    # a later round of a listener that was already waiting (``X-Switchboard-Again``), which comes back as a
    # Stop but ends no turn (§49.4); a session held at a prompt while idle waits on through one (#1150)
    again: bool = False

    @property
    def ev(self) -> str:
        """Event name normalised to the Claude spelling (postToolUse -> PostToolUse)."""
        return canonical_event(self.event)


_EVENT_ALIASES = {
    "sessionstart": "SessionStart",
    "userpromptsubmit": "UserPromptSubmit",
    "beforesubmitprompt": "UserPromptSubmit",
    "pretooluse": "PreToolUse",
    "posttooluse": "PostToolUse",
    "posttoolusefailure": "PostToolUseFailure",
    "stop": "Stop",
    "interrupt": "Interrupt",
    "sessionend": "SessionEnd",
    "notification": "Notification",
    "permissionrequest": "PermissionRequest",
}

# Hook events that only tell the room something about a session and are never answered (DESIGN.md §49.9,
# #472): a Notification (Claude Code's open permission prompt) and a PermissionRequest (Codex's and
# Devin's). The first can decide nothing; the second can in the harness, so the plugins' hook for it is a
# command that discards the server's reply (a hook that cannot approve or deny, §11), and the broker
# answers it with nothing whatever its state. Everything that handles one checks this set, so a new
# report-only event is added here and nowhere else.
REPORT_ONLY_EVENTS = frozenset({"Notification", "PermissionRequest"})


def canonical_event(name: str) -> str:
    return _EVENT_ALIASES.get((name or "").lower(), name or "")


@dataclass(frozen=True)
class HookOut:
    kind: str  # 'context' | 'continue' | 'park' (a Stop hook that waits on sink_id)
    text: str
    batch_id: int | None = None
    ack: str | None = None
    sink_id: int | None = None


# ----------------------------------------------------------------- actions
@dataclass(frozen=True)
class ResolveSink:
    sink_id: int
    result: dict[str, Any]


@dataclass(frozen=True)
class Notice:
    room_id: int | None
    level: str  # 'info' | 'warn'
    text: str
    persist: bool = True


@dataclass(frozen=True)
class Snapshot:
    room_id: int


Action = ResolveSink | Notice | Snapshot
