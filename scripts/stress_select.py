"""Which tests a pull request adds or changes, for the stress job (#1112; DESIGN.md §4.4).

    python3 scripts/stress_select.py --base HEAD^1            # what is selected, as text
    python3 scripts/stress_select.py --base HEAD^1 --github   # and the job's outputs and summary

`select` is a pure function: a unified diff (`git diff -U0`) and the old and new text of each file in
it go in, test node ids come out, so every rule has a unit test with no git in it
(tests/unit/test_stress_select.py). The git side is `selection_from_git`, which fails closed: a base
it can't resolve, a diff it can't read or a test file that doesn't parse stops the job, since an
empty selection would pass it.

A test is selected when its own lines (decorators included) are added or changed, or when a line
inside it was removed and it is still there. A parametrized test is one node id, so pytest runs
all its cases. A helper (any other function in a test file) that changed selects the tests in that
file that mention it by name, through other helpers too. A change to a shared helper
(`conftest.py`, `ui_world.py`, `fakes/`, any other module that isn't a test file) selects nothing by
itself and is listed. `live`, `compat`, `image`, `eval` and `perf` tests are left out: they need
what CI doesn't have, or they time things on purpose.
Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
# Markers whose tests the stress job never runs; `perf` is deselected by default and times on purpose.
EXCLUDED_MARKERS = frozenset({"live", "compat", "image", "eval", "perf"})
# The directories those markers' tests live in, in case a file forgets its marker.
EXCLUDED_DIRS = frozenset({"live", "compat", "image", "evals"})
BROWSER_MARKER = "e2e"
# A test file's runs, a rough cost for a test the durations file doesn't know (seconds)
DEFAULT_SECONDS = {"plain": 3.0, "browser": 12.0}
RUNS = 30
BUDGET_SECONDS = 20 * 60
MAX_SHARDS = 6


class SelectError(Exception):
    """The selection can't be made; the job fails instead of selecting nothing."""


@dataclass(frozen=True)
class Selection:
    nodes: tuple[str, ...] = ()  # every selected node id, in file and line order
    browser: frozenset[str] = frozenset()  # the ones among them that are browser tests
    shared: tuple[str, ...] = ()  # changed shared helpers (they select nothing by themselves)

    @property
    def plain(self) -> tuple[str, ...]:
        return tuple(n for n in self.nodes if n not in self.browser)

    def of_kind(self, kind: str) -> tuple[str, ...]:
        if kind == "plain":
            return self.plain
        if kind == "browser":
            return tuple(n for n in self.nodes if n in self.browser)
        return self.nodes


@dataclass
class Func:
    qualname: str  # "test_x" or "TestC::test_x"
    name: str
    start: int  # the first decorator's line, or the def's
    end: int
    is_test: bool
    markers: frozenset[str]
    refs: frozenset[str]  # names it mentions, and the arguments it takes (fixtures)
    cls: str | None = None


@dataclass
class Hunks:
    added: list[tuple[int, int]] = field(default_factory=list)  # new-file line ranges, inclusive
    removed: list[tuple[int, int]] = field(default_factory=list)  # old-file line ranges, inclusive
    deleted: bool = False  # the file is gone
    created: bool = False  # the file is new


# ---- the diff -------------------------------------------------------------------------------

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _diff_path(line: str) -> str | None:
    """The path on a `---` or `+++` line, or None for /dev/null."""
    rest = line[4:].split("\t")[0].strip()
    if rest == "/dev/null":
        return None
    if rest.startswith('"') and rest.endswith('"'):
        rest = rest[1:-1]
    return rest[2:] if rest[:2] in ("a/", "b/") else rest


