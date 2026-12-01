"""A host's cap on the people in a workspace (#1099, DESIGN.md §3.3, §32.7): ``create_app(people_cap=...)``
is asked each time a person would be made. The owner counts, a removed person doesn't, and a cap that
raises or answers anything but None or a whole number refuses. Nothing is written when it refuses.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import InProcBroker, make_tmp_home
from test_passkeys import PUBLIC, Browser, stop
from test_people import add, set_up

from switchboard.broker.auth import WebOrigin

ROOT = Path(__file__).resolve().parents[2]


def broker(cap: Callable[[], Any] | None) -> InProcBroker:
    kw = {} if cap is None else {"people_cap": cap}
    return InProcBroker(make_tmp_home(), web_origin=WebOrigin.parse(PUBLIC), app_kw=kw).start()


@pytest.fixture
def capped() -> Iterator[tuple[InProcBroker, list[Any]]]:
    """A hosted broker whose cap the test changes while it runs (the cap is a callable for that)."""
    box: list[Any] = [3]
    b = broker(lambda: box[0])
    try:
        yield b, box
    finally:
        stop(b)


def names(b: InProcBroker) -> list[str]:
    return [p.name for p in b.on_loop(lambda: b.state.store.people())]


def refused(admin: Browser, name: str) -> Any:
    return admin.post("/api/people", {"name": name, "email": f"{name}@example.com"})


def test_the_add_at_the_cap_is_refused_with_the_sentence_and_nothing_is_stored(
    capped: tuple[InProcBroker, list[Any]],
) -> None:
    """Cap 3 = the owner and two people. The second add works; the third is a 409 `people_cap` with the
    sentence, and no row is made. Without the check the third add would succeed."""
    b, _ = capped
    admin = set_up(b)
    add(admin, "bob")
    add(admin, "carol")
    r = refused(admin, "dave")
    assert r.status_code == 409 and r.json()["error"] == "people_cap", r.text
    assert r.json()["message"] == "This workspace can have at most 3 people."
    assert names(b) == ["bob", "carol"]


def test_removing_someone_makes_room(capped: tuple[InProcBroker, list[Any]]) -> None:
    """A removed person doesn't count: at the cap, removing bob lets dave in. Without the removed_at filter
    in the count (or with it counting rows) dave would stay refused."""
    b, _ = capped
    admin = set_up(b)
    bob = add(admin, "bob")["person"]["id"]
    add(admin, "carol")
    assert refused(admin, "dave").status_code == 409
    assert admin.post(f"/api/people/{bob}/remove").status_code == 200
    assert refused(admin, "dave").status_code == 200
    assert names(b) == ["carol", "dave"]


def test_the_cap_is_asked_each_time_so_a_host_can_change_it(capped: tuple[InProcBroker, list[Any]]) -> None:
    """Raising the cap while the app runs lets the refused add through; lowering it below the count
    refuses (no one is removed)."""
    b, box = capped
    admin = set_up(b)
    add(admin, "bob")
    add(admin, "carol")
    assert refused(admin, "dave").status_code == 409
    box[0] = 4
    assert refused(admin, "dave").status_code == 200
    box[0] = 1
    r = refused(admin, "erin")
    assert r.status_code == 409 and r.json()["message"] == "This workspace can have at most 1 people."
    assert len(names(b)) == 3


def test_none_means_no_limit_and_unset_changes_nothing() -> None:
    """A cap that answers None, and no cap at all, add without limit. A broken `None` handling would
    treat it as 0 and refuse the first add."""
    for cap in (lambda: None, None):
        b = broker(cap)
        try:
            admin = set_up(b)
            for n in ("bob", "carol", "dave", "erin"):
                add(admin, n)
            assert len(names(b)) == 4
        finally:
            stop(b)


def boom() -> Any:
    raise RuntimeError("the host's database is down")


@pytest.mark.parametrize(
    "cap",
    [boom, lambda: True, lambda: "5", lambda: 2.5, lambda: -1, lambda: float("inf")],
    ids=["raises", "bool", "string", "float", "negative", "inf"],
)
def test_a_cap_that_raises_or_answers_a_bad_value_refuses(cap: Callable[[], Any]) -> None:
    """Fails closed: an exception, a bool (an int by subclass), a string, a float or a negative count
    refuses the add, with its own code and nothing stored. Taking any of them as 'no limit' fails this."""
    b = broker(cap)
    try:
        admin = set_up(b)
        r = refused(admin, "bob")
        assert r.status_code == 409 and r.json()["error"] == "people_cap", r.text
        assert names(b) == []
    finally:
        stop(b)


def test_a_cap_of_zero_refuses_everyone() -> None:
    """The owner alone is already past a cap of 0: no one can be added."""
    b = broker(lambda: 0)
    try:
        admin = set_up(b)
        assert refused(admin, "bob").json()["message"] == "This workspace can have at most 0 people."
    finally:
        stop(b)


def test_every_path_that_makes_a_person_is_checked() -> None:
    """The one place that makes a person is `people.add_person`, which asks the cap first; no other code
    in `src/` calls `Store.person_add`. A new path that skips the cap fails here and has to go through it."""
    out = subprocess.run(
        ["git", "grep", "-n", r"\.person_add(", "--", "src/"], cwd=ROOT, capture_output=True, text=True
    ).stdout.splitlines()
    assert [line.split(":", 1)[0] for line in out] == ["src/switchboard/broker/people.py"], out
