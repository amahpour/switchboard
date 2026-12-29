"""Shared fixtures (DESIGN.md §12).

- ``restore_umask`` (autouse): every test starts and ends with the run's umask.
- ``fail_on_unraisable_exception`` (autouse): ``gc.collect(1)`` after every test, so a leaked
  object's ``__del__`` fails the test that leaked it (pyproject.toml's ``filterwarnings`` turns
  the ``PytestUnraisableExceptionWarning`` into an error), not a later test the collector happens
  to run in (#277).
- ``clean_env`` (autouse): strips agent-harness variables from os.environ and
  points HOME at a temp dir, so nothing here can reach the build session's
  Claude inbox or the user's real harness config. It also pins the login name
  ``Config()`` defaults the human to (``TEST_HUMAN``), so every machine sees the same.
- ``child_env()`` builds every child process env from an allowlist (with
  ``LOGNAME=TEST_HUMAN``, for a child broker's default human name).
- ``own_color_env()`` clears ``NO_COLOR``, ``FORCE_COLOR`` and ``CLICOLOR_FORCE`` and
  pins ``TERM`` for the colour tests, so a shell that disables colour does not (#650).
- ``tmp_home``: a short /tmp home with the ``.switchboard-test`` marker, locked by this process
  for its life (``tmp_homes.py``, #922).
- ``pytest_sessionstart``: the controller sweeps the homes a killed run left (``tmp_homes.py``),
  under ``/tmp``, or under ``SWITCHBOARD_TEST_SWEEP_ROOT`` when that is set. The variable is read
  once, when this conftest loads, and moves ``make_tmp_home()``'s homes there too: a test's nested
  run makes, abandons and sweeps homes in a root the test owns, never in the real /tmp.
- ``no_homes_left_behind`` (session, autouse): fails the run, naming them, if any home
  ``make_tmp_home()`` made in this process is still there once every fixture is torn down (#919).
- ``broker``: an in-process broker (uvicorn in a thread, AllowAllHumans, test mode).
- ``web``: an httpx client on http://switchboard.localhost:<port>, signed in.
- ``SubprocBroker``: ``switchboard start --foreground`` in a child process.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

import switchboard.config
from switchboard.config import Config
from switchboard.paths import TEST_MARKER, Paths

# tests/ itself, for a conftest loaded from outside it (test_leaked_homes.py's inner runs).
if str(Path(__file__).parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).parent))
import e2e_groups  # noqa: E402
import tmp_homes  # noqa: E402

_STRIP_PREFIXES = ("CLAUDE", "CODEX_", "CURSOR_", "DEVIN_", "CHISEL_", "AI_AGENT")
_REAL_PATH = os.environ.get("PATH", "/usr/bin:/bin")
_REAL_LANG = os.environ.get("LANG", "en_US.UTF-8")
# A Postgres database for the store's ported areas (#1018, #1024): ``postgresql+psycopg://...``, set by
# CI's postgres-suite job. Unset, the ``store_on`` fixture's Postgres case skips. Read here once, at import.
POSTGRES_URL_ENV = "SWITCHBOARD_TEST_POSTGRES_URL"
POSTGRES_URL = os.environ.get(POSTGRES_URL_ENV, "").strip()
# CI's postgres-suite job sets this, so a missing URL fails the run there instead of skipping every case
POSTGRES_REQUIRED = os.environ.get("SWITCHBOARD_REQUIRE_POSTGRES") == "1"
# The whole suite on Postgres (#1030, tests/pg_suite.py): SWITCHBOARD_TEST_STORE=postgres puts every test
# home's default store in a Postgres schema of its own. Read here once, at import, like the URL.
import pg_suite  # noqa: E402
import store_view  # noqa: E402

if pg_suite.ON:
    pg_suite.start(POSTGRES_URL)
# The human's screen name in every test. Config() defaults it to the login name,
# so tests pin that login name (never the real one: it differs per machine).
TEST_HUMAN = "alice"


def _localhost_names_resolve() -> bool:
    try:
        infos = socket.getaddrinfo("switchboard.localhost", 80, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return any(ai[4][0] == "127.0.0.1" for ai in infos)


def _loopback_for_dot_localhost() -> None:
    """Resolve ``*.localhost`` to 127.0.0.1 in this test process.

    macOS (and Linux with systemd-resolved) already does; plain glibc in a
    container or CI runner sends it to DNS and fails. Browsers and curl map
    ``*.localhost`` to loopback themselves (RFC 6761 §6.3), and the product never
    resolves the name, so only the test clients (httpx, websockets) need this.
    """
    real = socket.getaddrinfo

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        name = host.decode("ascii", "replace") if isinstance(host, bytes) else host
        if isinstance(name, str) and name.lower().rstrip(".").endswith(".localhost"):
            host = "127.0.0.1"
        return real(host, *args, **kwargs)

    socket.getaddrinfo = getaddrinfo


if not _localhost_names_resolve():
    _loopback_for_dot_localhost()


def sanitize_env(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """What ``clean_env`` does, for a fixture of a wider scope (it runs before the autouse one)."""
    for k in list(os.environ):
        if k.startswith(_STRIP_PREFIXES):
            monkeypatch.delenv(k, raising=False)
    fake_home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("SWITCHBOARD_HOME", raising=False)
    # the CLI's colour switches (issue #28): output is plain unless a test asks for colour.
    # TERM stays as the shell left it. The colour tests pin it themselves (own_color_env, #650):
    # pinning it here would colour every test that pretends stdout is a terminal.
    for k in ("NO_COLOR", "FORCE_COLOR", "CLICOLOR_FORCE"):
        monkeypatch.delenv(k, raising=False)
    # `start`'s container settings (issue #34): a broker listens on loopback unless a test says so
    for k in ("SWITCHBOARD_PORT", "SWITCHBOARD_LISTEN", "SWITCHBOARD_PUBLIC_URL"):
        monkeypatch.delenv(k, raising=False)
    # the homes' and the sweep's root, read once at import (TMP_HOME_ROOT): a test's own nested run
    # gets it from its test, never from the shell
    monkeypatch.delenv("SWITCHBOARD_TEST_SWEEP_ROOT", raising=False)
    # the meeting bot's address (#591), how many calls it follows (#607) and the model it transcribes with
    # (#617): a machine that has any set must not give a test a meeting server, or a limit or model the test
    # did not choose
    for k in (
        "SWITCHBOARD_JOINLY_URL",
        "SWITCHBOARD_MEETING_MAX_CALLS",
        "SWITCHBOARD_MEETING_STT_MODEL",
        "SWITCHBOARD_MEETING_TRANSCRIBER",
        # the store's URL (#1024): a machine with one set must not move a test's store, or refuse its start
        "SWITCHBOARD_STORE_URL",
        # read once at import (POSTGRES_URL, pg_suite.ON), so a test's own broker or child never sees them
        POSTGRES_URL_ENV,
        pg_suite.STORE_ENV,
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SWITCHBOARD_TEST", "1")
    # Only switchboard.config's view of the login name: getpass itself stays real.
    monkeypatch.setattr(switchboard.config, "getpass", types.SimpleNamespace(getuser=lambda: TEST_HUMAN))


# Each test phase's report ("setup", "call", "teardown"), kept on the item, so a fixture's
# teardown can tell whether its test failed (tests/e2e saves a trace and a screenshot then).
PHASE_REPORTS = pytest.StashKey[dict[str, pytest.TestReport]]()
# ``--e2e-shard K/N``, read once when pytest starts: this runner's part of the browser tests, or None.
E2E_SHARD = pytest.StashKey["tuple[int, int] | None"]()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--e2e-shard",
        metavar="K/N",
        default=None,
        help="with -m e2e, run the K-th of N parts of the browser tests, whole groups each "
        "(CI's browser jobs; tests/e2e_groups.py)",
    )


def pytest_configure(config: pytest.Config) -> None:
    """A wrong ``--e2e-shard`` stops the run before anything is collected, rather than running some
    other part of the tests or all of them."""
    text = config.getoption("e2e_shard")
    shard = None
    if text is not None:
        if config.getoption("markexpr") != "e2e":
            raise pytest.UsageError("--e2e-shard splits the browser tests: run it with -m e2e")
        try:
            shard = e2e_groups.parse_shard(text)
        except ValueError as e:
            raise pytest.UsageError(str(e)) from None
    config.stash[E2E_SHARD] = shard


def _e2e_parallel(config: pytest.Config) -> bool:
    # Only the exact opt-in expression means every selected test is an e2e test. A broader
    # expression may also select unit tests, which need ordinary test-level load balancing.
    return config.getoption("markexpr") == "e2e" and bool(config.getoption("numprocesses", None))


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard = config.stash.get(E2E_SHARD, None)
    if shard is not None:
        keep_e2e_shard(config, items, *shard)
    if config.getoption("markexpr") != "e2e" or not hasattr(config, "workerinput"):
        return
    # The controller supplies LoadGroupScheduling. A worker parses its own -n auto command
    # and xdist resets --dist to "no" there; enable xdist's group suffix before its collection
    # hook reads the marks. This hook's tryfirst ordering is required for that handoff.
    config.option.loadgroup = True
    for item in items:
        if item.get_closest_marker("e2e") is None:
            continue
        item.add_marker(pytest.mark.xdist_group(e2e_groups.group(item.path.name, item.name)))


def keep_e2e_shard(config: pytest.Config, items: list[pytest.Item], k: int, n: int) -> None:
    """``--e2e-shard K/N``: deselect every browser test outside the groups dealt to runner K. Each worker
    collects the same tests and so deals the same groups; a group is never split (tests/e2e_groups.py)."""
    e2e = [item for item in items if item.get_closest_marker("e2e") is not None]
    mine = e2e_groups.deal(Counter(e2e_groups.group(i.path.name, i.name) for i in e2e), n)[k - 1]
    drop = [item for item in e2e if e2e_groups.group(item.path.name, item.name) not in mine]
    if drop:
        config.hook.pytest_deselected(items=drop)
        gone = {id(item) for item in drop}
        items[:] = [item for item in items if id(item) not in gone]


@pytest.hookimpl(tryfirst=True, optionalhook=True)
def pytest_xdist_make_scheduler(config: pytest.Config, log: Any) -> Any:
    """Share the large e2e module across three worlds; keep small modules together.

    The default unit/integration suite keeps xdist's ordinary test-level load balancing.
    """
    if _e2e_parallel(config):
        from xdist.scheduler.loadgroup import LoadGroupScheduling

        return LoadGroupScheduling(config, log)
    return None


def broker_thread_stacks() -> str:
    """The stack of every live in-process broker thread (``yk-broker``), or "" when there is none."""
    frames = sys._current_frames()
    out = []
    for t in threading.enumerate():
        frame = frames.get(t.ident) if t.ident is not None else None
        if t.name == "yk-broker" and frame is not None:
            out.append(f"thread {t.name} ({t.ident}):\n" + "".join(traceback.format_stack(frame)))
    return "\n".join(out)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Iterator[pytest.TestReport]:
    rep = yield
    # A test that timed out against an in-process broker: what its thread was doing, taken now, before the
    # fixtures' teardown stops it (a stuck broker is otherwise gone from the report).
    if (
        call.when == "call"
        and call.excinfo is not None
        and isinstance(call.excinfo.value, (httpx.TimeoutException, TimeoutError))
        and (stacks := broker_thread_stacks())
    ):
        rep.sections.append(("in-process broker threads at the timeout", stacks))
    item.stash.setdefault(PHASE_REPORTS, {})[rep.when] = rep
    return rep


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    sanitize_env(monkeypatch, tmp_path_factory)
    yield


# The umask this run started with.
_START_UMASK = os.umask(0o022)
os.umask(_START_UMASK)


@pytest.fixture(autouse=True)
def pg_suite_schemas(request: pytest.FixtureRequest) -> Iterator[None]:
    """The whole suite on Postgres (#1030): a test about SQLite's own file is skipped, with its reason, and
    every home's schema no connection still uses is dropped at the end of the test (tests/pg_suite.py)."""
    if not pg_suite.ON:
        yield
        return
    marker = request.node.get_closest_marker("sqlite_only")
    if marker is not None:
        pytest.skip(f"SQLite only: {marker.args[0] if marker.args else marker.kwargs.get('reason', '')}")
    yield
    own = request.node.funcargs.get("tmp_path") if hasattr(request.node, "funcargs") else None
    pg_suite.drop_idle([Path(own).resolve()] if own is not None else [])


def pytest_sessionfinish(session: pytest.Session) -> None:
    if pg_suite.ON:
        pg_suite.finish()


@pytest.fixture(autouse=True)
def restore_umask() -> Iterator[None]:
    """Every test starts with the run's umask and leaves it so. ``cli.main``, the daemon and the
    satellite set 0o077 for their own process; a test that ran one in-process used to leave it
    set for every later test in its worker, so a test that made a directory without a mode
    passed or failed by the order the tests ran in."""
    os.umask(_START_UMASK)
    yield
    os.umask(_START_UMASK)


@pytest.fixture(autouse=True)
def fail_on_unraisable_exception() -> Iterator[None]:
    """Collect garbage after every test (issue #277, found fixing #276).

    An object whose ``__del__`` raises (a leaked asyncio transport, say) reports a
    ``PytestUnraisableExceptionWarning`` the moment the garbage collector reclaims it, not when it
    leaked — and ``filterwarnings`` (pyproject.toml) now turns that warning into a test failure.
    Autouse and undeclared, so this fixture is set up before (and torn down after) every other
    function-scoped fixture a test requests, including ``broker``'s own teardown; the explicit
    collect here, rather than leaving it to whichever later test's allocations next cross the
    collector's threshold, attributes the failure to the test that actually leaked the object.

    ``gc.collect(1)``, not a full ``gc.collect()``: generation 2 holds every long-lived object
    the process has ever promoted (every import's classes and module globals), and a full
    collection re-scans all of it on every single test, measured at ~0.25s/test (about 13
    minutes over this suite) against ~1ms/test for generations 0 and 1 alone. An object this
    test leaked was allocated during it and has not yet survived a collection, so it is still in
    generation 0 (or, if the test's own code already triggered an automatic collection, freshly
    promoted to 1); either is well within what ``gc.collect(1)`` reaches."""
    yield
    gc.collect(1)


def own_color_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The colour tests decide colour. The shell that launched pytest does not (#650).

    ``colors.enabled`` still honours ``NO_COLOR``, ``FORCE_COLOR``, ``CLICOLOR_FORCE`` and
    ``TERM=dumb``. Some agent CLIs export ``NO_COLOR=1``, ``FORCE_COLOR=0`` and ``TERM=dumb``,
    and a test that read that shell saw a terminal as plain. Clearing the three switches and
    pinning ``TERM`` is the same idea as ``child_env``: the test owns its environment.
    """
    for name in ("NO_COLOR", "FORCE_COLOR", "CLICOLOR_FORCE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm")


def child_env(home: str | os.PathLike | None = None, **extra: str) -> dict[str, str]:
    """Allowlisted env for child processes: PATH, HOME (temp), LANG, TMPDIR, SWITCHBOARD_TEST=1,
    and LOGNAME=TEST_HUMAN (getpass reads it first, so a child broker's human is TEST_HUMAN)."""
    env = {
        "PATH": _REAL_PATH,
        "HOME": str(home) if home else os.environ.get("HOME", "/tmp"),
        "LANG": _REAL_LANG,
        "TMPDIR": tempfile.gettempdir(),
        "SWITCHBOARD_TEST": "1",
        "LOGNAME": TEST_HUMAN,
    }
    # Under ``pytest --cov`` only: coverage's own subprocess setting ([tool.coverage.run]
    # patch), so the Python children (broker, ``switchboard mcp``, CLI runs) are measured too.
    if "COVERAGE_PROCESS_CONFIG" in os.environ:
        env["COVERAGE_PROCESS_CONFIG"] = os.environ["COVERAGE_PROCESS_CONFIG"]
    env.update(extra)
    # the whole suite on Postgres (#1030): a child given a home gets that home's store by the product's own
    # setting, as a deployment would set it
    if pg_suite.ON and env.get("SWITCHBOARD_HOME") and "SWITCHBOARD_STORE_URL" not in extra:
        env["SWITCHBOARD_STORE_URL"] = pg_suite.url_for(Paths.from_home(Path(env["SWITCHBOARD_HOME"])).db)
    return env


def node_for_tests() -> tuple[str | None, pytest.MarkDecorator]:
    """The ``node`` binary for the web UI's node tests (tests/unit/test_web_app_behavior.py,
    test_web_markdown.py) and the ``pytestmark`` for their modules.

    Without node those tests are skipped, so a machine without it still runs the rest. CI sets
    ``SWITCHBOARD_REQUIRE_NODE=1`` (and installs node): there a missing node fails the
    collection instead, so the tests can never be skipped by accident."""
    node = shutil.which("node")
    if node is None and os.environ.get("SWITCHBOARD_REQUIRE_NODE") == "1":
        pytest.fail(
            "node is not on PATH, and SWITCHBOARD_REQUIRE_NODE=1 says the web UI's node tests "
            "must run: install node (22 in CI) or unset the variable",
            pytrace=False,
        )
    return node, pytest.mark.skipif(
        node is None, reason="node is not installed (SWITCHBOARD_REQUIRE_NODE=1 makes this an error)"
    )


# Where make_tmp_home() makes homes and the session-start sweep looks: /tmp, or a nested run's own
# root (SWITCHBOARD_TEST_SWEEP_ROOT, read here once; clean_env unsets it for each test afterwards).
TMP_HOME_ROOT = Path(os.environ.get("SWITCHBOARD_TEST_SWEEP_ROOT") or tmp_homes.TMP_HOME_ROOT)
TMP_HOME_PREFIX = tmp_homes.TMP_HOME_PREFIX
assert tmp_homes.TEST_MARKER == TEST_MARKER
# The broker's home locks, which the sweep takes too (tmp_homes.py imports nothing of src).
assert Paths(Path("/h")).lockfile == Path("/h", *tmp_homes.BROKER_LOCK)
assert Paths(Path("/h")).out_log == Path("/h", *tmp_homes.BROKER_OUT)

# Every home make_tmp_home() made in this process (an xdist worker is a process of its own), for
# no_homes_left_behind: only these are ever counted, so a home another run made never is (#919). Each
# keeps the test that was running when it was made (pytest's PYTEST_CURRENT_TEST), so a leak names it.
MADE_HOMES: dict[Path, str] = {}


def make_tmp_home() -> Path:
    # Locked (LOCK_SH) before the marker exists, and held until the home is removed, so the
    # session-start sweep never takes a home that is in use or being made (tmp_homes.py, #922).
    d = tmp_homes.make_locked_home(TMP_HOME_ROOT)
    MADE_HOMES[d] = os.environ.get("PYTEST_CURRENT_TEST", "outside a test").rsplit(" (", 1)[0]
    return d


def homes_left_behind(made: dict[Path, str]) -> dict[Path, str]:
    """The homes of ``made`` that are still there, each with the test that made it (#919). A symlink
    or file in a home's place counts too: something the test made is still in /tmp."""
    return {d: test for d, test in made.items() if os.path.lexists(d)}


@pytest.fixture(scope="session", autouse=True)
def no_homes_left_behind() -> Iterator[None]:
    """Fail the run if a test or fixture left a home it made in /tmp (#919).

    Session-scoped and autouse in the root conftest, so it is set up before every other fixture and
    torn down after all of them, module- and session-scoped worlds included: a home still present
    then is one nothing will remove. An error in this teardown fails the run, under xdist too, and
    names each home. Only this process's homes are checked (``MADE_HOMES``)."""
    yield
    tmp_homes.release_removed_homes()
    left = homes_left_behind(MADE_HOMES)
    if left:
        names = "\n  ".join(f"{d}  made by {test}" for d, test in left.items())
        pytest.fail(
            f"{len(left)} temp home(s) made by make_tmp_home() were not removed by the test or "
            f"fixture that made them (#919):\n  {names}",
            pytrace=False,
        )


@pytest.fixture
def tmp_home() -> Iterator[Path]:
    d = make_tmp_home()
    try:
        yield d
    finally:
        # in place, the marker and the lock file last: a removal stopped part way leaves a home the
        # leak check names and the next sweep removes (#922)
        tmp_homes.remove_home(d)


def pytest_sessionstart(session: pytest.Session) -> None:
    """Sweep the /tmp homes a killed run left and nobody uses, once a run, in the xdist controller
    (or the only process); nothing it raises reaches the run (tmp_homes.py, #922)."""
    try:
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    except Exception:
        reporter = None
    write = reporter.write_line if reporter is not None else (lambda line: print(line, file=sys.stderr))
    tmp_homes.sweep_at_session_start(not hasattr(session.config, "workerinput"), write, TMP_HOME_ROOT)


class FakeClock:
    def __init__(self, t: float = 1_790_000_000.0):
        self.t = t

    def now(self) -> float:
        return self.t

    def advance(self, s: float) -> float:
        self.t += s
        return self.t


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@contextmanager
def _postgres_schema() -> Iterator[Any]:
    """An engine on a Postgres schema of its own, dropped afterwards, so tests under ``-n auto`` never
    share rows: empty, for the schema's revisions to fill (``schema_revisions``, §4.2)."""
    import uuid

    import sqlalchemy as sa

    from switchboard import store_engine

    schema = f"sb_test_{uuid.uuid4().hex[:16]}"
    store_url = store_engine.resolve(POSTGRES_URL, "unused.db")
    admin = store_engine.postgres_engine(store_url)
    with admin.begin() as c:
        c.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
    engine = store_engine.postgres_engine(store_url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as c:
            c.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _postgres_store(clock: FakeClock) -> Iterator[Any]:
    """A store on Postgres in a schema of its own, made by the schema's revisions from the baseline."""
    from switchboard import schema_revisions, store_engine
    from switchboard.store import Store

    with _postgres_schema() as engine:
        schema_revisions.upgrade_postgres(engine)
        sql = store_engine.PostgresStatements(engine)
        try:
            yield Store.on_postgres(sql, clock)
        finally:
            sql.close()


def _need_postgres() -> None:
    if not POSTGRES_URL:
        if POSTGRES_REQUIRED:
            pytest.fail(f"SWITCHBOARD_REQUIRE_POSTGRES=1 and {POSTGRES_URL_ENV} is not set")
        pytest.skip(f"{POSTGRES_URL_ENV} is not set")


@pytest.fixture
def postgres_engine() -> Iterator[Any]:
    """An engine on an empty Postgres schema of its own, for a test marked ``postgres`` that needs the
    database itself (the schema's revisions, #1025); skipped unless ``SWITCHBOARD_TEST_POSTGRES_URL`` is
    set."""
    _need_postgres()
    with _postgres_schema() as engine:
        yield engine


@pytest.fixture
def postgres_store_url() -> Iterator[str]:
    """A store URL a broker can be given (``store_url``, §4.4): the test database with a schema of its own,
    empty, so the broker's own start brings it to head. Skipped unless ``SWITCHBOARD_TEST_POSTGRES_URL`` is
    set; the schema is dropped afterwards."""
    import uuid
    from urllib.parse import quote

    import sqlalchemy as sa

    from switchboard import store_engine

    _need_postgres()
    schema = f"sb_url_{uuid.uuid4().hex[:16]}"
    admin = store_engine.postgres_engine(store_engine.resolve(POSTGRES_URL, "unused.db"))
    with admin.begin() as c:
        c.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
    base = store_engine.resolve(POSTGRES_URL, "unused.db").url
    sep = "&" if "?" in base else "?"
    try:
        yield f"{base}{sep}options={quote(f'-csearch_path={schema}', safe='')}"
    finally:
        with admin.begin() as c:
            c.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.fixture(params=["sqlite", "postgres"])
def store_on(request: pytest.FixtureRequest, tmp_home: Path, clock: FakeClock) -> Iterator[Any]:
    """A ``Store`` on each engine, for a test marked ``postgres`` (an area of the store ported to
    Postgres, #1018): SQLite in a temp home, as every other test has it, and Postgres when
    ``SWITCHBOARD_TEST_POSTGRES_URL`` is set (skipped otherwise)."""
    if request.param == "sqlite":
        from switchboard import db
        from switchboard.store import Store

        con = db.open_db(tmp_home / "switchboard.db")
        try:
            yield Store(con, clock)
        finally:
            con.close()
        return
    _need_postgres()
    yield from _postgres_store(clock)


@pytest.fixture
def cfg_fast() -> Config:
    return Config(human_name=TEST_HUMAN).with_delivery(quiet_s=0.0, max_hold_s=0.0)


# --------------------------------------------------------------- in-process
class InProcBroker:
    """The real app on a real TCP port and UDS, in a background thread."""

    def __init__(
        self,
        home: Path,
        cfg: Config | None = None,
        *,
        policy: Any = None,
        test_mode: bool = True,
        clock: Any = None,
        web_origin: Any = None,
        app_kw: dict[str, Any] | None = None,
    ):
        from switchboard.broker.peer import AllowAllHumans
        from switchboard.paths import Paths

        self.home = Path(home)
        self.paths = Paths.from_home(home)
        self.cfg = cfg or Config(human_name=TEST_HUMAN)
        self.policy = policy if policy is not None else AllowAllHumans()
        self.test_mode = test_mode
        self.clock = clock
        # a broker.auth.WebOrigin: a public URL (DESIGN.md §30); or a callable of the bound port,
        # for a public URL that must name it (http://sb.localhost:<port>, the e2e passkey tests)
        self.web_origin = web_origin
        self.app_kw = dict(app_kw or {})  # what a host gives create_app besides (``host``, ``hosted_calls``)
        self.port = 0
        self.app: Any = None
        self.server: Any = None
        self.thread: threading.Thread | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.error: BaseException | None = None
        self._state_view: tuple[Any, Any] | None = None  # this start's state, and a test's view of it

    # How long start() waits for the lifespan: it returns the moment the server is up, so this is a ceiling
    # for a loaded runner, not a wait. It was 10 s, and a CI run (#832) timed out on five slow starts.
    START_TIMEOUT_S = 60.0

    def start(self) -> "InProcBroker":
        import uvicorn

        from switchboard.broker import oidc
        from switchboard.broker.app import RESET_OWNER_ENV, create_app
        from switchboard.broker.daemon import loopback_listener
        from switchboard.broker.restarts import BrokerServer

        tcp = loopback_listener(self.port)  # the broker's own socket; a restart keeps its port (and Origin)
        self.port = tcp.getsockname()[1]
        self.tcp = tcp
        origin = self.web_origin(self.port) if callable(self.web_origin) else self.web_origin
        # the daemon's part (#1019): it reads the environment and hands what it read to the app
        oidc_config = None
        if origin is not None and origin.public:
            with contextlib.suppress(ValueError):
                oidc_config = oidc.from_env()
        self.app = create_app(
            self.paths,
            self.cfg,
            self.policy,
            self.test_mode,
            port=self.port,
            clock=self.clock,
            web_origin=origin,
            reset_owner=os.environ.get(RESET_OWNER_ENV) or None,
            oidc_config=oidc_config,
            **self.app_kw,
        )
        self.server = BrokerServer(
            uvicorn.Config(
                self.app,
                access_log=False,
                log_level="warning",
                log_config=None,
                lifespan="on",
                ws_ping_interval=None,
            ),
            self.app.state.broker,
        )
        self.app.state.broker.shutdown_cb = lambda: setattr(self.server, "should_exit", True)

        def run() -> None:
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            try:
                self.loop.run_until_complete(self.server.serve(sockets=[tcp]))
            except BaseException as e:  # pragma: no cover
                self.error = e
            finally:
                # sse_starlette starts a loop-level shutdown watcher for MCP responses.
                # Uvicorn does not own that task, so finish it before closing this test loop.
                pending = asyncio.all_tasks(self.loop)
                for task in pending:
                    task.cancel()
                if pending:
                    self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                self.loop.close()

        self.thread = threading.Thread(target=run, name="yk-broker", daemon=True)
        self.thread.start()
        deadline = time.monotonic() + self.START_TIMEOUT_S
        while not self.server.started:
            if not self.thread.is_alive():
                raise RuntimeError(f"in-process broker failed to start: {self.error!r}")
            if time.monotonic() > deadline:
                # Still starting, not dead. Stop it and wait for the thread before saying so: the caller's
                # cleanup removes the home, and a start that went on under a removed home failed with a
                # FileNotFoundError that hid the real cause, a start too slow for its deadline (CI, #832).
                self.server.should_exit = True
                self.thread.join(max(self.START_TIMEOUT_S, 10.0))
                raise RuntimeError(
                    f"in-process broker did not start within {self.START_TIMEOUT_S:g} s: {self.error!r}"
                )
            time.sleep(0.01)
        return self

    # How long stop() waits for the broker thread: like START_TIMEOUT_S, a ceiling for a loaded runner, not a
    # wait, since the join returns the moment the thread ends. The server's own stop may take DRAIN_S, GRACE_S
    # and a cancelled request's cleanup (broker/restarts.py, lifecycle.py). This was 10 s, and a stop that ran
    # past it went on as if the broker had gone, so restart() could start a second broker on the same home and
    # port while the first was still closing.
    STOP_TIMEOUT_S = 60.0

    def stop(self) -> None:
        if self.server is not None:
            self.server.should_exit = True
        if self.thread is not None:
            self.thread.join(self.STOP_TIMEOUT_S)
            if self.thread.is_alive():
                # its socket is still its own: closing it under a running loop breaks that loop's shutdown
                raise RuntimeError(f"in-process broker did not stop within {self.STOP_TIMEOUT_S:g} s")
        try:
            self.tcp.close()
        except Exception:
            pass

    def restart(self) -> "InProcBroker":
        self.stop()  # raises, rather than start a second broker beside one that is still closing
        return self.start()

    @property
    def state(self) -> Any:
        """The broker's state. On a test's thread its ``store`` runs what it is asked on the broker's loop,
        where the one connection is used (``store_view.py``, #1275)."""
        state = self.app.state.broker
        if self.thread is None or self.loop is None or threading.current_thread() is self.thread:
            return state
        if self._state_view is None or self._state_view[0] is not state:
            self._state_view = (state, store_view.StateView(state, store_view.Loop(self.loop, self.thread)))
        return self._state_view[1]

    @property
    def base(self) -> str:
        return f"http://switchboard.localhost:{self.port}"

    @property
    def origin(self) -> str:
        return self.base

    def call(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0
    ) -> dict[str, Any]:
        from switchboard.mcp.client import call_sync

        return call_sync(self.paths.sock, method, params or {}, timeout)

    def on_loop(self, fn: Any, *args: Any, timeout: float = 10) -> Any:
        """Run a plain callable on the broker's event loop thread and return its result. ``timeout`` is how
        long to wait for it: a test that plants a great deal of data on the loop gives itself more."""
        assert self.loop is not None

        async def wrapper() -> Any:
            return fn(*args)

        return asyncio.run_coroutine_threadsafe(wrapper(), self.loop).result(timeout)

    def login_url(self) -> str:
        return self.call("human.login_link")["url"]

    def web_client(self) -> httpx.Client:
        # An idle connection is dropped after 1 s, well before uvicorn closes it (5 s,
        # timeout_keep_alive): reusing one the server was closing at that moment got
        # "Connection reset by peer" on a POST, which httpx doesn't retry (seen on a slow runner).
        c = httpx.Client(
            base_url=self.base,
            timeout=10.0,
            follow_redirects=False,
            limits=httpx.Limits(keepalive_expiry=1.0),
        )
        r = c.get(self.login_url().removeprefix(self.base))
        assert r.status_code == 303, r.text
        return c

    def write_headers(self) -> dict[str, str]:
        return {"Origin": self.origin, "X-Switchboard": "1", "Content-Type": "application/json"}


@pytest.fixture
def broker(tmp_home: Path) -> Iterator[InProcBroker]:
    b = InProcBroker(tmp_home).start()
    try:
        yield b
    finally:
        b.stop()


@pytest.fixture
def web(broker: InProcBroker) -> Iterator[httpx.Client]:
    c = broker.web_client()
    try:
        yield c
    finally:
        c.close()


def cookie_of(client: httpx.Client) -> str:
    for c in client.cookies.jar:
        if c.name == "switchboard_session":
            return c.value
    raise AssertionError("no switchboard_session cookie")


def ws_connect(
    broker: InProcBroker, cookie: str | None, *, origin: str | None = "default", host: str | None = None
) -> Any:
    """Open the UI WebSocket.

    ``host`` replaces switchboard.localhost:<port> in the URL (and Host header).
    """
    from websockets.sync.client import connect

    headers = {}
    if cookie is not None:
        headers["Cookie"] = f"switchboard_session={cookie}"
    o = broker.origin if origin == "default" else origin
    return connect(
        f"ws://{host or f'switchboard.localhost:{broker.port}'}/ws",
        origin=o,
        additional_headers=headers,
        open_timeout=5,
        close_timeout=2,
        legacy=True,  # connect now; tests close explicitly
    )


# --------------------------------------------------------------- subprocess
class SubprocBroker:
    """``python -m switchboard start --foreground --test-mode`` in a child process."""

    # How long start() waits for the socket to answer. It returns the moment ping succeeds, so this is a
    # ceiling for a loaded machine, not a wait. It was 15 s, and a loaded suite (#857) gave up while the
    # child was still starting: once after the ready line, and once before that line was printed. The ready
    # line is printed before the lifespan creates the socket, so the line is not the event. The in-process
    # fixture's ceiling is the same 60 s (#832).
    START_TIMEOUT_S = 60.0

    def __init__(self, home: Path, *, trust: bool = True, test_mode: bool = True, args: Sequence[str] = ()):
        from switchboard.paths import Paths

        self.home = Path(home)
        self.paths = Paths.from_home(home)
        self.trust = trust
        self.test_mode = test_mode
        self.args = list(args)  # more `start` flags (--public-url, --log-stdout: issue #34)
        self.proc: subprocess.Popen[bytes] | None = None
        self.port = 0
        self.pid = 0
        self.env = child_env()
        if (
            pg_suite.ON
        ):  # the whole suite on Postgres (#1030): this home's schema, by the product's own setting
            self.env["SWITCHBOARD_STORE_URL"] = pg_suite.url_for(self.paths.db)

    def start(self) -> "SubprocBroker":
        from switchboard.mcp.client import ping

        cmd = [
            sys.executable,
            "-m",
            "switchboard",
            "start",
            "--foreground",
            "--home",
            str(self.home),
            "--port",
            "0",
            *self.args,
        ]
        if self.test_mode:
            cmd.append("--test-mode")
            if self.trust:
                cmd.append("--test-trust-uds")
        self.out = open(self.home / "subproc.out", "ab")
        # The broker holds the home's lock too, so a broker that outlives pytest keeps its home (#922).
        self.proc = subprocess.Popen(
            cmd,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=self.out,
            stderr=self.out,
            pass_fds=tmp_homes.lock_fds_for(self.home),
        )
        deadline = time.monotonic() + self.START_TIMEOUT_S
        while time.monotonic() < deadline:
            info = ping(self.paths.sock, timeout=1.0)
            if info:
                self.port = info["port"]
                self.pid = info["pid"]
                return self
            if self.proc.poll() is not None:
                break
            time.sleep(0.05)
        # A child that dies at once is not the loaded-machine timeout #857 raised the ceiling for.
        # Reading the exit before kill() keeps a signalled stop from looking like that crash.
        code = self.proc.poll()
        self.kill()
        output = (self.home / "subproc.out").read_text()
        if code is not None:
            raise RuntimeError(f"subprocess broker exited {code} before the socket answered: {output}")
        raise RuntimeError(f"subprocess broker did not start within {self.START_TIMEOUT_S:g} s: {output}")

    def log_tail(self, lines: int = 40) -> str:
        """The last lines of the broker's own log, for a failure message (what a stop that gave up did)."""
        try:
            text = self.paths.log.read_text(errors="replace")
        except OSError as e:
            return f"(no broker log: {e.__class__.__name__})"
        return "broker.log, last lines:\n" + "\n".join(text.splitlines()[-lines:])

    def cli(
        self, *args: str, input: str | None = None, timeout: float = 20.0, under: Sequence[str] = ()
    ) -> subprocess.CompletedProcess[str]:
        # A new session: the child never has a controlling terminal, so TTY-gated
        # verbs (``login``) behave the same in a real terminal, under CI and under an agent.
        return subprocess.run(
            [*under, sys.executable, "-m", "switchboard", "--home", str(self.home), *args],
            env=self.env,
            input=input,
            stdin=None if input is not None else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            start_new_session=True,
            pass_fds=tmp_homes.lock_fds_for(self.home),  # held until a daemonized broker answers (#922)
        )

    def cli_popen(self, *args: str) -> subprocess.Popen[str]:
        # SIGINT back to the default, so Ctrl-C (SIGINT) works in the child even
        # when pytest runs as a background job that ignores it.
        return subprocess.Popen(
            [sys.executable, "-m", "switchboard", "--home", str(self.home), *args],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=_default_sigint,
            pass_fds=tmp_homes.lock_fds_for(self.home),
        )

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(5)
        try:
            self.out.close()
        except Exception:
            pass

    @property
    def base(self) -> str:
        return f"http://switchboard.localhost:{self.port}"


@pytest.fixture
def subproc_broker(tmp_home: Path) -> Iterator[SubprocBroker]:
    b = SubprocBroker(tmp_home).start()
    try:
        yield b
    finally:
        b.kill()


def stand_in_agent(directory: Path) -> list[str]:
    """An argv prefix that runs a command as the child of a stand-in agent harness, so the production
    peer check finds an agent in that command's ancestry whoever started pytest.

    An agent-started pytest may be orphaned and lose the agent from its own ancestry (#437, #458).
    Putting the agent in the command's own chain doesn't change with the runner. The stand-in is
    a script named ``claude`` that runs its arguments as a child, so its argv
    (``/bin/sh <directory>/claude <command>``) matches the harness patterns in ``broker/peer.py``."""
    exe = directory / "claude"
    exe.write_text('#!/bin/sh\n"$@"\n')
    exe.chmod(0o755)
    return [str(exe)]


def _default_sigint() -> None:  # pragma: no cover - runs in the child
    signal.signal(signal.SIGINT, signal.SIG_DFL)