def parse_diff(diff: str) -> dict[str, Hunks]:
    """Per file, the line ranges a `git diff -U0` adds and removes."""
    files: dict[str, Hunks] = {}
    old_path: str | None = None
    current: Hunks | None = None
    pending_old = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current, old_path, pending_old = None, None, False
        elif line.startswith("--- ") and current is None:
            old_path = _diff_path(line)
            pending_old = True
        elif line.startswith("+++ ") and pending_old:
            new_path = _diff_path(line)
            pending_old = False
            path = new_path or old_path
            if path is None:
                raise SelectError("a diff entry names no file")
            current = files.setdefault(path, Hunks())
            current.deleted = new_path is None
            current.created = old_path is None
        elif (m := _HUNK.match(line)) and current is not None:
            old_start, old_n = int(m[1]), int(m[2]) if m[2] is not None else 1
            new_start, new_n = int(m[3]), int(m[4]) if m[4] is not None else 1
            if new_n:
                current.added.append((new_start, new_start + new_n - 1))
            if old_n:
                current.removed.append((old_start, old_start + old_n - 1))
    return files


# ---- test files -----------------------------------------------------------------------------


def is_test_file(path: str) -> bool:
    p = PurePosixPath(path)
    return (
        p.parts[:1] == ("tests",)
        and p.suffix == ".py"
        and (p.name.startswith("test_") or p.name.endswith("_test.py"))
    )


def is_shared_helper(path: str) -> bool:
    """A Python file under tests/ that no test file is: conftest.py, ui_world.py, fakes/ and the rest."""
    p = PurePosixPath(path)
    return p.parts[:1] == ("tests",) and p.suffix == ".py" and not is_test_file(path)


def _mark_names(node: ast.AST) -> set[str]:
    """`pytest.mark.x`, `pytest.mark.x(...)` and lists of them, as marker names."""
    out: set[str] = set()
    for n in ast.walk(node):
        if (
            isinstance(n, ast.Attribute)
            and isinstance(n.value, ast.Attribute)
            and n.value.attr == "mark"
            and isinstance(n.value.value, ast.Name)
            and n.value.value.id == "pytest"
        ):
            out.add(n.attr)
    return out


def _refs(fn: ast.AST) -> frozenset[str]:
    out: set[str] = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
        elif isinstance(n, ast.arg):
            out.add(n.arg)
    return frozenset(out)


