"""The loop-stall harness (#1029) runs on both engines and reports what it says it does.

Opt-in twice: ``perf`` (excluded by default, like every timing harness) and ``postgres`` (it needs
``SWITCHBOARD_TEST_POSTGRES_URL``). It checks the harness's shape, not a number: a shared machine need not
match the results in ``tests/perf/RESULTS-1029.md``. Run the full measurement with
``uv run python tests/perf/loop_stall.py`` (its docstring).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import POSTGRES_URL, POSTGRES_URL_ENV, child_env

pytestmark = [pytest.mark.perf, pytest.mark.postgres]

HERE = Path(__file__).resolve().parent


@pytest.mark.skipif(sys.platform != "linux", reason="the broker child is controlled by POSIX signals")
def test_harness_measures_both_engines(tmp_path: Path) -> None:
    """A short run on SQLite and on Postgres (with lone statements as today and in autocommit) gives the
    loop's lag, the agents' latencies and a statement count per operation for each; a broken bypass, a
    child that never starts or a load that never wakes anyone fails here instead of in a long run."""
    if not POSTGRES_URL:
        pytest.skip(f"{POSTGRES_URL_ENV} is not set")
    out = tmp_path / "results.json"
    env = child_env(tmp_path, **{POSTGRES_URL_ENV: POSTGRES_URL})
    env["NO_PROXY"] = "switchboard.localhost,127.0.0.1"
    result = subprocess.run(
        [
            sys.executable,
            str(HERE / "loop_stall.py"),
            "--scenarios",
            "sqlite",
            "pg",
            "pg:ac",
            "--seconds",
            "2",
            "--trials",
            "2",
            "--out",
            str(out),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    scenarios = json.loads(out.read_text())["scenarios"]
    assert set(scenarios) == {"sqlite", "pg", "pg:ac"}
    for name, row in scenarios.items():
        assert row["broker"]["lag"]["n"] > 0, name
        assert 0 < row["broker"]["loop_in_store"] < 1, name
        assert row["latency"]["say"]["n"] > 0 and row["latency"]["wake"]["n"] > 0, name
        assert row["wakes"]["by the person"] > 0, name
        for op in ("agent say (nobody waiting)", "agent read (20 messages)", "person post (nobody waiting)"):
            assert row["counts"][op]["statements"] > 0, (name, op)
    assert "select1_rtt" in scenarios["pg"] and "select1_rtt" not in scenarios["sqlite"]
    # the broker really ran on each engine: the swap of the app's Store took (a broker left on SQLite
    # would measure SQLite twice and call it Postgres)
    assert {name: row["backend"] for name, row in scenarios.items()} == {
        "sqlite": "sqlite",
        "pg": "postgresql",
        "pg:ac": "postgresql",
    }
