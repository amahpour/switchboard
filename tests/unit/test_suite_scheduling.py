"""How a run with xdist's workers shares the suite's tests out between them (#1118, CONTRIBUTING.md,
"Shards in CI"): pyproject's addopts choose xdist's work stealing."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from conftest import child_env

REPO = Path(__file__).resolve().parents[2]


def test_a_run_with_workers_shares_the_tests_out_by_work_stealing(tmp_path: Path) -> None:
    """A ``-n`` run under the repository's pytest settings schedules with ``WorkStealingScheduling``, and a
    ``--dist`` on the command line still picks its own. Under xdist's default, ``load``, a batch of tests
    stays on the worker it was sent to, so a run waited for whichever worker was given slow tests last: the
    suite took 212 to 215 s that way on one machine and 157 to 168 s with work stealing. Fails if
    ``--dist worksteal`` leaves addopts.

    Two trivial tests in a temp folder, run with the repository's ``pyproject.toml`` as the settings file:
    its addopts and nothing of the suite's (``tests/conftest.py`` isn't on their path), so it takes a
    second."""
    (tmp_path / "test_two.py").write_text("def test_a():\n    pass\n\n\ndef test_b():\n    pass\n")
    run = [sys.executable, "-m", "pytest", "-c", str(REPO / "pyproject.toml"), "--rootdir", str(tmp_path)]
    run += ["-p", "no:cacheprovider", "-n", "2", "-v", "test_two.py"]
    for extra, scheduler in (([], "WorkStealingScheduling"), (["--dist", "load"], "LoadScheduling")):
        r = subprocess.run(
            [*run, *extra], cwd=tmp_path, env=child_env(), capture_output=True, text=True, timeout=120
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert f"scheduling tests via {scheduler}\n" in r.stdout, r.stdout
