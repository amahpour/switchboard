"""``[web] host_cookies`` (issue #1022, DESIGN.md §30.2): on an https origin, the session, device and
ceremony cookies are ``__Host-<name>`` cookies (``Secure``, ``Path=/``, no ``Domain``), so a sibling host
under the same parent domain can't shadow them with a cookie of the same name. Off (the default), and on a
desktop http origin, every cookie is exactly as it was. Every reader accepts only the name in force.

A test fails if the prefix is missing, if a cookie keeps a ``Domain`` or a narrower ``Path``, if a reader
still accepts the other name, or if the setting changes a desktop broker."""

from __future__ import annotations

import shutil
from collections.abc import Iterator

import httpx
import pytest
from conftest import TEST_HUMAN, InProcBroker, make_tmp_home

from switchboard.broker.auth import COOKIE_NAME, WebOrigin
from switchboard.config import Config, WebCfg

PUBLIC = "https://sb.example.com"
HOST = "sb.example.com"


def broker(host_cookies: bool, origin: str | None = PUBLIC) -> InProcBroker:
    home = make_tmp_home()
    cfg = Config(human_name=TEST_HUMAN, web=WebCfg(host_cookies=host_cookies))
    return InProcBroker(home, cfg, web_origin=WebOrigin.parse(origin) if origin else None).start()


@pytest.fixture
def on() -> Iterator[InProcBroker]:
    b = broker(True)
    try:
        yield b
    finally:
        b.stop()
        shutil.rmtree(b.home, ignore_errors=True)


@pytest.fixture
def off() -> Iterator[InProcBroker]:
    b = broker(False)
    try:
        yield b
    finally:
        b.stop()
        shutil.rmtree(b.home, ignore_errors=True)


def client(b: InProcBroker, cookie: str | None = None) -> httpx.Client:
    headers = {"Host": HOST}
    if cookie:
        headers["Cookie"] = cookie
    return httpx.Client(
        base_url=f"http://127.0.0.1:{b.port}", headers=headers, timeout=10.0, follow_redirects=False
    )


def set_cookies(r: httpx.Response) -> dict[str, tuple[str, list[str]]]:
    """Every Set-Cookie of a response: name -> (value, lower-cased attributes)."""
    out = {}
    for raw in r.headers.get_list("set-cookie"):
        first, *rest = [p.strip() for p in raw.split(";")]
        name, _, value = first.partition("=")
        out[name] = (value, [a.lower() for a in rest])
    return out


def login(b: InProcBroker) -> httpx.Response:
    with client(b) as c:
        r = c.get(b.login_url().removeprefix(PUBLIC))
    assert r.status_code == 303, r.text
    return r


def hardened(attrs: list[str]) -> bool:
    return "secure" in attrs and "path=/" in attrs and not any(a.startswith("domain") for a in attrs)


def test_session_cookie_is_a_host_cookie_when_on(on: InProcBroker) -> None:
    """Sign-in, the sliding refresh and the logout deletion all use ``__Host-switchboard_session``."""
    r = login(on)
    cookies = set_cookies(r)
    assert list(cookies) == ["__Host-" + COOKIE_NAME]
    sid, attrs = cookies["__Host-" + COOKIE_NAME]
    assert hardened(attrs) and "httponly" in attrs and "samesite=strict" in attrs
    with client(on, f"__Host-{COOKIE_NAME}={sid}") as c:
        me = c.get("/api/me")
        assert me.status_code == 200
        assert list(set_cookies(me)) == ["__Host-" + COOKIE_NAME]
        assert hardened(set_cookies(me)["__Host-" + COOKIE_NAME][1])
        out = c.post(
            "/logout",
            json={},
            headers={"Origin": PUBLIC, "X-Switchboard": "1", "Content-Type": "application/json"},
        )
        gone = set_cookies(out)
        assert list(gone) == ["__Host-" + COOKIE_NAME] and "max-age=0" in gone["__Host-" + COOKIE_NAME][1]
        assert hardened(gone["__Host-" + COOKIE_NAME][1])


def test_a_plain_session_cookie_is_ignored_when_on(on: InProcBroker) -> None:
    """Readers accept only the active name: a plain-named cookie, as a sibling could set, signs no one in."""
    sid, _ = set_cookies(login(on))["__Host-" + COOKIE_NAME]
    with client(on, f"{COOKIE_NAME}={sid}") as c:
        assert c.get("/api/me").status_code == 401
    with client(on, f"__Host-{COOKIE_NAME}={sid}") as c:
        assert c.get("/api/me").status_code == 200


