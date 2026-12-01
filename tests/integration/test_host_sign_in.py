"""A host signs a person in, and its sign-in page offers Google through the host (#1098, DESIGN.md
§3.3, §38.6): a one-time login link made in code for a person, and ``create_app(sign_in_with=...)``.
No route mints a link; the only way is code a host runs."""

from __future__ import annotations

import pytest
from conftest import FakeClock, InProcBroker, make_tmp_home
from test_passkeys import PUBLIC, Browser, hosted_broker, stop
from test_people import join_as_bob, set_up

from switchboard.broker.app import create_app
from switchboard.broker.auth import WebOrigin
from switchboard.config import Config
from switchboard.paths import Paths

REFUSED = (
    "This login link is invalid, expired or already used.\n"
    "Run `switchboard login` in your terminal for a new one.\n"
)


def person_id(b: InProcBroker, admin: Browser) -> int:
    """Bob, who has set his own password (a session on a one-time password can't use the app)."""
    join_as_bob(b, admin)
    return next(p["id"] for p in admin.get("/api/people").json()["people"] if p["name"] == "bob")


def mint(b: InProcBroker, person_id: int | None = None) -> str:
    return b.on_loop(lambda: b.state.login_tokens.mint(person_id))


def test_a_person_link_signs_in_as_that_person_and_the_owners_is_unchanged() -> None:
    """The link for bob gives a session that is bob's, not the owner's; the owner's link still
    gives the owner's. Without a person in the token the session would be the owner's."""
    b = hosted_broker()
    try:
        admin = set_up(b)
        bob_id = person_id(b, admin)
        bob = Browser(b)
        r = bob.get(f"/login?t={mint(b, bob_id)}")
        assert r.status_code == 303 and r.headers["location"] == "/"
        me = bob.get("/api/me").json()
        assert (me["human"], me["admin"]) == ("bob", False)
        ev = [e for e in b.on_loop(lambda: b.state.store.recent_events(kinds=["login"], limit=50))]
        assert any(e.data.get("what") == "session" and e.data.get("person") == "bob" for e in ev)
        owner = Browser(b)
        assert owner.get(f"/login?t={mint(b)}").status_code == 303
        assert owner.get("/api/me").json()["admin"] is True
    finally:
        stop(b)


def test_used_expired_and_removed_person_links_are_refused_with_one_text() -> None:
    """Whatever the reason, the answer is the same, so a refusal tells nobody which it was."""
    clock = FakeClock()
    b = hosted_broker(clock)
    try:
        admin = set_up(b)
        bob_id = person_id(b, admin)
        used = mint(b, bob_id)
        assert Browser(b).get(f"/login?t={used}").status_code == 303
        expired = mint(b, bob_id)
        removed = mint(b, bob_id)
        assert admin.post(f"/api/people/{bob_id}/remove").status_code == 200
        ttl = b.state.login_tokens.ttl_s
        late = mint(b)
        clock.advance(ttl + 1)
        answers = []
        for tok in (used, expired, removed, late):
            br = Browser(b)
            r = br.get(f"/login?t={tok}")
            assert r.status_code == 403 and "set-cookie" not in r.headers
            assert br.get("/api/me").status_code == 401
            answers.append(r.text)
        assert answers == [REFUSED] * 4
        # the removed person's link, made while the clock still ran
        again = mint(b, bob_id)
        r = Browser(b).get(f"/login?t={again}")
        assert r.status_code == 403 and r.text == REFUSED
    finally:
        stop(b)


def host_broker(**kw: object) -> InProcBroker:
    home = make_tmp_home()
    return InProcBroker(home, web_origin=WebOrigin.parse(PUBLIC), app_kw=kw).start()


def test_the_sign_in_pages_state_follows_sign_in_with() -> None:
    """With sign_in_with the page says Google and where to go; without it nothing changes."""
    b = host_broker(sign_in_with=("google", "/host/google"))
    plain = host_broker()
    try:
        st = Browser(b).get("/api/auth/state").json()
        assert st["sso"] == "google" and st["sso_start"] == "/host/google"
        st = Browser(plain).get("/api/auth/state").json()
        assert st["sso"] == "coming soon" and "sso_start" not in st
    finally:
        stop(b)
        stop(plain)


def test_the_apps_own_oidc_wins_over_sign_in_with(monkeypatch: pytest.MonkeyPatch) -> None:
    """An app with its own Google client keeps its own start; the host's path is ignored."""
    from fakes.fake_oidc import CLIENT_ID, CLIENT_SECRET

    monkeypatch.setenv("SWITCHBOARD_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("SWITCHBOARD_OIDC_CLIENT_SECRET", CLIENT_SECRET)
    b = host_broker(sign_in_with=("google", "/host/google"))
    try:
        assert b.state.oidc is not None
        st = Browser(b).get("/api/auth/state").json()
        assert st["sso"] == "google" and "sso_start" not in st
    finally:
        stop(b)


@pytest.mark.parametrize(
    "path", ["//host", "https://x", "/a\\b", "", "x/y", "/" + "a" * 200, "/a b", "/a\nb"]
)
def test_a_bad_path_is_refused_when_the_app_is_built(path: str, tmp_path) -> None:
    """A path that could leave the origin (or not a path at all) never reaches the page."""
    with pytest.raises(ValueError):
        create_app(Paths.from_home(tmp_path), Config(human_name="alice"), sign_in_with=("google", path))


def test_a_good_path_is_accepted_at_the_limit(tmp_path) -> None:
    create_app(
        Paths.from_home(tmp_path), Config(human_name="alice"), sign_in_with=("google", "/" + "a" * 199)
    )
