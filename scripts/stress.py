"""Run the tests a pull request adds or changes over and over, so a flaky one fails there (#1112).

    uv run python scripts/stress.py                       # against origin/main, the same as CI's `stress` job
    uv run python scripts/stress.py --base HEAD~1 --seed 7
    PYTEST_XDIST_AUTO_NUM_WORKERS=8 flock "${XDG_RUNTIME_DIR:-/tmp}/switchboard-suite.lock" \\
        uv run python scripts/stress.py                   # on a shared machine (CONTRIBUTING.md)

What it runs (scripts/stress_select.py picks the tests; DESIGN.md §4.4 has the reasons):

1. **Alone.** Every test RUNS times by itself. The first runs are each in a fresh process, since the
   first run in a new process is where an order bug shows (#1014); the rest are in one process
   (scripts/stress_repeat.py), which is cheap but carries module fixtures from run to run.
2. **Together.** The whole selection RUNS times under `-n auto`, in an order shuffled by a seed it
   prints, with scripts/cpu_load.py keeping every core busy. Each run is a fresh process.

A browser test (`-m e2e`) splits both between SQLite and Postgres (SWITCHBOARD_TEST_STORE=postgres, the
`frontend-postgres` job's setup; SWITCHBOARD_TEST_POSTGRES_URL names the database).

The budget is about 20 minutes. The first run of everything is timed, and the number of runs is the
most that fits, from RUNS down to 10; it never goes below 10 and never drops a test, and the summary says
when it cut them. Any failure fails the run, with no retry: the summary names the test, the run, the
store and the seed. Writes $GITHUB_STEP_SUMMARY when it is set.
Standard library only.
"""

from __future__ import annotations

import argparse
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import stress_select  # noqa: E402  (next to this file)

RUNS = stress_select.RUNS
MIN_RUNS = 10
BUDGET_MINUTES = 20
FRESH = 2  # runs per test and store that each get a process of their own
TIMEOUT = 15 * 60  # seconds one pytest run may take; a hang ends with the tests named
TAIL = 60  # lines of a failed stage's output to print


@dataclass
class Case:
    name: str  # as pytest names it, "classname::name"
    seconds: float
    failed: bool
    skipped: bool = False


@dataclass
class Stage:
    code: int
    wall: float
    cases: list[Case]
    log: str
    timed_out: bool = False


@dataclass
class Failure:
    test: str
    phase: str  # "alone" or "together"
    store: str
    run: str  # "3" or "3 of 30"
    seed: int
    repro: str
    detail: str = ""


@dataclass
class Report:
    seed: int
    base: str
    kind: str
    shard: str
    nodes: list[str]
    shared: list[str]
    runs: int = 0
    notes: list[str] = field(default_factory=list)
    failures: list[Failure] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # selected tests that skipped in every run
    stages: int = 0
    seconds: float = 0.0


# ---- pure ------------------------------------------------------------------------------------


def plan_runs(max_runs: int, min_runs: int, left_s: float, fixed_s: float, per_run_s: float) -> int:
    """The most runs (between the least and the most) whose estimated time fits what is left of the budget.

    `fixed_s` is what the extra fresh processes cost whatever the count, `per_run_s` one more run of
    everything. Never under `min_runs`: a budget too small for that is overrun, and the summary says so.
    """
    for r in range(max_runs, min_runs, -1):
        if fixed_s + (r - 1) * per_run_s <= left_s:
            return r
    return min_runs


def split_runs(runs: int, stores: list[str]) -> dict[str, int]:
    """Runs per store: even, the odd one to the first (SQLite)."""
    base, extra = divmod(runs, len(stores))
    return {s: base + (1 if i < extra else 0) for i, s in enumerate(stores)}


def shuffled(nodes: list[str], seed: int, run: int) -> list[str]:
    order = list(nodes)
    random.Random(f"{seed}:{run}").shuffle(order)
    return order


_RUN = re.compile(r"\[(?:[^\]]*-)?r(\d+)(?:-[^\]]*)?\]$")


