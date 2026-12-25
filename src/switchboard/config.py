"""config.toml loading (DESIGN.md §2). Every key is optional."""

from __future__ import annotations

import dataclasses
import getpass
import os
import re
import tomllib
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from switchboard.models import RESERVED_NAMES
from switchboard.paths import Paths

SCREEN_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")
# a Kokoro voice name, as joinly takes it (``bm_george``): a short word, nothing else reaches joinly
VOICE_RE = re.compile(r"[a-z0-9_]{1,32}")
# Agents may not take a screen name that starts with the human's name, so a login
# name that prefixes a harness's usual names (claude-1, dev -> devin-1) is not used.
_AGENT_PREFIXES = ("claude", "codex", "cursor", "devin", "grok", "antigravity")
FALLBACK_HUMAN_NAME = "me"


def default_human_name() -> str:
    """The login name, lowercased, if it is a valid human screen name; else ``me``."""
    try:
        name = getpass.getuser().lower()
    except Exception:  # no login name for this uid (OSError; KeyError before 3.13)
        return FALLBACK_HUMAN_NAME
    if (
        not SCREEN_NAME_RE.match(name)
        or name in RESERVED_NAMES
        or name.startswith("switchboard")
        or any(p.startswith(name) for p in _AGENT_PREFIXES)
    ):
        return FALLBACK_HUMAN_NAME
    return name


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class DeliveryCfg:
    quiet_s: float = 3.0
    max_hold_s: float = 60.0
    listen_quiet_s: float = 15.0
    listen_hold_s: float = 40.0
    # a person's question on the call wakes a listener after this much room quiet (§52.1)
    listen_ask_s: float = 1.0
    listen_max_wakes: int = 40
    # chatter that doesn't address an idle agent waits this long before it wakes it (#137,
    # DESIGN.md §8.2): just inside a 5-minute prompt cache. 0: the quiet period, as before 0.29
    unaddressed_hold_s: float = 270.0
    batch_max_msgs: int = 20
    batch_max_chars: int = 6000
    pull_max_chars: int = 24000  # read()/say() unread answers (tool results), rendered
    rate_limit_s: float = 10.0
    # wakes a room may spend an hour. 0 = no limit, the default (#965), as for the loop guard
    # below: Pause is the brake. A person's own default in Settings, /budget <n> or a room's wake
    # dialog sets a number. Rooms that exist keep theirs (§8.5, §42)
    budget_per_hour: int = 0
    # the loop guard: pause a room after this many agent messages in a row with none from a
    # person. 0 = off, the default (#406): Pause is the brake, and a
    # person's own default in Settings, /hops <n> or a room's wake dialog turns the guard on.
    # Rooms that exist keep the limit they have: a room's limit is that room's setting (§8.5, §42)
    hop_limit: int = 0
    watchdog_s: float = 120.0
    watchdog_max: int = 2
    catchup_n: int = 8
    max_msg_chars: int = 4000
    offer_backstop_s: float = 1800.0
    hook_ack_s: float = 5.0
    pull_ack_s: float = 10.0

    def __post_init__(self) -> None:
        for name in ("listen_quiet_s", "listen_hold_s", "listen_ask_s"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 < value <= 3600:
                raise ConfigError(f"[delivery] {name} must be a number greater than 0 and at most 3600")
        if type(self.listen_max_wakes) is not int or not 1 <= self.listen_max_wakes <= 10000:
            raise ConfigError("[delivery] listen_max_wakes must be an integer from 1 to 10000")


# Claude Code and Codex have a Stop listener that wakes an idle session, so a long wait() is never
# needed: it holds the whole session, and the person's typing and the harness's own notices don't end it.
# Their default is 60 s (#878, DESIGN.md §6.1), well under what their clients allow. The measured limits:
# wait() caps, measured with each harness's CLI in November 2026 (#547, DESIGN.md §6.1): Claude Code
# uses the plugin timeout and background-result confirmation for a 600 s wait (#558); Codex
# ends a call at its default tool_timeout_sec of 300 s; Cursor at 60 s; Devin at 120 s (§49.7).
@dataclass(frozen=True)
class ClaudeCfg:
    wait_cap_s: int = 60


@dataclass(frozen=True)
class CodexCfg:
    wait_cap_s: int = 60
    ctx_max_chars: int = 5000


@dataclass(frozen=True)
class CursorCfg:
    wait_cap_s: int = 55
    ctx_max_chars: int = 8000


# Grok Build has a Stop listener too (§49.15), so its wait() default is Claude Code's and Codex's 60 s.
@dataclass(frozen=True)
class GrokCfg:
    wait_cap_s: int = 60
    ctx_max_chars: int = 8000


# Antigravity CLI has a Stop listener too (§49.20), so its wait() default is the same 60 s.
@dataclass(frozen=True)
class AntigravityCfg:
    wait_cap_s: int = 60
    ctx_max_chars: int = 8000


@dataclass(frozen=True)
class OpenCodeCfg:
    wait_cap_s: int = 50


@dataclass(frozen=True)
class DevinCfg:
    wait_cap_s: int = 600
    rearm: bool = True
    rearm_max_per_prompt: int = 2
    rearm_max_per_hour: int = 12  # per session: re-arms spend the room's shared wake budget
    ctx_max_chars: int = 6000


@dataclass(frozen=True)
class ReviewCfg:
    # Ignored since /catchup (DESIGN.md §26), which never looks for agentsview: still accepted
    # so a 0.2.0 config.toml loads; the broker logs a warning once at start when it is set.
    agentsview: str = ""


# Keys that only the local agent path read, retired in 0.38.0 (#385): still accepted, so a config.toml of
# an earlier release loads, and ignored. The broker logs one warning at start naming those it found, as
# it does for ``[review] agentsview``.
RETIRED_KEYS: dict[str, frozenset[str]] = {
    "claude": frozenset({"sessions_dir", "inbox_hold_s", "inbox_idle_expire_s"}),
    "codex": frozenset(
        {"control_socket", "home", "bin", "queue_fallback", "require_thread_proof", "restart_grace_s"}
    ),
    "cursor": frozenset({"stop_park_s", "max_unconfirmed_followups"}),
}


@dataclass(frozen=True)
class FilesCfg:
    """How large a file may be, and how much one room may hold (DESIGN.md §53).

    Retention is not here: an admin sets it, and the proxy's body limit has to match ``max_mb``,
    which a page setting cannot change.
    """

    max_mb: int = 25
    room_mb: int = 500

    def __post_init__(self) -> None:
        if isinstance(self.max_mb, bool) or not isinstance(self.max_mb, int) or not 1 <= self.max_mb <= 1024:
            raise ConfigError("[files] max_mb must be an integer from 1 to 1024")
        if (
            isinstance(self.room_mb, bool)
            or not isinstance(self.room_mb, int)
            or not 1 <= self.room_mb <= 1_048_576
        ):
            raise ConfigError("[files] room_mb must be an integer from 1 to 1048576")


def _joinly_url_ok(url: str) -> bool:
    """An http(s) URL of at most 300 characters with a host and no user name or password in it.
    The key in config.toml and ``SWITCHBOARD_JOINLY_URL`` both go through this."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:  # an unbalanced "[" in the host, say
        return False
    return (
        len(url) <= 300
        and parts.scheme in ("http", "https")
        and bool(parts.netloc)
        and not parts.username
        and not parts.password
    )


# the most calls ``[meeting] max_calls`` may allow: one joinly holds about 2.7 GiB a live call (#604), so
# 50 is already far past one machine, and a typo like 500 is refused rather than believed
MAX_CALLS_CEILING = 50

# the Whisper models ``[meeting] stt_model`` may name (#617, DESIGN.md §52): names faster-whisper 1.1 (joinly
# 0.5.4's) knows, the three the proof of concept measured and ``small``, which sits between. It is a short
# list and not "anything faster-whisper takes" because that also takes a Hugging Face repository id or a
# path, and what joinly downloads onto the machine that follows your calls is not left to a typo.
# Empty is "joinly's own choice" (``base`` on a CPU, ``distil-large-v3`` on CUDA).
STT_MODELS = ("base", "small", "distil-large-v3", "large-v3-turbo")

# how the bot's calls become text (#764, DESIGN.md §52.7): the call's own captions, or Whisper in joinly
TRANSCRIBERS = ("captions", "whisper")


@dataclass(frozen=True)
class MeetingCfg:
    """Where joinly listens, the voice it speaks with, the model it transcribes with, and how many calls it
    follows at once (DESIGN.md §52). Empty ``joinly_url``: ``/meeting`` says how to set it. All are the
    operator's, from this file (the URL, the limit and the model also from ``SWITCHBOARD_JOINLY_URL``,
    ``SWITCHBOARD_MEETING_MAX_CALLS`` and ``SWITCHBOARD_MEETING_STT_MODEL``), never from a room.

    ``tts_voice`` is a Kokoro voice name (``bm_george``, ``af_bella``): a short word of
    lowercase letters, digits and underscores, passed to joinly as it connects.

    ``max_calls`` is how many calls may be joining or live across all rooms, 1 to 50. It is the guard
    on the bot's memory: one joinly takes about 2.7 GiB for each live call, so a broker with a
    4 GiB bot follows one.

    ``stt_model`` (``SWITCHBOARD_MEETING_STT_MODEL``) is the Whisper model joinly transcribes with, one of
    ``STT_MODELS``. Empty is unset: the bridge then leaves ``model_name`` out of joinly's settings and
    joinly keeps the model its image was built with, without a lookup on the network. A name sends joinly to
    Hugging Face for it on the first call (§52).

    ``transcriber`` (``SWITCHBOARD_MEETING_TRANSCRIBER``, #764) is how the bot turns the call into text:
    ``captions`` reads the platform's own captions and runs no speech model, ``whisper`` runs joinly's.
    Empty is unset, and unset means captions, except that a ``stt_model`` an admin named is a sign they
    want Whisper, so with that set and no ``transcriber`` the bot keeps Whisper. ``mode`` is the answer.

    ``talker_api_key`` (``SWITCHBOARD_TALKER_API_KEY``, #806) is the one key of the model provider the call
    talker (§52.11) uses, the operator's, never a room's. Empty is unset: ``/meeting talker on`` then says so
    and no talker runs. It is never shown (the field has no ``repr``), logged, sent to a page or put in a
    room. ``talker_model`` (``SWITCHBOARD_TALKER_MODEL``) is the model's name, a setting and not hard-coded.
    ``talker_call_budget`` is the most tokens (what was sent and what came back) a talker spends on one call,
    the per-call cost cap: past it the talker stops with a notice."""

    joinly_url: str = ""
    tts_voice: str = "bm_george"
    max_calls: int = 1
    stt_model: str = ""
    transcriber: str = ""
    talker_api_key: str = field(default="", repr=False)
    talker_model: str = "claude-haiku-5-5"
    talker_call_budget: int = 60_000

    @property
    def mode(self) -> str:
        """``captions`` or ``whisper``: what the bot transcribes with."""
        if self.transcriber:
            return self.transcriber
        return "whisper" if self.stt_model else "captions"

    def __post_init__(self) -> None:
        if not VOICE_RE.fullmatch(self.tts_voice):
            raise ConfigError("[meeting] tts_voice must be a short word of a-z, 0-9 and _, like bm_george")
        if self.stt_model not in ("", *STT_MODELS):  # a wrong type is not in the tuple either
            raise ConfigError(f"[meeting] stt_model must be one of {', '.join(STT_MODELS)}, or empty")
        if self.transcriber not in ("", *TRANSCRIBERS):
            raise ConfigError(f"[meeting] transcriber must be one of {', '.join(TRANSCRIBERS)}, or empty")
        if (
            isinstance(self.max_calls, bool)
            or not isinstance(self.max_calls, int)
            or not 1 <= self.max_calls <= MAX_CALLS_CEILING
        ):
            raise ConfigError(f"[meeting] max_calls must be an integer from 1 to {MAX_CALLS_CEILING}")
        key = self.talker_api_key.strip() if isinstance(self.talker_api_key, str) else None
        if key is None or (key and not TALKER_KEY_RE.fullmatch(key)):
            # the value is never repeated: it is a secret
            raise ConfigError(
                "[meeting] talker_api_key must be 8 to 400 letters, digits, dots, underscores or hyphens"
            )
        if key != self.talker_api_key:
            object.__setattr__(self, "talker_api_key", key)
        if not isinstance(self.talker_model, str) or not TALKER_MODEL_RE.fullmatch(self.talker_model):
            raise ConfigError(
                "[meeting] talker_model must be a model name of 1 to 80 letters, digits and . _ : -"
            )
        if (
            isinstance(self.talker_call_budget, bool)
            or not isinstance(self.talker_call_budget, int)
            or not 1000 <= self.talker_call_budget <= 5_000_000
        ):
            raise ConfigError(
                "[meeting] talker_call_budget must be a whole number of tokens from 1000 to 5000000"
            )
        url = self.joinly_url.strip()
        if url != self.joinly_url:
            object.__setattr__(self, "joinly_url", url)
        if url and not _joinly_url_ok(url):
            raise ConfigError("[meeting] joinly_url must be an http(s) URL")


@dataclass(frozen=True)
class SecurityCfg:
    # DESIGN.md §27.5.7: human commands (switchboard say/cmd/login ...) from a process under a
    # remote login on this machine (sshd, dropbear, mosh-server, ...). Off: refused.
    allow_ssh_cli: bool = False


@dataclass(frozen=True)
class NotifyCfg:
    """[notify] (DESIGN.md §62, #723): where a person's webhook may point. Off, the broker posts only to
    public addresses, so a person on a hosted broker cannot make it reach a service on its own network.
    An operator on a home network, with a webhook on a private address, turns it on."""

    allow_private_webhooks: bool = False


@dataclass(frozen=True)
class WebCfg:
    """[web] (DESIGN.md §30.2, #1022): ``host_cookies`` names the session, browser-binding and ceremony
    cookies ``__Host-<name>`` (``Secure``, ``Path=/``, no ``Domain``) when the origin is https, so a sibling
    host under the same parent domain can't set a cookie of the same name over them. Off by default; it
    does nothing on a desktop http origin, where the browser would refuse a ``__Host-`` cookie."""

    host_cookies: bool = False


@dataclass(frozen=True)
class Config:
    human_name: str = field(default_factory=default_human_name)
    # SWITCHBOARD_HUMAN_NAME set it: then it wins over a rename in Settings too (#114, §41)
    human_name_from_env: bool = False
    port: int = 7419
    # the web UI's listen address and public URL (DESIGN.md §30; `start --listen/--public-url`):
    # loopback and http://switchboard.localhost:<port> unless both are set
    listen: str = "127.0.0.1"
    public_url: str = ""
    # where the store lives (§4.1, §4.4): "" is this home's switchboard.db, or a Postgres URL, which the
    # broker opens since #1030. Kept out of repr: a Postgres URL can hold a password
    store_url: str = field(default="", repr=False)
    delivery: DeliveryCfg = field(default_factory=DeliveryCfg)
    claude: ClaudeCfg = field(default_factory=ClaudeCfg)
    codex: CodexCfg = field(default_factory=CodexCfg)
    cursor: CursorCfg = field(default_factory=CursorCfg)
    devin: DevinCfg = field(default_factory=DevinCfg)
    opencode: OpenCodeCfg = field(default_factory=OpenCodeCfg)
    grok: GrokCfg = field(default_factory=GrokCfg)
    antigravity: AntigravityCfg = field(default_factory=AntigravityCfg)
    review: ReviewCfg = field(default_factory=ReviewCfg)
    security: SecurityCfg = field(default_factory=SecurityCfg)
    meeting: MeetingCfg = field(default_factory=MeetingCfg)
    notify: NotifyCfg = field(default_factory=NotifyCfg)
    files: FilesCfg = field(default_factory=FilesCfg)
    web: WebCfg = field(default_factory=WebCfg)
    # the retired keys the file had (``section.key``), ignored: reported once when the broker starts
    retired: tuple[str, ...] = ()

    @classmethod
    def explicit(cls, human_name: str, **fields: Any) -> "Config":
        """A ``Config`` from the values given, reading neither the environment nor the login name
        (§3.3, #1038): for a host that builds settings for each home it runs. ``human_name`` is
        required and checked as ``config.toml``'s is; ``fields`` are ``Config``'s other fields."""
        if not isinstance(human_name, str) or not SCREEN_NAME_RE.match(human_name):
            raise ConfigError("human_name must match ^[a-z][a-z0-9_-]{0,23}$")
        return cls(human_name=human_name, **fields)

    def replace(self, **changes: Any) -> "Config":
        return dataclasses.replace(self, **changes)

    def with_delivery(self, **changes: Any) -> "Config":
        return dataclasses.replace(self, delivery=dataclasses.replace(self.delivery, **changes))


_SECTIONS = {
    "delivery": DeliveryCfg,
    "claude": ClaudeCfg,
    "codex": CodexCfg,
    "cursor": CursorCfg,
    "devin": DevinCfg,
    "opencode": OpenCodeCfg,
    "grok": GrokCfg,
    "antigravity": AntigravityCfg,
    "review": ReviewCfg,
    "security": SecurityCfg,
    "meeting": MeetingCfg,
    "notify": NotifyCfg,
    "files": FilesCfg,
    "web": WebCfg,
}


def _coerce(cls: type, name: str, value: Any, where: str) -> Any:
    """Check ``value`` against the field's declared type (not its default's)."""
    fields = {f.name: f for f in dataclasses.fields(cls)}
    f = fields[name]
    kind = f.type if isinstance(f.type, str) else getattr(f.type, "__name__", "")
    if kind == "bool":
        if not isinstance(value, bool):
            raise ConfigError(f"{where}.{name} must be true or false")
        return value
    if kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            raise ConfigError(f"{where}.{name} must be a number")
        if value < 0:
            raise ConfigError(f"{where}.{name} must be >= 0")
        return float(value)
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{where}.{name} must be an integer")
        if value < 0:
            raise ConfigError(f"{where}.{name} must be >= 0")
        return value
    if kind == "str":
        if not isinstance(value, str):
            raise ConfigError(f"{where}.{name} must be a string")
        return value
    return value


def _section(cls: type, data: Any, where: str) -> Any:
    if not isinstance(data, dict):
        raise ConfigError(f"[{where}] must be a table")
    names = {f.name for f in dataclasses.fields(cls)}
    unknown = sorted(set(data) - names)
    if unknown:
        raise ConfigError(f"unknown key(s) in [{where}]: {', '.join(unknown)}")
    return cls(**{k: _coerce(cls, k, v, where) for k, v in data.items()})


def from_dict(data: dict[str, Any]) -> Config:
    top = {k: v for k, v in data.items() if k not in _SECTIONS}
    unknown = sorted(set(top) - {"human_name", "port", "listen", "public_url", "store_url"})
    if unknown:
        raise ConfigError(f"unknown top-level key(s): {', '.join(unknown)}")
    kwargs: dict[str, Any] = {}
    if "human_name" in top:
        name = top["human_name"]
        if not isinstance(name, str) or not SCREEN_NAME_RE.match(name):
            raise ConfigError("human_name must match ^[a-z][a-z0-9_-]{0,23}$")
        kwargs["human_name"] = name
    if "port" in top:
        port = top["port"]
        if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
            raise ConfigError("port must be an integer in 0..65535")
        kwargs["port"] = port
    for key in ("listen", "public_url"):  # checked when the broker starts (daemon.web_settings)
        if key in top:
            if not isinstance(top[key], str):
                raise ConfigError(f"{key} must be a string")
            kwargs[key] = top[key]
    if "store_url" in top:
        if not isinstance(top["store_url"], str):
            raise ConfigError("store_url must be a string")
        kwargs["store_url"] = _store_url(top["store_url"], "store_url")
    retired: list[str] = []
    for key, cls in _SECTIONS.items():
        if key in data:
            table = data[key]
            gone = RETIRED_KEYS.get(key, frozenset())
            if isinstance(table, dict):
                retired += [f"{key}.{k}" for k in sorted(table) if k in gone]
                table = {k: v for k, v in table.items() if k not in gone}
            kwargs[key] = _section(cls, table, key)
    return Config(**kwargs, retired=tuple(retired))


def _store_url(raw: str, where: str) -> str:
    """The store URL's own check (``store_engine.check_syntax``), its message under ``where``. The
    value is never repeated: a Postgres URL can hold a password. This module imports sqlalchemy only then."""
    if not raw.strip():
        return ""
    from switchboard import store_engine

    try:
        return store_engine.check_syntax(raw)
    except store_engine.StoreURLError as e:
        raise ConfigError(str(e).replace("store_url", where, 1)) from None


TALKER_KEY_RE = re.compile(r"[A-Za-z0-9_.\-]{8,400}")
TALKER_MODEL_RE = re.compile(r"[A-Za-z0-9._:\-]{1,80}")
# the call talker's key and model from the environment, so a deployment keeps the key in its secrets (§52.11)
TALKER_KEY_ENV = "SWITCHBOARD_TALKER_API_KEY"
TALKER_MODEL_ENV = "SWITCHBOARD_TALKER_MODEL"
# the human's name from the environment: a deployment's manifest names its admin (§32.4),
# where the container's own user (``switchboard``) would make it ``me``
HUMAN_NAME_ENV = "SWITCHBOARD_HUMAN_NAME"
# the meeting bot's address from the environment: a Kubernetes manifest (and Argo with it) points the
# broker at joinly beside it in the pod, where config.toml sits on the volume and a manifest can't
# write it (§52, docs/DEPLOY.md). As for the human's name, a non-empty value wins over the file.
JOINLY_URL_ENV = "SWITCHBOARD_JOINLY_URL"
# the store's URL from the environment, so a deployment keeps a Postgres password in its secrets (§4.1, #1018)
STORE_URL_ENV = "SWITCHBOARD_STORE_URL"
# how many calls the broker follows at once, from the environment for the same reason (§52)
MAX_CALLS_ENV = "SWITCHBOARD_MEETING_MAX_CALLS"
# the speech-to-text model, from the environment for the same reason (§52, #617)
STT_MODEL_ENV = "SWITCHBOARD_MEETING_STT_MODEL"
# captions or Whisper, from the environment for the same reason (§52.7, #764)
TRANSCRIBER_ENV = "SWITCHBOARD_MEETING_TRANSCRIBER"


def load(paths: Paths) -> Config:
    """Read ``$SWITCHBOARD_HOME/config.toml`` if it exists; defaults otherwise. A non-empty
    ``SWITCHBOARD_HUMAN_NAME`` sets ``human_name`` over both, a non-empty
    ``SWITCHBOARD_JOINLY_URL`` sets ``[meeting] joinly_url`` over the file, a non-empty
    ``SWITCHBOARD_MEETING_MAX_CALLS`` sets ``[meeting] max_calls`` over it, and a non-empty
    ``SWITCHBOARD_MEETING_STT_MODEL`` sets ``[meeting] stt_model`` over it, and a non-empty
    ``SWITCHBOARD_MEETING_TRANSCRIBER`` sets ``[meeting] transcriber``, and a non-empty
    ``SWITCHBOARD_STORE_URL`` sets ``store_url``."""
    try:
        raw = paths.config.read_bytes()
    except FileNotFoundError:
        cfg = Config()
    else:
        try:
            data = tomllib.loads(raw.decode("utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
            raise ConfigError(f"{paths.config}: {e}") from None
        cfg = from_dict(data)
    env = os.environ.get(HUMAN_NAME_ENV, "").strip()
    if env:
        if not SCREEN_NAME_RE.match(env):
            raise ConfigError(f"{HUMAN_NAME_ENV} must match ^[a-z][a-z0-9_-]{{0,23}}$")
        cfg = cfg.replace(human_name=env, human_name_from_env=True)
    env = os.environ.get(JOINLY_URL_ENV, "").strip()
    if env:
        if not _joinly_url_ok(env):  # never ignored: a typo here would turn /meeting off without a word
            raise ConfigError(
                f"{JOINLY_URL_ENV} must be an http(s) URL (300 characters at most, no user name or password)"
            )
        cfg = cfg.replace(meeting=dataclasses.replace(cfg.meeting, joinly_url=env))
    env = os.environ.get(MAX_CALLS_ENV, "").strip()
    if env:
        # ASCII digits only: "+2", "2.0", "0x2" and other scripts' digits are typos, not a count.
        # Never ignored: a bad value would leave the limit at 1 (or the file's) with no word of why.
        if not re.fullmatch(r"[0-9]{1,3}", env) or not 1 <= int(env) <= MAX_CALLS_CEILING:
            raise ConfigError(f"{MAX_CALLS_ENV} must be a whole number from 1 to {MAX_CALLS_CEILING}")
        cfg = cfg.replace(meeting=dataclasses.replace(cfg.meeting, max_calls=int(env)))
    env = os.environ.get(STT_MODEL_ENV, "").strip()
    if env:
        # Never ignored: a typo would leave the model at the file's, or at joinly's own, and the operator
        # would believe the one they named was running. The value is not repeated, as for the other two.
        if env not in STT_MODELS:
            raise ConfigError(f"{STT_MODEL_ENV} must be one of {', '.join(STT_MODELS)}")
        cfg = cfg.replace(meeting=dataclasses.replace(cfg.meeting, stt_model=env))
    env = os.environ.get(TRANSCRIBER_ENV, "").strip()
    if env:
        if env not in TRANSCRIBERS:  # never ignored: a typo must not leave the default in force unseen
            raise ConfigError(f"{TRANSCRIBER_ENV} must be one of {', '.join(TRANSCRIBERS)}")
        cfg = cfg.replace(meeting=dataclasses.replace(cfg.meeting, transcriber=env))
    env = os.environ.get(TALKER_KEY_ENV, "").strip()
    if env:
        if not TALKER_KEY_RE.fullmatch(env):  # never ignored, and never repeated: it is a secret
            raise ConfigError(
                f"{TALKER_KEY_ENV} must be 8 to 400 letters, digits, dots, underscores or hyphens"
            )
        cfg = cfg.replace(meeting=dataclasses.replace(cfg.meeting, talker_api_key=env))
    env = os.environ.get(TALKER_MODEL_ENV, "").strip()
    if env:
        if not TALKER_MODEL_RE.fullmatch(env):
            raise ConfigError(
                f"{TALKER_MODEL_ENV} must be a model name of 1 to 80 letters, digits and . _ : -"
            )
        cfg = cfg.replace(meeting=dataclasses.replace(cfg.meeting, talker_model=env))
    env = os.environ.get(STORE_URL_ENV, "").strip()
    if env:  # never ignored, and never repeated: it can hold a password
        cfg = cfg.replace(store_url=_store_url(env, STORE_URL_ENV))
    return cfg
