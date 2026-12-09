"""The stress runner (scripts/stress.py, #1112; DESIGN.md §4.4): budget, shuffle and summary.

Each test names the bug it catches. The last one runs the runner for real on a test that fails in one run.
"""

from __future__ import annotations

import shutil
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
    assert stress.plan_runs(30, 10, left_s=1200, per_run_s=5) == 30
    assert stress.plan_runs(30, 10, left_s=1200, per_run_s=60) == 21
    assert stress.plan_runs(30, 10, left_s=1200, per_run_s=10_000) == 10
    assert stress.plan_runs(30, 10, left_s=-5, per_run_s=1) == 10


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


def test_every_alone_run_is_a_fresh_process_and_none_repeats_in_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1115's run: runs repeated in one process shared a module's broker and met their own rooms (409).
    So a test with 5 runs is 5 pytest processes, one run each, and nothing asks for a repeat."""
    node = "tests/unit/test_x.py::test_a"
    runner = _runner([node])
    calls: list[tuple[str, list[str], list[str]]] = []

    def fake(label: str, nodes: list[str], store: str, extra: list[str], browser: bool) -> stress.Stage:
        calls.append((label, nodes, extra))
        return stress.Stage(0, 1.0, [], "")

    monkeypatch.setattr(runner, "stage", fake)
    try:
        assert runner.alone(node, "sqlite", 3, 5) == 5.0
    finally:
        shutil.rmtree(runner.tmp, ignore_errors=True)
    assert [c[0] for c in calls] == [f"alone {node} run {r}" for r in range(3, 8)]
    assert all(c[1] == [node] and c[2] == [] for c in calls)


def test_the_summary_names_the_test_the_run_the_store_and_the_seed() -> None:
    rep = stress.Report(4242, "origin/main", "all", "1/1", ["tests/unit/test_x.py::test_a"], [], runs=30)
    rep.failures.append(
        stress.Failure(
            "tests.unit.test_x::test_a",
            "alone",
            "postgres",
            "7",
            4242,
            "python scripts/stress.py --seed 4242",
        )
    )
    text = stress.summary(rep)
    assert "FAILED" in text
    assert "test_a" in text and "postgres" in text and "| 7 |" in text and "4242" in text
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

    The counter file stands for a race: each run of the test counts, and the fourth one loses it. It runs
    the runner's own `alone`, four runs each in a fresh process. A whole `go()`
    takes 9 s at the floor of 10 runs (#1114 F8); `main`'s exit code is checked below, with no process.
    """
    count = tmp_path / "count"
    (tmp_path / "test_race.py").write_text(
        "from pathlib import Path\n\n\ndef test_the_fourth_call_loses():\n"
        f"    p = Path({str(count)!r})\n    n = int(p.read_text() or 0) + 1 if p.exists() else 1\n"
        "    p.write_text(str(n))\n    assert n != 4\n"
    )
    node = f"{tmp_path}/test_race.py::test_the_fourth_call_loses"
    runner = _runner([node], "--seed", "99")
    try:
        runner.alone(node, "sqlite", 1, 4)
    finally:
        shutil.rmtree(runner.tmp, ignore_errors=True)
    (f,) = runner.report.failures
    assert f.test.endswith("test_the_fourth_call_loses") and f.run == "4"
    text = stress.summary(runner.report)
    assert "FAILED" in text and "test_the_fourth_call_loses" in text and "99" in text