def test_off_is_exactly_as_before_and_ignores_a_host_cookie(off: InProcBroker) -> None:
    """The default keeps the plain name; a ``__Host-`` one is not accepted."""
    cookies = set_cookies(login(off))
    assert list(cookies) == [COOKIE_NAME]
    sid, attrs = cookies[COOKIE_NAME]
    assert "secure" in attrs and "path=/" in attrs
    with client(off, f"__Host-{COOKIE_NAME}={sid}") as c:
        assert c.get("/api/me").status_code == 401
    with client(off, f"{COOKIE_NAME}={sid}") as c:
        assert c.get("/api/me").status_code == 200


def test_setup_ceremony_cookie_is_a_host_cookie_when_on(on: InProcBroker) -> None:
    """The claim ceremony's cookie (also a ceremony cookie) takes the prefix, Secure and Path=/."""
    link = on.paths.test_claim_link.read_text().strip()
    token = link.split("#t=", 1)[1]
    with client(on) as c:
        r = c.post(
            "/api/setup/begin",
            json={"token": token},
            headers={"Origin": PUBLIC, "X-Switchboard": "1", "Content-Type": "application/json"},
        )
    assert r.status_code == 200, r.text
    cookies = set_cookies(r)
    assert list(cookies) == ["__Host-switchboard_setup"], cookies
    assert hardened(cookies["__Host-switchboard_setup"][1])
    # the passkey's RP ID stays the exact host: the prefix is a cookie rule and changes nothing about it
    assert r.json()["options"]["publicKey"]["rp"]["id"] == HOST


def test_the_default_desktop_broker_is_unchanged_even_with_the_setting() -> None:
    """On the desktop's http origin browsers refuse ``__Host-`` cookies, so the setting is a no-op."""
    b = broker(True, origin=None)
    try:
        assert b.state.host_cookies is False
        assert b.state.cookie_name(COOKIE_NAME) == COOKIE_NAME
        r = httpx.get(
            b.login_url(), follow_redirects=False, headers={"Host": f"switchboard.localhost:{b.port}"}
        )
        assert list(set_cookies(r)) == [COOKIE_NAME]
        assert "secure" not in set_cookies(r)[COOKIE_NAME][1]
    finally:
        b.stop()
        shutil.rmtree(b.home, ignore_errors=True)


def test_the_setting_is_off_by_default_and_takes_only_booleans() -> None:
    from switchboard.config import ConfigError, from_dict

    assert Config().web.host_cookies is False
    assert from_dict({"web": {"host_cookies": True}}).web.host_cookies is True
    for bad in ("true", 1, "yes"):
        with pytest.raises(ConfigError):
            from_dict({"web": {"host_cookies": bad}})


def test_the_google_sign_in_binding_cookie_is_a_host_cookie_on_path_root_when_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one cookie whose path changes: with the setting on, Google sign-in's binding cookie is
    ``__Host-sb_oidc`` on ``Path=/`` (a ``__Host-`` cookie on the callback's path would be refused by the
    browser, and Google sign-in would fail), and with it off it stays ``sb_oidc`` on the callback's path."""
    from fakes.fake_oidc import CLIENT_ID, CLIENT_SECRET

    from switchboard.broker import oidc

    monkeypatch.setenv("SWITCHBOARD_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("SWITCHBOARD_OIDC_CLIENT_SECRET", CLIENT_SECRET)
    for setting, name, path in ((True, "__Host-sb_oidc", "/"), (False, "sb_oidc", oidc.CALLBACK_PATH)):
        b = broker(setting)
        try:
            with client(b) as c:
                r = c.get("/auth/oidc/start")
            assert r.status_code == 303, r.text
            cookies = set_cookies(r)
            assert name in cookies, cookies
            attrs = cookies[name][1]
            assert f"path={path}".lower() in attrs and "secure" in attrs
            assert not any(a.startswith("domain") for a in attrs)
            assert ("__Host-sb_oidc" in cookies) is setting
        finally:
            b.stop()
            shutil.rmtree(b.home, ignore_errors=True)
