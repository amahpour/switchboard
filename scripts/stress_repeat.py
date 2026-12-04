"""A pytest plugin that runs each selected test N times in one process (`-p stress_repeat`, #1112).

    PYTHONPATH=scripts pytest -p stress_repeat --stress-runs 28 --stress-first 3 <node ids>

Each test gets a function-scoped parameter, `rK`, so run K of `test_x` is `test_x[r3]` (or
`test_x[case-r3]`), and a failure names its run. Module- and session-scoped fixtures are shared by
the runs, which is why scripts/stress.py also runs a test in fresh processes: the first run in a
new process is where an order bug shows (#1014). The same in-tree plugin instead of a dependency.
Standard library and pytest only.
"""

from __future__ import annotations

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    g = parser.getgroup("stress")
    g.addoption("--stress-runs", type=int, default=0, help="run every selected test this many times")
    g.addoption("--stress-first", type=int, default=1, help="the number of the first run (for the report)")


@pytest.fixture
def stress_run(request: pytest.FixtureRequest) -> int:
    return request.param


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    n = metafunc.config.getoption("--stress-runs")
    if not n:
        return
    first = metafunc.config.getoption("--stress-first")
    metafunc.fixturenames.append("stress_run")
    metafunc.parametrize("stress_run", range(first, first + n), indirect=True, ids=lambda i: f"r{i}")