def run_of(case_name: str) -> int | None:
    """The run number a repeated case carries in its id: `test_x[r3]`, `[case-r3]` or `[r3-case]`.

    The plugin's parameter goes wherever pytest puts it among the test's own parameters.
    """
    m = _RUN.search(case_name)
    return int(m[1]) if m else None


def node_key(node: str) -> str:
    """A node id as junit names a case, without its parameters: `tests.unit.test_x.TestC::test_a`."""
    parts = node.split("::")
    head = parts[0].removesuffix(".py").replace("/", ".")
    return "::".join([".".join([head, *parts[1:-1]]), parts[-1]]) if len(parts) > 1 else head


def case_key(case_name: str) -> str:
    return case_name.split("[")[0]


def parse_junit(path: Path) -> list[Case]:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return []
    out = []
    for tc in root.iter("testcase"):
        name = f"{tc.get('classname', '')}::{tc.get('name', '')}".strip(":")
        bad = tc.find("failure") is not None or tc.find("error") is not None
        out.append(Case(name, float(tc.get("time", 0) or 0), bad, tc.find("skipped") is not None))
    return out


# ---- running pytest --------------------------------------------------------------------------


def _env(store: str) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(Path(__file__).resolve().parent), env.get("PYTHONPATH", "")])
    )
    env.pop("SWITCHBOARD_TEST_STORE", None)
    if store == "postgres":
        env["SWITCHBOARD_TEST_STORE"] = "postgres"
    return env


def run_pytest(
    nodes: list[str],
    store: str,
    browser: bool,
    extra: list[str],
    tmp: Path,
    tag: str,
    timeout: float | None = None,
) -> Stage:
    xml = tmp / f"{tag}.xml"
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-p",
        "stress_repeat",
        f"--junitxml={xml}",
        *(["-m", "e2e"] if browser else []),
        *extra,
        *nodes,
    ]
    t = time.monotonic()
    proc = subprocess.Popen(
        cmd, cwd=ROOT, env=_env(store), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,
    )  # fmt: skip
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)  # the workers too
        out, _ = proc.communicate()
        return Stage(124, time.monotonic() - t, parse_junit(xml), out or "", timed_out=True)
    return Stage(proc.returncode, time.monotonic() - t, parse_junit(xml), out or "")


def _is_browser(node: str) -> bool:
    return node.startswith("tests/e2e/")


