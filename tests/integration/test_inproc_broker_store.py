"""A test's use of a running ``InProcBroker``'s store runs on the broker's loop (tests/store_view.py, #1275).

The broker uses its one connection on its loop. A test that read ``broker.state.store`` on its own thread
shared that connection, and a room that was there came back as ``None`` (#1274). The thread each statement
ran on is recorded here, rather than the race being hoped for."""

from __future__ import annotations

import functools
import threading
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import store_view
from conftest import InProcBroker
from pg_suite import raw

from switchboard.store import Store


def statement_threads(b: InProcBroker, run: Any) -> set[threading.Thread]:
    """The threads the statements of ``run()`` ran on, read from the store's connection itself: every SQL
    statement of SQLite's (its trace), or each one of the Postgres store's."""
    seen: list[tuple[str, threading.Thread]] = []

    def note(sql: str) -> None:
        if "marker-1275" in sql:  # not what the broker runs for itself meanwhile
            seen.append((sql, threading.current_thread()))

    def patch(on: bool) -> None:
        store = b.state.store
        if store.backend == "sqlite":
            store.con.set_trace_callback(note if on else None)
        elif on:
            real = store.sql._execute

            def recording(stmt: Any, params: Any) -> Any:
                note(str(params))
                return real(stmt, params)

            store.sql._execute = recording
        else:
            del store.sql._execute

    b.on_loop(patch, True)
    try:
        run()
    finally:
        b.on_loop(patch, False)
    assert seen, "no statement was recorded"
    return {t for _, t in seen}


def test_a_store_method_called_from_the_tests_thread_runs_on_the_brokers_loop(broker: InProcBroker) -> None:
    """Fails if the method runs on the test's thread, on the connection the loop is using."""
    store = broker.state.store
    assert isinstance(store, Store)
    ran = statement_threads(broker, lambda: store.get_room("#marker-1275"))
    assert ran == {broker.thread}
    assert statement_threads(broker, lambda: broker.state.store.get_room("#marker-1275")) == {broker.thread}


@pytest.mark.sqlite_only("on Postgres a test's thread gets a connection of its own")
def test_raw_sql_from_the_tests_thread_runs_and_is_read_on_the_brokers_loop(broker: InProcBroker) -> None:
    """Fails if the statement runs on the test's thread, or if its rows are still unread when the cursor
    comes back: the row planted after it would then be among them."""
    con = raw(broker.state.store)
    got: list[Any] = []

    def read() -> None:
        got.append(con.execute("SELECT key FROM meta WHERE key LIKE ? ORDER BY key", ("marker-1275%",)))

    broker.on_loop(broker.state.store.meta_set, "marker-1275-a", "1")
    assert statement_threads(broker, read) == {broker.thread}
    broker.on_loop(broker.state.store.meta_set, "marker-1275-b", "1")
    assert [r[0] for r in got[0].fetchall()] == ["marker-1275-a"]

    rows = con.execute("SELECT key FROM meta WHERE key LIKE ? ORDER BY key", ("marker-1275%",))
    assert next(iter(rows))[0] == "marker-1275-a"
    assert rows.fetchone()[0] == "marker-1275-b"  # a loop left early leaves the rest, as SQLite's cursor does
    assert rows.fetchone() is None