def test_the_runner_exits_1_when_any_run_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The job is red only by the exit code: a failure in the report must not come back as 0."""
    rep = stress.Report(99, "b", "all", "1/1", ["x.py::test_a"], [], runs=10)
    rep.failures.append(stress.Failure("x::test_a[r3]", "alone", "sqlite", "3", 99, "cmd"))
    monkeypatch.setattr(stress.Runner, "go", lambda self: rep)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert stress.main(["--only", "x.py::test_a", "--seed", "99"]) == 1
    assert "FAILED" in capsys.readouterr().out


def test_a_class_node_is_counted_and_reported_one_test_at_a_time(tmp_path: Path) -> None:
    """A class with a base the selector can't read is selected by its node id (#1114 F9). Its tests are
    each their own: counted per test, a failure named for its test and run, a skip listed alone."""
    count = tmp_path / "count"
    (tmp_path / "base_mod.py").write_text(
        "import pytest\nfrom pathlib import Path\n\n\nclass Base:\n"
        "    def test_inherited_ok(self):\n        assert 1\n\n"
        "    @pytest.mark.skip(reason='x')\n    def test_inherited_skips(self):\n        assert 1\n\n"
        "    def test_inherited_races(self):\n"
        f"        p = Path({str(count)!r})\n"
        "        n = int(p.read_text() or 0) + 1 if p.exists() else 1\n"
        "        p.write_text(str(n))\n        assert n != 3\n"
    )
    (tmp_path / "test_cls.py").write_text(
        "import sys\n\nsys.path.insert(0, " + repr(str(tmp_path)) + ")\n"
        "from base_mod import Base\n\n\nclass TestDerived(Base):\n"
        "    def test_own(self):\n        assert 1\n"
    )
    node = f"{tmp_path}/test_cls.py::TestDerived"
    runner = _runner([node])
    try:
        runner.alone(node, "sqlite", 1, 4)
        tests = {n.rsplit("::", 1)[1]: t for n, t in runner.tests_of(node)}
        assert set(tests) == {"test_own", "test_inherited_ok", "test_inherited_skips", "test_inherited_races"}
        assert tests["test_own"] == [4, 0] and tests["test_inherited_skips"] == [0, 4]
        assert runner.skipped() == [f"{node}::test_inherited_skips"]
    finally:
        shutil.rmtree(runner.tmp, ignore_errors=True)
    (f,) = runner.report.failures
    assert f.test.endswith("TestDerived::test_inherited_races") and f.run == "3"
    runner.report.skipped = runner.skipped()
    runner.report.nodes = [n for n, _ in runner.tests_of(node)]
    text = stress.summary(runner.report)
    assert "3 test(s) stressed, 1 failed" in text and f"- `{node}::test_own`" in text
    assert text.index("Skipped in every run") < text.index(f"`{node}::test_inherited_skips`")


def test_the_headline_counts_what_was_stressed_and_the_failed_tests_are_listed_apart() -> None:
    """CI run 46966932940: "FAILED: 7 test(s)" above seven names read as seven failures; one had failed."""
    nodes = [f"tests/unit/test_x.py::test_{c}" for c in "abcdefg"]
    rep = stress.Report(5, "origin/main", "all", "1/1", nodes, [], runs=30)
    rep.failures.append(stress.Failure("tests.unit.test_x::test_c", "alone", "sqlite", "2", 5, "cmd"))
    head, _, rest = stress.summary(rep).partition("Stressed:")
    assert "**FAILED**: 7 test(s) stressed, 1 failed" in head
    stressed, _, failed = rest.partition("Failed:")
    assert stressed.count("- `") == 7 and failed.splitlines()[2] == "- `tests.unit.test_x::test_c`"
    assert failed.count("- `") == 1


def _runner(nodes: list[str], *argv: str) -> stress.Runner:
    return stress.Runner(stress.parse_args(["--seed", "1", *argv]), nodes, set(), [])


def test_a_test_that_skips_in_every_run_is_listed_as_skipped_not_passed(tmp_path: Path) -> None:
    """A skipped test ran nothing, so "passed" for it is false."""
    (tmp_path / "test_sk.py").write_text(
        "import pytest\n\n\ndef test_ok():\n    assert 1\n\n\n"
        "@pytest.mark.skip(reason='x')\ndef test_skipped():\n    assert 1\n"
    )
    nodes = [f"{tmp_path}/test_sk.py::test_ok", f"{tmp_path}/test_sk.py::test_skipped"]
    runner = _runner(nodes)
    try:
        for _ in range(2):
            assert runner.stage("x", nodes, "sqlite", [], False).code == 0
        assert runner.skipped() == [nodes[1]]
    finally:
        shutil.rmtree(runner.tmp, ignore_errors=True)
    rep = stress.Report(1, "b", "all", "1/1", nodes, [], runs=10, skipped=[nodes[1]])
    stressed, _, skipped = stress.summary(rep).partition("Skipped in every run")
    assert "1 test(s) stressed" in stressed and "test_ok" in stressed
    assert "test_skipped" in skipped and "test_ok" not in skipped


def test_a_hung_run_ends_with_the_test_named(tmp_path: Path) -> None:
    """Without a timeout a hang held the job until the runner's own limit and named nothing."""
    (tmp_path / "test_hang.py").write_text("import time\n\n\ndef test_hangs():\n    time.sleep(120)\n")
    node = f"{tmp_path}/test_hang.py::test_hangs"
    runner = _runner([node], "--timeout", "3")
    try:
        t = time.monotonic()
        st = runner.stage("x", [node], "sqlite", [], False)
        assert time.monotonic() - t < 60 and st.timed_out and st.code != 0
        runner.fail(st, "alone", "sqlite", [node], "1", "cmd")
    finally:
        shutil.rmtree(runner.tmp, ignore_errors=True)
    (f,) = runner.report.failures
    assert f.test == node and "killed" in f.detail
    assert node in stress.summary(runner.report)


def test_the_repeat_line_names_the_base_by_its_commit(tmp_path: Path) -> None:
    """`HEAD^1` means something else outside CI, so the line that repeats a failure carries the sha."""
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()
    runner = _runner(["tests/unit/test_x.py::test_a"], "--base", "HEAD")
    try:
        assert f"--base {sha} " in runner.repro() and "HEAD" not in runner.repro()
    finally:
        shutil.rmtree(runner.tmp, ignore_errors=True)


def test_a_test_that_keeps_module_state_passes_every_run_because_each_run_is_fresh(tmp_path: Path) -> None:
    """A module-scoped fixture holds a set; the test asserts its name is not in it, then adds it. Runs
    sharing one process fail at the second of them: the old runner, whose runs 3 and 4 shared one, failed
    at run 4. Each run in its own process starts with an empty set, so four runs all pass."""
    (tmp_path / "test_state.py").write_text(
        "import pytest\n\n\n@pytest.fixture(scope='module')\ndef world():\n    return set()\n\n\n"
        "def test_creates_a_named_room(world):\n    assert 'room' not in world, 'already exists'\n"
        "    world.add('room')\n"
    )
    node = f"{tmp_path}/test_state.py::test_creates_a_named_room"
    runner = _runner([node])
    try:
        runner.alone(node, "sqlite", 1, 4)
    finally:
        shutil.rmtree(runner.tmp, ignore_errors=True)
    assert runner.report.failures == []
    assert list(runner.ran.values()) == [[4, 0]]
