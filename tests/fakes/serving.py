"""How a test's own HTTP server is served on a thread, so that stopping it returns at once.

`socketserver.BaseServer.serve_forever` looks for `shutdown()` once per `poll_interval`, 0.5 s unless told
otherwise, and `shutdown()` blocks until it does. Every test that stopped one of these servers waited up to
half a second in its teardown: about 300 tests, two minutes of a serial suite run (#1118). With a short
poll a stop returns in a few milliseconds; the select it wakes from costs nothing while the server is idle.
`tests/unit/test_test_servers.py` holds every `serve_forever` under `tests/` to it.
"""

from __future__ import annotations

STOP_POLL_S = 0.02
