"""A cloud agent's wake through a Claude routine (DESIGN.md §49.17, #1060): what is saved, and what is sent.

Pure, no I/O. ``broker/routine_wake.py`` keeps the token's setting, decides with
``delivery.rules.RoutineWake`` and makes the one request; this module says which fire URL and token may be
saved, the fixed text a fire carries, and what an answer from the endpoint means.

- **The URL** is exactly ``https://api.anthropic.com/v1/claude_code/routines/trig_<id>/fire``, compared after
  parsing: no userinfo, no port, no query, no fragment, the host in lower case, the id ``trig_`` then letters
  and digits, capped (``fire_url_problem``). Only the routine id is kept; the URL is rebuilt from it
  (``fire_url``), so what is requested is never a string a person typed.
- **The token** is printable ASCII with no spaces, capped. Anthropic's start with ``sk-ant-oat01-``, which the
  page names; the check does not require it. It is a secret: never returned, logged or posted.
- **The text** names the room, the agent's name there and the message id, never the message: the run reads
  that through its connector, as peer text (``fire_text``).
"""

from __future__ import annotations

import re
import urllib.parse

FIRE_HOST = "api.anthropic.com"
FIRE_PATH_RE = re.compile(r"/v1/claude_code/routines/(trig_[A-Za-z0-9]{1,64})/fire")
ROUTINE_ID_RE = re.compile(r"trig_[A-Za-z0-9]{1,64}")
URL_MAX = 200
TOKEN_MAX = 512
TOKEN_MIN = 8
TOKEN_RE = re.compile(r"[\x21-\x7e]+")  # printable ASCII, no space
TOKEN_HINT = "sk-ant-oat01-"
ANTHROPIC_VERSION = "2026-10-21"


def fire_url(routine_id: str) -> str:
    """The one URL a fire is sent to, rebuilt from a routine id ``ROUTINE_ID_RE`` already passed."""
    if not ROUTINE_ID_RE.fullmatch(routine_id):
        raise ValueError("not a routine id")
    return f"https://{FIRE_HOST}/v1/claude_code/routines/{routine_id}/fire"


def routine_of(raw: object) -> str | None:
    """The routine id of a fire URL, or None when ``raw`` is not exactly one (``fire_url_problem``)."""
    return None if fire_url_problem(raw) is not None else _routine(raw)  # type: ignore[arg-type]


def _routine(raw: str) -> str | None:
    m = FIRE_PATH_RE.fullmatch(urllib.parse.urlsplit(raw).path)
    return m.group(1) if m else None


def fire_url_problem(raw: object) -> str | None:
    """Why ``raw`` is not a routine's fire URL, or None. A near miss (another host, http, a port, a sign-in,
    a query, a fragment, another path, an id with other characters) is refused, never corrected."""
    want = "Give the routine's fire URL: https://api.anthropic.com/v1/claude_code/routines/trig_…/fire."
    if not isinstance(raw, str) or not raw:
        return want
    if len(raw) > URL_MAX or not raw.isascii() or any(c.isspace() or not c.isprintable() for c in raw):
        return want
    try:
        u = urllib.parse.urlsplit(raw)
        port = u.port
    except ValueError:
        return want
    if u.scheme != "https" or u.netloc != FIRE_HOST or u.hostname != FIRE_HOST or port is not None:
        return want
    if u.username is not None or u.password is not None or u.query or u.fragment or "?" in raw or "#" in raw:
        return want
    if _routine(raw) is None:
        return want
    return None


def token_problem(raw: object) -> str | None:
    """Why ``raw`` is not a routine's token, or None: printable ASCII with no spaces, ``TOKEN_MIN`` to
    ``TOKEN_MAX`` characters."""
    if not isinstance(raw, str) or not TOKEN_MIN <= len(raw) <= TOKEN_MAX or not TOKEN_RE.fullmatch(raw):
        return (
            f"Give the routine's token: {TOKEN_MIN} to {TOKEN_MAX} printable characters with no spaces"
            f" (Anthropic's start with {TOKEN_HINT})."
        )
    return None


def fire_text(room: str, name: str, message_id: int) -> str:
    """What a fire says: switchboard's own fixed words, the room, the agent's name and the message id. Never
    the message, which the run reads through its connector as peer text."""
    room = room if room.startswith("#") else "#" + room
    return (
        f"switchboard: you are {name} in {room}, and message {message_id} there is addressed to you."
        f" Join {room} as {name}, read it and answer there. Call pass() when you are done."
    )


# ------------------------------------------------------------------ what an answer means
# An outcome is one of:
#   ok       a run started (2xx)
#   unknown  the request may have reached the endpoint and the answer was lost (a timeout, a cut connection):
#            never retried, since there is no idempotency key, and counted as a fire
#   rate     429: wait for its Retry-After
#   retry    500, 503, another 5xx, or nothing of the request went out (connect, TLS): back off
#   broken   400, 401, 403, 404, another 4xx, a redirect, an address that may not be reached: stop until saved
OUTCOMES = ("ok", "unknown", "rate", "retry", "broken")


def outcome_of(status: int) -> str:
    if 200 <= status < 300:
        return "ok"
    if status == 429:
        return "rate"
    if 500 <= status < 600:
        return "retry"
    return "broken"


def retry_after_s(raw: object) -> float | None:
    """A ``Retry-After`` header's seconds (an integer form only; a date is not read), or None."""
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,7}", raw.strip()):
        return None
    return float(int(raw.strip()))


# Why a wake stopped (shown on the token's row, in plain words) and how its last fire went. Fixed sentences: a
# reason is never built from an answer or an exception, which the person cannot trust and may carry the token.
BROKEN = {
    "400": "The routine refused the request (400): it may be paused. Save the wake again once it runs.",
    "401": "The routine did not take its token (401): make a new token for its API trigger and save it here.",
    "403": "Anthropic says this account may not fire routines (403).",
    "404": "There is no such routine (404): check the fire URL.",
    "redirect": "The fire URL answered with a redirect, which is not followed.",
    "status": "The routine answered with an error switchboard does not retry.",
    "blocked": "The fire URL's host resolved to an address switchboard may not reach.",
}
RESULTS = {
    "ok": "started a run",
    "unknown": "sent, no answer in time (it may have started a run)",
    "rate": "the routine's hourly limit was reached: it waits",
    "retry": "Anthropic's service failed: it tries again",
    "broken": "stopped",
}


def broken_code(status: int | None, code: str | None = None) -> str:
    """The ``BROKEN`` key for a status or a failure code that stops the wake."""
    if code is not None:
        return code if code in BROKEN else "status"
    s = str(status)
    return s if s in BROKEN else "status"