def _start(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> int:
    return min([node.lineno, *(d.lineno for d in node.decorator_list)])


def functions(text: str, path: str) -> tuple[list[Func], dict[str, tuple[int, int]]]:
    """Every function in a test file, and each test class's header lines (decorators to its first line)."""
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError as e:
        raise SelectError(f"{path} does not parse: {e}") from e
    module_marks: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            module_marks |= _mark_names(node.value)
    out: list[Func] = []
    headers: dict[str, tuple[int, int]] = {}

    def add(
        node: ast.FunctionDef | ast.AsyncFunctionDef, cls: ast.ClassDef | None, cls_marks: set[str]
    ) -> None:
        is_test = node.name.startswith("test") and (cls is None or cls.name.startswith("Test"))
        marks = module_marks | cls_marks
        for d in node.decorator_list:
            marks |= _mark_names(d)
        qual = f"{cls.name}::{node.name}" if cls else node.name
        out.append(
            Func(
                qual,
                node.name,
                _start(node),
                node.end_lineno or node.lineno,
                is_test,
                frozenset(marks),
                _refs(node),
                cls.name if cls else None,
            )
        )

    def walk(body: list[ast.stmt], cls: ast.ClassDef | None, cls_marks: set[str]) -> None:
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                add(node, cls, cls_marks)
            elif isinstance(node, ast.ClassDef) and cls is None:
                marks = set()
                for d in node.decorator_list:
                    marks |= _mark_names(d)
                headers[node.name] = (_start(node), node.body[0].lineno - 1 if node.body else node.lineno)
                walk(node.body, node, marks)

    walk(tree.body, None, set())
    return out, headers


def _hits(ranges: Iterable[tuple[int, int]], lo: int, hi: int) -> bool:
    return any(a <= hi and lo <= b for a, b in ranges)


def _changed_in_file(path: str, hunks: Hunks, old: str | None, new: str | None) -> list[Func]:
    """The tests in one test file this diff adds or changes, helpers' callers included."""
    if hunks.deleted or new is None:
        return []
    now, headers = functions(new, path)
    changed = {f.qualname for f in now if _hits(hunks.added, f.start, f.end)}
    for cls, (lo, hi) in headers.items():  # a class's decorators or header touch every test in it
        if _hits(hunks.added, lo, hi):
            changed |= {f.qualname for f in now if f.cls == cls}
    if old is not None and hunks.removed:
        before, _ = functions(old, path)
        gone_from = {f.qualname for f in before if _hits(hunks.removed, f.start, f.end)}
        changed |= gone_from & {f.qualname for f in now}  # a deleted test isn't selected: it isn't in `now`
    helpers = {f.name for f in now if not f.is_test and f.qualname in changed}
    grew = True
    while grew:  # a helper that calls a changed helper has changed too
        grew = False
        for f in now:
            if not f.is_test and f.name not in helpers and f.refs & helpers:
                helpers.add(f.name)
                grew = True
    return [f for f in now if f.is_test and (f.qualname in changed or f.refs & helpers)]


def select(diff: str, old: Mapping[str, str], new: Mapping[str, str]) -> Selection:
    """Node ids of the tests the diff adds or changes (the module's docstring has the rules)."""
    nodes: list[str] = []
    browser: set[str] = set()
    shared: list[str] = []
    for path, hunks in sorted(parse_diff(diff).items()):
        if is_shared_helper(path):
            shared.append(path)
            continue
        if not is_test_file(path) or hunks.deleted:
            continue
        if path not in new:
            raise SelectError(f"no text for {path}, which the diff changes")
        if not hunks.created and path not in old:
            raise SelectError(f"no earlier text for {path}, which the diff changes")
        parts = PurePosixPath(path).parts
        if len(parts) > 1 and parts[1] in EXCLUDED_DIRS:
            continue
        seen: set[str] = set()
        for f in _changed_in_file(path, hunks, old.get(path), new[path]):
            if f.markers & EXCLUDED_MARKERS or f.qualname in seen:
                continue
            seen.add(f.qualname)
            node = f"{path}::{f.qualname}"
            nodes.append(node)
            if BROWSER_MARKER in f.markers:
                browser.add(node)
    return Selection(tuple(nodes), frozenset(browser), tuple(shared))


# ---- shards ---------------------------------------------------------------------------------


def seconds_of(node: str, durations: Mapping[str, float], kind: str) -> float:
    """What one run of a node costs: the recorded durations of it and its cases, or a rough default."""
    prefix = node + "["
    total = sum(v for k, v in durations.items() if k == node or k.startswith(prefix))
    return total or DEFAULT_SECONDS[kind]


def plan_shards(sel: Selection, durations: Mapping[str, float], cores: int = 4) -> dict[str, int]:
    """How many runners each kind of test needs, so a lane's runs fit the budget with room to spare."""
    plan: dict[str, int] = {}
    for kind in ("plain", "browser"):
        nodes = sel.of_kind(kind)
        if not nodes:
            continue
        one_run = sum(seconds_of(n, durations, kind) for n in nodes)
        # alone: every test RUNS times; together: RUNS runs of the whole selection, each paying a start-up
        cost = RUNS * one_run + RUNS * (one_run / cores + 10)
        plan[kind] = min(MAX_SHARDS, max(1, math.ceil(cost / (BUDGET_SECONDS * 0.7))), len(nodes))
    return plan


def shard_nodes(sel: Selection, kind: str, index: int, of: int, durations: Mapping[str, float]) -> list[str]:
    """Shard `index` of `of` (1-based) of a kind's tests: longest first onto the lightest; none is dropped."""
    nodes = sorted(sel.of_kind(kind), key=lambda n: (-seconds_of(n, durations, kind), n))
    loads = [0.0] * of
    lanes: list[list[str]] = [[] for _ in range(of)]
    for n in nodes:
        i = loads.index(min(loads))
        lanes[i].append(n)
        loads[i] += seconds_of(n, durations, kind)
    return [n for n in sel.nodes if n in set(lanes[index - 1])]


def read_durations(root: Path = ROOT) -> dict[str, float]:
    try:
        return json.loads((root / "tests" / ".test_durations").read_text())
    except (OSError, ValueError):
        return {}


# ---- git ------------------------------------------------------------------------------------


def _git(*args: str, root: Path = ROOT) -> str:
    r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise SelectError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.returncode}")
    return r.stdout


