"""Connector sign-in (DESIGN.md §49.10, §49.16, #1055): the ``https`` redirect addresses an admin allows for a
browser sign-in, such as a chat app's connector callback.

Agent sign-in (``oauth.py``) registers loopback redirects, which reach only the machine the browser runs on.
A chat app's connector answers at its own site instead, so an admin may list ``https`` addresses that a
sign-in may also answer to. That loosens a guard (the maintainer's yes is quoted in #1055), so it is narrow:

- **Exact addresses only.** A redirect matches an entry when both parse to the same scheme (``https``), host,
  port (443 when none is written) and path, and neither has user info, a query or a fragment. Never a prefix
  and never a wildcard: another path, another port, a trailing slash or a host that merely starts with the
  entry's is another address. ``http`` stays loopback only (``oauth.redirect_problem``).
- **Nothing by default.** The list is empty until an admin saves one. ``SUGGESTED`` (Claude's connector
  callbacks) only fills the field in Settings; nothing is allowed until it is saved.
- **Only while cloud agents are on** (§49.16): ``allowed`` is empty while the admin's switch is off, and it is
  read again at registration, at authorization and at the token exchange, so a client registered while the
  switch was on is refused once it is off. A token issued through such a redirect is a cloud agent's.

Each address is one ``broker_settings`` row (``PREFIX``), checked again when it is read: what is on disk is
trusted no more than what arrives.
"""

from __future__ import annotations

import re
import urllib.parse
from typing import TYPE_CHECKING

from switchboard.broker import cloud_agents

if TYPE_CHECKING:  # pragma: no cover
    from switchboard.store import Store

PREFIX = "connector_redirect."  # the keys: connector_redirect.0 … connector_redirect.4
MAX = 5
URI_MAX = 200  # oauth.REDIRECT_MAX, and under a broker_settings value's 200
# Claude's connector callback (claude.ai on the web, Desktop, mobile and Cowork), as Anthropic's connector
# docs give it (2026-11-29), and the claude.com address they say it may move to. A suggestion only.
SUGGESTED = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)
HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")
PATH_RE = re.compile(r"/[A-Za-z0-9\-._~/%!$&'()*+,;=:]*")


class RedirectError(ValueError):
    """An address that may not be saved; the message says why, for the admin."""


def parse(uri: object) -> tuple[str, int, str] | None:
    """``uri`` as the (host, port, path) it is compared by, or None when it is not a plain ``https`` address:
    a dotted DNS host, an optional port, a path, and no user info, query or fragment."""
    if not isinstance(uri, str) or not uri or len(uri) > URI_MAX:
        return None
    if not re.fullmatch(r"[\x21-\x7e]+", uri) or any(c in uri for c in "\\?#@"):
        return None
    try:
        u = urllib.parse.urlsplit(uri)
        port = u.port
    except ValueError:
        return None
    host = u.hostname or ""
    if u.scheme != "https" or not HOST_RE.fullmatch(host) or len(host) > 253:
        return None
    # a DNS name, never an IP literal: a browser reads a host whose last label is all digits as IPv4
    if host.rsplit(".", 1)[-1].isdigit():
        return None
    # the authority is the host and a port, nothing else (no user info, no empty port, no stray characters)
    if u.netloc.lower() not in (host, f"{host}:{port}"):
        return None
    if port is not None and not 1 <= port <= 65535:
        return None
    if not PATH_RE.fullmatch(u.path):
        return None
    return host, 443 if port is None else port, u.path


def host_of(uri: str) -> str | None:
    """Where an ``https`` redirect answers, as a person reads it: the host, and its port when it isn't 443."""
    got = parse(uri)
    if got is None:
        return None
    host, port, _path = got
    return host if port == 443 else f"{host}:{port}"


def check(raw: object) -> list[str]:
    """What a ``PUT`` may send: a list of up to ``MAX`` plain ``https`` addresses, no two the same."""
    if not isinstance(raw, list):
        raise RedirectError("redirects is a list of addresses")
    if len(raw) > MAX:
        raise RedirectError(f"at most {MAX} addresses")
    out: list[str] = []
    seen: set[tuple[str, int, str]] = set()
    for n, item in enumerate(raw, 1):
        got = parse(item)
        if got is None:
            raise RedirectError(
                f"address {n} is not a plain https address: https://, a host name, a path, and no query,"
                " fragment or user info"
            )
        if got in seen:
            raise RedirectError(f"address {n} is there twice")
        seen.add(got)
        out.append(str(item))
    return out


def load(store: "Store") -> list[str]:
    """The saved addresses, each checked again; one that no longer passes is left out."""
    out = []
    for _key, raw in store.settings_with_prefix(PREFIX):
        if parse(raw) is not None:
            out.append(raw)
    return out[:MAX]


def save(store: "Store", raw: object) -> list[str]:
    """Check ``raw`` and replace the saved addresses with it, all or nothing. Returns what is now kept."""
    uris = check(raw)
    store.settings_replace_prefix(PREFIX, {f"{PREFIX}{n}": u for n, u in enumerate(uris)})
    return uris


def allowed(store: "Store") -> list[str]:
    """The addresses a sign-in may answer to now: the saved ones while cloud agents are on, else none."""
    return load(store) if cloud_agents.enabled(store) else []


def matches(store: "Store", uri: object) -> bool:
    """Whether ``uri`` is, after parsing, exactly one of the addresses allowed now."""
    got = parse(uri)
    return got is not None and any(parse(a) == got for a in allowed(store))
