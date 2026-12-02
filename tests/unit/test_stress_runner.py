"""The stress runner (scripts/stress.py, #1112; DESIGN.md §4.4): budget, shuffle and summary.

Each test names the bug it catches. The last one runs the runner for real on a test that fails in one run.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import stress  # noqa: E402


def test_the_budget_never_goes_under_ten_runs_and_a_cheap_selection_gets_all_thirty() -> None:
    """A big selection is cut to fewer runs but never below the floor; a small one keeps all 30."""
    assert stress.plan_runs(30, 10, left_s=1200, fixed_s=10, per_run_s=5) == 30
    assert stress.plan_runs(30, 10, left_s=1200, fixed_s=10, per_run_s=60) == 20
    assert stress.plan_runs(30, 10, left_s=1200, fixed_s=10, per_run_s=10_000) == 10
    assert stress.plan_runs(30, 10, left_s=-5, fixed_s=500, per_run_s=1) == 10


def test_the_runs_are_split_between_the_stores_with_none_lost() -> None:
    assert stress.split_runs(30, ["sqlite", "postgres"]) == {"sqlite": 15, "postgres": 15}
    assert stress.split_runs(11, ["sqlite", "postgres"]) == {"sqlite": 6, "postgres": 5}
    assert stress.split_runs(10, ["sqlite"]) == {"sqlite": 10}


def test_the_shuffle_is_the_seeds_and_changes_each_run_and_drops_nothing() -> None:
    """A failure is repeated from its seed: the same seed and run give the same order."""
    nodes = [f"t{i}" for i in range(20)]
    assert stress.shuffled(nodes, 7, 3) == stress.shuffled(nodes, 7, 3)
    assert stress.shuffled(nodes, 7, 3) != stress.shuffled(nodes, 7, 4)
    assert sorted(stress.shuffled(nodes, 7, 3)) == sorted(nodes)


def test_a_repeated_case_names_its_run() -> None:
    assert stress.run_of("tests.unit.test_x::test_a[r12]") == 12
    assert stress.run_of("tests.unit.test_x::test_a[case-r3]") == 3
    assert stress.run_of("tests.unit.test_x::test_a") is None
    assert stress.run_of("tests.unit.test_x::test_a[r3-case]") is None


def test_the_summary_names_the_test_the_run_the_store_and_the_seed() -> None:
    rep = stress.Report(4242, "origin/main", "all", "1/1", ["tests/unit/test_x.py::test_a"], [], runs=30)
    rep.failures.append(
        stress.Failure(
            "tests.unit.test_x::test_a[r7]",
            "alone",
            "postgres",
            "7",
            4242,
            "python scripts/stress.py --seed 4242",
        )
    )
    text = stress.summary(rep)
    assert "FAILED" in text
    assert "test_a[r7]" in text and "postgres" in text and "| 7 |" in text and "4242" in text
    assert "python scripts/stress.py --seed 4242" in text


def test_the_summary_says_when_the_runs_were_cut_and_that_no_test_was_dropped() -> None:
    rep = stress.Report(
        1, "origin/main", "all", "1/1", ["a::t"], [], runs=12, notes=["Runs cut from 30 to 12"]
    )
    assert "Runs cut from 30 to 12" in stress.summary(rep)


def test_with_nothing_selected_the_runner_passes_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No test added or changed: pass, with nothing run (the job must not cost a pull request a minute)."""
    monkeypatch.setattr(
        stress.stress_select, "selection_from_git", lambda base: stress.stress_select.Selection()
    )
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "s.md"))
    t = time.monotonic()
    assert stress.main(["--base", "HEAD"]) == 0
    assert time.monotonic() - t < 5
    assert "nothing was stressed" in capsys.readouterr().out
    assert "nothing was stressed" in (tmp_path / "s.md").read_text()


def test_a_base_the_runner_cannot_read_fails_it(tmp_path: Path) -> None:
    """A selection that can't be made must fail the job, not pass it."""
    r = subprocess.run(
        [sys.executable, "scripts/stress.py", "--base", "no-such-ref"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert r.returncode == 2
    assert "can't tell which tests changed" in r.stderr


def test_the_runner_fails_a_test_that_fails_in_one_run_and_names_it(tmp_path: Path) -> None:
    """A test that passes except in one run fails the stress run, which names the test, the run and the seed.

    The counter file stands for a race: each run of the test counts, and the fifth one loses it. Runs go
    in this order: the timing run, the first run together, a fresh run, then the repeats in one process,
    where the fifth is run 4 of the test's own.
    """
    count = tmp_path / "count"
    (tmp_path / "test_race.py").write_text(
        "from pathlib import Path\n\n\ndef test_the_fifth_call_loses():\n"
        f"    p = Path({str(count)!r})\n    n = int(p.read_text() or 0) + 1 if p.exists() else 1\n"
        "    p.write_text(str(n))\n    assert n != 5\n"
    )
    r = subprocess.run(
        [
            sys.executable,
            "scripts/stress.py",
            "--only",
            f"{tmp_path}/test_race.py::test_the_fifth_call_loses",
            "--runs",
            "10",
            "--seed",
            "99",
            "--no-load",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAILED" in r.stdout
    assert "test_the_fifth_call_loses[r4]" in r.stdout
    assert "99" in r.stdout