def selection_from_git(base: str, root: Path = ROOT) -> Selection:
    """The tests the working tree adds or changes against `base`'s merge base. Raises SelectError."""
    _git("rev-parse", "--verify", f"{base}^{{commit}}", root=root)
    merge_base = _git("merge-base", base, "HEAD", root=root).strip()
    if not merge_base:
        raise SelectError(f"no merge base of {base} and HEAD")
    diff = _git("diff", "--no-renames", "--no-color", "-U0", merge_base, "--", "tests", root=root)
    new: dict[str, str] = {}
    old: dict[str, str] = {}
    untracked = [
        p
        for p in _git("ls-files", "--others", "--exclude-standard", "--", "tests", root=root).split("\n")
        if p
    ]
    for p in untracked:  # a new file git diff doesn't show yet: every line of it is added
        n = len((root / p).read_text().splitlines())
        if n:
            diff += f"diff --git a/{p} b/{p}\n--- /dev/null\n+++ b/{p}\n@@ -0,0 +1,{n} @@\n"
    for path, hunks in parse_diff(diff).items():
        if not path.endswith(".py"):
            continue
        if not hunks.deleted:
            try:
                new[path] = (root / path).read_text()
            except OSError as e:
                raise SelectError(f"can't read {path}: {e}") from e
        if not hunks.created:
            old[path] = _git("show", f"{merge_base}:{path}", root=root)
    return select(diff, old, new)


# ---- command line ---------------------------------------------------------------------------


def summary_text(sel: Selection, plan: Mapping[str, int]) -> str:
    lines = ["### Stress selection", ""]
    if not sel.nodes:
        lines.append("No test is added or changed, so nothing to stress.")
    else:
        lines.append(f"{len(sel.nodes)} test(s): {len(sel.plain)} plain, {len(sel.browser)} browser.")
        lines.append("")
        lines += [f"- `{n}`" + (" (browser)" if n in sel.browser else "") for n in sel.nodes]
        lines += ["", "Runners: " + (", ".join(f"{k} x{v}" for k, v in plan.items()) or "none")]
    if sel.shared:
        lines += [
            "",
            "Changed shared test helpers (they select nothing by themselves; the tests that use them are not "
            "stressed unless they changed too):",
        ]
        lines += [f"- `{p}`" for p in sel.shared]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default="origin/main", help="the commit the pull request is compared with")
    ap.add_argument("--github", action="store_true", help="write the job's outputs and summary")
    ap.add_argument("--json", action="store_true", help="print the selection as JSON")
    args = ap.parse_args(argv)
    try:
        sel = selection_from_git(args.base)
    except SelectError as e:
        print(f"stress_select: {e}", file=sys.stderr)
        return 2
    plan = plan_shards(sel, read_durations())
    if args.json:
        print(
            json.dumps(
                {"nodes": sel.nodes, "browser": sorted(sel.browser), "shared": sel.shared, "plan": plan}
            )
        )
    else:
        print(summary_text(sel, plan), end="")
    if args.github:
        include = [{"kind": k, "shard": i, "of": n} for k, n in plan.items() for i in range(1, n + 1)]
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"count={len(include)}\nmatrix={json.dumps({'include': include})}\n")
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(summary_text(sel, plan))
    return 0


if __name__ == "__main__":
    sys.exit(main())