def test_a_method_a_test_replaces_is_replaced_on_the_real_store_and_put_back(
    broker: InProcBroker,
) -> None:
    """A replacement must be what the broker itself calls, and leave nothing behind once undone. Fails if it
    lands on the view only, or if undoing it pins the view's wrapper on the store."""
    real = broker.on_loop(lambda: broker.state.store)
    where: list[threading.Thread] = []

    def fake(name: str) -> str:
        where.append(threading.current_thread())
        return name

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(broker.state.store, "get_room", fake)
        assert vars(real)["get_room"] is fake
        assert broker.state.store.get_room("#x") == "#x"
        assert where == [broker.thread]
    assert "get_room" not in vars(real)

    saved = broker.state.store.get_room
    broker.state.store.get_room = fake  # type: ignore[method-assign]
    broker.state.store.get_room = saved  # type: ignore[method-assign]
    assert "get_room" not in vars(real)

    # mock.patch.object over a replacement puts that one back, not the class's method; a mock runs on the loop
    broker.state.store.get_room = fake  # type: ignore[method-assign]
    where.clear()
    with mock.patch.object(broker.state.store, "get_room", side_effect=fake) as patched:
        assert broker.state.store.get_room("#x") == "#x"
        broker.state.store.get_room.assert_called_once_with("#x")
        assert vars(real)["get_room"] is patched
    assert vars(real)["get_room"] is fake
    broker.state.store.get_room = functools.partial(fake, "#partial")  # type: ignore[method-assign]
    assert broker.state.store.get_room() == "#partial"
    assert where == [broker.thread] * 2
    del broker.state.store.get_room
    assert "get_room" not in vars(real)

    broker.state.store = broker.state.store  # as a test that took it out and puts it back
    assert broker.on_loop(lambda: broker.app.state.broker.store) is real


def test_a_call_on_the_loop_itself_does_not_wait_for_itself(broker: InProcBroker) -> None:
    """A view taken on the test's thread and used by a function on the loop goes straight through, as does
    ``state.store`` there. Fails by timing out if a call is sent to the loop it is already on."""
    state = broker.state
    store = state.store
    assert statement_threads(broker, lambda: store.get_room("#marker-1275")) == {broker.thread}

    def use() -> Any:
        with state.store.tx():  # on the loop this is the store itself
            return store.get_room("#marker-1275"), store.meta_get("schema_version")

    assert broker.on_loop(use)[0] is None


def test_an_error_comes_back_as_itself_and_work_in_pieces_is_refused(broker: InProcBroker) -> None:
    """What the store raises is what the test gets. A transaction can't be opened from the test's thread:
    its statements would reach the loop one at a time, among the broker's own."""

    class Broken(Exception):
        pass

    error = Broken("boom")

    def broken() -> None:
        raise error

    broker.state.store.ping = broken  # type: ignore[method-assign]
    with pytest.raises(Broken) as raised:
        broker.state.store.ping()
    assert raised.value is error
    with pytest.raises(RuntimeError, match="broker.on_loop"):
        broker.state.store.tx()
    with pytest.raises(RuntimeError, match="broker.on_loop"):
        broker.state.store.step()


def test_a_call_given_up_on_before_its_turn_never_runs(
    broker: InProcBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loop is held, a write waits its turn and its caller gives up. Fails if the write still runs once
    the loop is free: the test was told it did not."""
    monkeypatch.setattr(store_view, "CALL_TIMEOUT_S", 0.0)
    held, free = threading.Event(), threading.Event()

    def hold() -> None:
        held.set()
        free.wait(60)

    store = broker.state.store
    assert broker.loop is not None
    broker.loop.call_soon_threadsafe(hold)
    assert held.wait(60)
    try:
        with pytest.raises(RuntimeError, match="ran no store call"):
            store.meta_set("marker-1275", "late")
    finally:
        free.set()
    # callbacks run in the order they were given, so the write's turn has passed when this one runs
    assert broker.on_loop(lambda: broker.state.store.meta_get("marker-1275")) is None


def test_a_stopped_brokers_store_is_called_right_there(tmp_home: Path) -> None:
    """With no loop to run on, a call runs on the caller's thread, as before, through a view taken while the
    broker ran too. Fails if a view waits for a loop that has ended."""
    b = InProcBroker(tmp_home).start()
    ran: list[threading.Thread] = []

    def fake(name: str) -> None:
        ran.append(threading.current_thread())

    try:
        held = b.state.store
        held.get_room = fake  # type: ignore[method-assign]
        held.get_room("#x")
        assert ran == [b.thread]
    finally:
        b.stop()
    ran.clear()
    held.get_room("#x")
    b.state.store.get_room("#x")
    assert ran == [threading.current_thread()] * 2
