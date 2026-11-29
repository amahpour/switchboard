"""Signal ownership during graceful restart (DESIGN.md §15, §49), and the bounds of a stop (§3.2)."""

from __future__ import annotations

import signal
from pathlib import Path

import uvicorn
from sse_starlette.sse import AppStatus

from switchboard.broker import daemon, restarts
from switchboard.broker.app import create_app
from switchboard.broker.restarts import BrokerServer
from switchboard.config import Config
from switchboard.meeting import bridge
from switchboard.paths import Paths


def test_sigterm_leaves_sse_open_until_the_broker_can_answer(tmp_home: Path) -> None:
    """The SSE library must not cancel open POST streams before BrokerServer releases their sinks."""
    app = create_app(Paths.from_home(tmp_home), Config())
    server = BrokerServer(uvicorn.Config(app), app.state.broker)
    original_exit = AppStatus.should_exit
    automatic = AppStatus.enable_automatic_graceful_drain
    try:
        AppStatus.should_exit = False
        AppStatus.enable_automatic_graceful_drain_mode()
        with server.capture_signals():
            try:
                server.handle_exit(signal.SIGTERM, None)
                assert server.should_exit
                assert not AppStatus.should_exit, "SSE streams closed before the broker drained its waits"
            finally:
                # Uvicorn normally replays this signal after cleanup; this unit test sends none.
                server._captured_signals.clear()
        assert AppStatus.enable_automatic_graceful_drain
    finally:
        AppStatus.should_exit = original_exit
        AppStatus.enable_automatic_graceful_drain = automatic


def test_a_stop_gives_uvicorn_a_limit_that_fits_under_switchboard_stop(tmp_home: Path) -> None:
    """After the drain, uvicorn waits for its connections to close, and one whose client stopped reading
    never does, so BrokerServer gives that wait a limit (#1036). The drain and the limit together stay under
    the 10 s `switchboard stop` waits for the broker to go. Fails if the limit is dropped, or the two grow
    past that wait."""
    app = create_app(Paths.from_home(tmp_home), Config())
    server = BrokerServer(uvicorn.Config(app), app.state.broker)
    assert server.config.timeout_graceful_shutdown == restarts.GRACE_S
    assert restarts.DRAIN_S + restarts.GRACE_S < daemon.STOP_WAIT_S


def test_a_call_the_stop_cancels_can_still_leave_inside_the_stops_wait() -> None:
    """A call the stop cancels still tries to stop a share, leave and close its client, each wait cut to
    CANCELLED_WAIT_S, and the stop waits up to CANCEL_JOIN_S for it: longer than the three together, so a
    call whose joinly and MCP library do answer still leaves the meeting (#1036). The store does not rest on
    this: the stop writes the call's end itself first (test_app_lifecycle.py). Fails if the cuts outgrow
    the wait."""
    assert 3 * bridge.CANCELLED_WAIT_S < bridge.CANCEL_JOIN_S
