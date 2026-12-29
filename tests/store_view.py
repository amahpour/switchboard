"""A test's view of a running in-process broker's store (DESIGN.md §12, #1275): the store work a test asks
for on its own thread runs on the broker's loop.

A broker uses its store on one thread, its loop, on one connection. A test that called
``broker.state.store.get_room(...)`` on its own thread shared that connection with the loop: two threads
reading one room got ``None`` for a room that was there (#1274). ``InProcBroker.state`` hands a test
``StateView``, whose ``store`` is a ``StoreView`` on any thread but the loop's. The broker keeps the real
store and never sees either."""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import threading
import time
from collections.abc import Callable
from typing import Any

# A ceiling for a loop that is stuck, not a limit on a slow call: a call on the test's own thread had none.
CALL_TIMEOUT_S = 300.0
# What hands back something to be used in pieces, so it can't be run on the loop as one call.
_IN_PIECES = ("step", "tx")


class Loop:
    """One start of a broker: its loop and that loop's thread."""

    def __init__(self, loop: asyncio.AbstractEventLoop, thread: threading.Thread):
        self.loop = loop
        self.thread = thread

    def elsewhere(self) -> bool:
        """Whether the caller is on another thread than a loop that still runs. False on the loop itself (a
        call that waited for its own thread would hang) and once the broker has stopped."""
        return threading.current_thread() is not self.thread and self.thread.is_alive()

    def run(self, fn: Callable[[], Any]) -> Any:
        """``fn()`` on the loop when the caller is elsewhere, else right here. What it raises is raised."""
        if not self.elsewhere():
            return fn()
        done: concurrent.futures.Future[Any] = concurrent.futures.Future()

        def call() -> None:  # a plain callback: no coroutine to leave unawaited if the loop ends first
            if not done.set_running_or_notify_cancel():
                return
            try:
                done.set_result(fn())
            except BaseException as e:
                done.set_exception(e)

        try:
            self.loop.call_soon_threadsafe(call)
        except RuntimeError:  # the loop closed since the check
            return fn()
        deadline = time.monotonic() + CALL_TIMEOUT_S
        try:
            while not concurrent.futures.wait([done], timeout=0.1).done:
                if not self.thread.is_alive() and done.cancel():
                    return fn()  # the broker stopped before the callback's turn
                if time.monotonic() > deadline:
                    raise RuntimeError(f"the broker's loop ran no store call for {CALL_TIMEOUT_S:g} s")
        finally:
            done.cancel()  # given up on (the ceiling, a Ctrl-C) before its turn: it must not run later
        return done.result()


class _Method:
    """One of the store's methods, or a function a test put in its place, as a test's thread gets it."""

    def __init__(self, store: Any, on: Loop, name: str, value: Any):
        self.store = store
        self.on = on
        self.name = name
        self.value = value
        self.own = name in vars(store)  # replaced already, so putting it back sets it again

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self.name in _IN_PIECES and self.on.elsewhere():
            raise RuntimeError(_refusal(self.name))
        result = self.on.run(lambda: self.value(*args, **kwargs))
        if (inspect.isgenerator(result) or hasattr(result, "__enter__")) and self.on.elsewhere():
            raise RuntimeError(_refusal(self.name))
        return result

    def __getattr__(self, name: str) -> Any:  # a mock's ``assert_called_once`` and the rest
        return getattr(self.value, name)


def _refusal(name: str) -> str:
    return (
        f"store.{name}() can't be used from a test's thread while the broker runs: it is used in pieces, and "
        "each would run apart from the broker's own work. Do all of it in one function given to "
        "broker.on_loop (#1275)."
    )


class StoreView:
    """The store, for a test's thread: its methods run on the broker's loop. Everything else is the real
    store's, read and set on it (its clock, its connection, a method a test replaces)."""

    __slots__ = ("_on", "_store")

    def __init__(self, store: Any, on: Loop):
        object.__setattr__(self, "_store", store)
        object.__setattr__(self, "_on", on)

    @property  # type: ignore[misc]
    def __class__(self) -> type:  # isinstance(view, Store) holds, as it did for the store itself
        return type(self._store)

    @property
    def __dict__(self) -> dict[str, Any]:  # type: ignore[override]
        """The store's own: ``mock.patch.object`` looks here for what a test had put on it already, to put
        it back."""
        return vars(self._store)

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._store, name)
        # a method by its own look, or by the class's when a test put a mock or a partial in its place
        # (not just any callable: SQLite's connection is one)
        method = inspect.isroutine(value) or inspect.isroutine(getattr(type(self._store), name, None))
        return _Method(self._store, self._on, name, value) if method else value

    def __setattr__(self, name: str, value: Any) -> None:
        if isinstance(value, _Method):
            if value.store is self._store and value.name == name and not value.own:
                vars(self._store).pop(name, None)  # put back: the class's own method again
                return
            value = value.value
        setattr(self._store, name, value)

    def __delattr__(self, name: str) -> None:
        delattr(self._store, name)


class StateView:
    """The broker's state, for a test's thread: ``store`` is a ``StoreView`` there, and the real store on the
    loop (a function given to ``on_loop`` may hold this view)."""

    def __init__(self, state: Any, on: Loop):
        object.__setattr__(self, "_state", state)
        object.__setattr__(self, "_on", on)
        object.__setattr__(self, "_view", None)

    @property  # type: ignore[misc]
    def __class__(self) -> type:
        return type(self._state)

    @property
    def store(self) -> Any:
        store = self._state.store
        if store is None or not self._on.elsewhere():
            return store
        if self._view is None or self._view._store is not store:
            object.__setattr__(self, "_view", StoreView(store, self._on))
        return self._view

    def __getattr__(self, name: str) -> Any:
        return getattr(self._state, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if type(value) is StoreView:  # ``store = state.store`` and back again
            value = value._store
        setattr(self._state, name, value)

    def __delattr__(self, name: str) -> None:
        delattr(self._state, name)


def parts(store: Any) -> tuple[Any, Loop | None]:
    """The real store behind ``store``, and the loop it is used on when it is a view."""
    if type(store) is StoreView:
        return store._store, store._on
    return store, None