class Load:
    """scripts/cpu_load.py, running while the whole selection runs together."""

    def __init__(self, on: bool) -> None:
        self.on = on
        self.proc: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> Load:
        if self.on:
            self.proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve().parent / "cpu_load.py")]
            )
        return self

    def __exit__(self, *_: object) -> None:
        if self.proc is not None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class Runner:
    def __init__(
        self, args: argparse.Namespace, nodes: list[str], browser: set[str], shared: list[str]
    ) -> None:
        self.args = args
        self.nodes = nodes
        self.browser = browser
        self.start = time.monotonic()
        self.tmp = Path(tempfile.mkdtemp(prefix="stress-"))
        self.n = 0
        self.ran: dict[str, list[int]] = {}  # per test: [runs that ran it, runs that skipped it]
        self.base_sha = self._sha(args.base)
        self.report = Report(args.seed, args.base, args.kind, args.shard, nodes, shared)
        has_pg = bool(os.environ.get("SWITCHBOARD_TEST_POSTGRES_URL"))
        if browser and not has_pg:
            if args.require_postgres:
                raise SystemExit(
                    "stress: SWITCHBOARD_TEST_POSTGRES_URL is not set, and --require-postgres is"
                )
            self.report.notes.append(
                "Browser tests ran on SQLite only: SWITCHBOARD_TEST_POSTGRES_URL is not set, "
                "so the Postgres half was skipped."
            )
        self.has_pg = has_pg

    @staticmethod
    def _sha(base: str) -> str:
        """The base as a commit, so the repeat command works outside CI (`HEAD^1` means nothing there)."""
        r = subprocess.run(
            ["git", "rev-parse", "--verify", f"{base}^{{commit}}"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )  # fmt: skip
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else base

    def tests_of(self, node: str) -> list[tuple[str, list[int]]]:
        """Each test a node collected, with its [ran, skipped]. A function is one; a class node (a class
        with a base the selector can't see into) is every test pytest found in it, each its own.
        A file outside the rootdir is named by its basename in the junit."""
        key = node_key(node)
        for k, t in self.ran.items():
            if k == key or key.endswith("." + k):
                return [(node, t)]
        parts = node.split("::")
        head = parts[0].removesuffix(".py").replace("/", ".").split(".")
        out = []
        for k, t in self.ran.items():
            where, _, name = k.partition("::")
            for i in range(len(head)):  # the junit names the file by as much of its path as it shows
                pre = ".".join(head[i:] + parts[1:])
                if where == pre or where.startswith(pre + "."):
                    inner = where[len(pre) :].strip(".").replace(".", "::")
                    out.append(("::".join([node, *([inner] if inner else []), name]), t))
                    break
        return out

    def skipped(self) -> list[str]:
        """The selected tests that skipped in every run that reached them: nothing was stressed."""
        return [n for node in self.nodes for n, t in self.tests_of(node) if t[0] == 0 and t[1] > 0]

    # -- one stage
    def stage(self, label: str, nodes: list[str], store: str, extra: list[str], browser: bool) -> Stage:
        self.n += 1
        st = run_pytest(nodes, store, browser, extra, self.tmp, f"s{self.n}", self.args.timeout)
        self.report.stages += 1
        for c in st.cases:
            self.ran.setdefault(case_key(c.name), [0, 0])[1 if c.skipped else 0] += 1
        word = "TIMEOUT" if st.timed_out else "ok  " if st.code == 0 else "FAIL"
        print(f"  {word} {label} [{store}] {st.wall:.1f}s", flush=True)
        if st.code != 0:
            print("\n".join(st.log.splitlines()[-TAIL:]), flush=True)
        return st

    def fail(self, st: Stage, phase: str, store: str, nodes: list[str], run_hint: str, repro: str) -> None:
        bad = [c for c in st.cases if c.failed]
        if st.timed_out:
            self.report.failures.append(
                Failure(
                    ", ".join(nodes), phase, store, run_hint, self.args.seed, repro,
                    f"no answer in {self.args.timeout:.0f} s, so it was killed: a hang in one of these tests",
                )
            )  # fmt: skip
            return
        if not bad:
            tail = st.log.strip().splitlines()[-1:] or [""]
            self.report.failures.append(
                Failure(
                    ", ".join(nodes),
                    phase,
                    store,
                    run_hint,
                    self.args.seed,
                    repro,
                    f"pytest exited {st.code} with no failed test: {tail[0]}",
                )
            )
            return
        for c in bad:
            r = run_of(c.name)
            self.report.failures.append(
                Failure(c.name, phase, store, str(r) if r else run_hint, self.args.seed, repro)
            )

    def repro(self, only: str | None = None) -> str:
        """The command that repeats a failure: the same seed, and the same tests."""
        a = self.args
        if only or a.only:
            which = "".join(f" --only {n}" for n in ([only] if only else a.only))
        else:
            which = f" --base {self.base_sha} --kind {a.kind} --shard {a.shard}"
        return f"python scripts/stress.py{which} --seed {a.seed}"

    # -- alone
    def alone(self, node: str, store: str, first: int, count: int, fresh: int) -> float:
        """Runs `first`..`first+count-1` of one test on one store: `fresh` of them each in a process of
        their own, the rest in one. Returns the seconds pytest spent in the test."""
        browser = node in self.browser
        seconds = 0.0
        fresh = min(fresh, count)
        for r in range(first, first + fresh):
            st = self.stage(f"alone {node} run {r}", [node], store, [], browser)
            seconds += sum(c.seconds for c in st.cases)
            if st.code != 0:
                self.fail(st, "alone", store, [node], str(r), self.repro(node))
        rest = count - fresh
        if rest > 0:
            a = first + fresh
            st = self.stage(
                f"alone {node} runs {a}-{a + rest - 1}",
                [node],
                store,
                ["--stress-runs", str(rest), "--stress-first", str(a)],
                browser,
            )
            seconds += sum(c.seconds for c in st.cases)
            if st.code != 0:
                self.fail(st, "alone", store, [node], f"{a}-{a + rest - 1}", self.repro(node))
        return seconds

    # -- together
    def together(self, run: int, store_of_browser: str) -> float:
        wall = 0.0
        plain = [n for n in self.nodes if n not in self.browser]
        brow = [n for n in self.nodes if n in self.browser]
        for nodes, browser, store in ((plain, False, "sqlite"), (brow, True, store_of_browser)):
            if not nodes:
                continue
            order = shuffled(nodes, self.args.seed, run)
            st = self.stage(f"together run {run}", order, store, ["-n", "auto", "--dist", "load"], browser)
            wall += st.wall
            if st.code != 0:
                self.fail(
                    st,
                    "together",
                    store,
                    order,
                    f"{run} of {self.report.runs or self.args.runs}",
                    self.repro(),
                )
        return wall

    def left(self) -> float:
        return self.args.budget * 60 - (time.monotonic() - self.start)

    # -- the whole thing
    def go(self) -> Report:
        a = self.args
        browser_stores = ["sqlite", "postgres"] if self.has_pg else ["sqlite"]
        stores_of = {n: (browser_stores if n in self.browser else ["sqlite"]) for n in self.nodes}
        print(f"stress: {len(self.nodes)} test(s), seed {a.seed}, base {a.base}", flush=True)

        # 1. the first run of everything, timed: it sets how many runs fit
        work: dict[str, float] = {}
        overhead = 0.0
        for n in self.nodes:
            t = time.monotonic()
            work[n] = self.alone(n, "sqlite", 1, 1, 1)
            overhead += max(0.0, time.monotonic() - t - work[n]) * (FRESH + len(stores_of[n]) - 1)
        with Load(not a.no_load):
            together_1 = self.together(1, "sqlite")
        per_run = sum(work.values()) + together_1
        self.report.runs = plan_runs(a.runs, MIN_RUNS, self.left(), overhead, per_run)
        r = self.report.runs
        if r < a.runs:
            self.report.notes.append(
                f"Runs cut from {a.runs} to {r}: the first run of everything took {per_run:.0f} s, "
                f"and the budget is "
                f"{a.budget} min. No test was dropped."
                + (" The floor is 10 runs, and the budget is over." if r == MIN_RUNS else "")
            )

        # 2. alone, the rest of the runs, per store
        per_store = {s: split_runs(r, browser_stores)[s] for s in browser_stores}
        for n in self.nodes:
            for s in stores_of[n]:
                count = per_store[s] if n in self.browser else r
                done = 1 if s == "sqlite" else 0  # SQLite's first run was the timing run
                if count - done > 0:
                    self.alone(n, s, done + 1, count - done, FRESH - done)

        # 3. together, the rest, under load
        with Load(not a.no_load):
            for k in range(2, r + 1):
                self.together(k, "postgres" if (self.has_pg and k % 2 == 0) else "sqlite")

        self.report.skipped = self.skipped()
        self.report.nodes = [n for node in self.nodes for n, _ in self.tests_of(node) or [(node, [])]]
        self.report.seconds = time.monotonic() - self.start
        return self.report


# ---- the summary -----------------------------------------------------------------------------


def summary(rep: Report) -> str:
    out = ["### Stress", ""]
    if not rep.nodes:
        out.append("No test is added or changed, so nothing was stressed.")
    else:
        verdict = "FAILED" if rep.failures else "passed"
        failed = list(dict.fromkeys(f.test for f in rep.failures))
        stressed = [n for n in rep.nodes if n not in rep.skipped]
        out.append(
            f"**{verdict}**: {len(stressed)} test(s) stressed"
            + (f", {len(failed)} failed" if failed else "")
            + f", {rep.runs} runs each alone and together, seed `{rep.seed}`, "
            f"{rep.seconds / 60:.1f} min ({rep.kind} {rep.shard})."
        )
        out += ["", "Stressed:", "", *[f"- `{n}`" for n in stressed]]
        if failed:
            out += ["", "Failed:", "", *[f"- `{n}`" for n in failed]]
        if rep.skipped:
            out += ["", "Skipped in every run, so not stressed (a skip is not a pass):", ""]
            out += [f"- `{n}`" for n in rep.skipped]
    for note in rep.notes:
        out += ["", f"> {note}"]
    if rep.shared:
        out += [
            "",
            "Shared test helpers changed (they select nothing by themselves): "
            + ", ".join(f"`{p}`" for p in rep.shared),
        ]
    if rep.failures:
        out += ["", "| test | phase | store | run | seed |", "|---|---|---|---|---|"]
        out += [f"| `{f.test}` | {f.phase} | {f.store} | {f.run} | {f.seed} |" for f in rep.failures]
        out += ["", "Repeat it with:", ""]
        out += [f"    {c}" for c in dict.fromkeys(f.repro for f in rep.failures)]
        for f in rep.failures:
            if f.detail:
                out += ["", f"{f.test}: {f.detail}"]
    return "\n".join(out) + "\n"


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default="origin/main", help="what the pull request is compared with")
    ap.add_argument("--kind", choices=["all", "plain", "browser"], default="all")
    ap.add_argument("--shard", default="1/1", help="I/N: this runner's part of a big selection")
    ap.add_argument("--runs", type=int, default=RUNS)
    ap.add_argument("--budget", type=float, default=BUDGET_MINUTES, help="minutes")
    ap.add_argument("--seed", type=int, default=None, help="the shuffle's seed (printed; default: random)")
    ap.add_argument("--only", action="append", default=[], help="a node id, instead of the diff (repeatable)")
    ap.add_argument(
        "--timeout",
        type=float,
        default=TIMEOUT,
        help="seconds a single pytest run may take before it is killed",
    )
    ap.add_argument("--no-load", action="store_true", help="no CPU load (not for CI)")
    ap.add_argument(
        "--require-postgres", action="store_true", help="fail when there is no Postgres for the browser tests"
    )
    args = ap.parse_args(argv)
    if args.seed is None:
        args.seed = random.SystemRandom().randrange(1, 10**6)
    if args.runs < MIN_RUNS:
        ap.error(f"--runs may not be under {MIN_RUNS}")
    if not re.fullmatch(r"[1-9]\d*/[1-9]\d*", args.shard) or int(args.shard.split("/")[0]) > int(
        args.shard.split("/")[1]
    ):
        ap.error("--shard is I/N, with I from 1 to N")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.only:
        browser = {n for n in args.only if _is_browser(n)}
        sel = stress_select.Selection(tuple(args.only), frozenset(browser), ())
    else:
        try:
            sel = stress_select.selection_from_git(args.base)
        except stress_select.SelectError as e:
            print(
                f"stress: can't tell which tests changed, so nothing can be said to pass: {e}",
                file=sys.stderr,
            )
            return 2
    i, of = map(int, args.shard.split("/"))
    if of > 1 and args.kind == "all":
        print("stress: a shard needs --kind plain or browser", file=sys.stderr)
        return 2
    nodes = sel.of_kind(args.kind)
    if of > 1:
        durations = stress_select.read_durations()
        keep = (
            set(stress_select.shard_nodes(sel, "plain", i, of, durations)) if args.kind == "plain" else set()
        )
        if args.kind == "browser":
            keep = set(stress_select.shard_nodes(sel, "browser", i, of, durations))
        nodes = tuple(n for n in nodes if n in keep)
    runner = Runner(args, list(nodes), set(sel.browser) & set(nodes), list(sel.shared))
    try:
        rep = (
            runner.go()
            if nodes
            else Report(args.seed, args.base, args.kind, args.shard, [], list(sel.shared))
        )
    finally:
        shutil.rmtree(runner.tmp, ignore_errors=True)
    text = summary(rep)
    print("\n" + text)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a") as f:
            f.write(text)
    return 1 if rep.failures else 0


if __name__ == "__main__":
    sys.exit(main())
