"""Which tests a pull request adds or changes, for the stress job (#1112; DESIGN.md §4.4).

    python3 scripts/stress_select.py --base HEAD^1            # what is selected, as text
    python3 scripts/stress_select.py --base HEAD^1 --github   # and the job's outputs and summary
    python3 scripts/stress_select.py --nightly-base "$CRON"   # a nightly run's base (`window_start`)

`select` is a pure function: a unified diff (`git diff -U0`) and the old and new text of each file in
it go in, test node ids come out, so every rule has a unit test with no git in it
(tests/unit/test_stress_select.py). The git side is `selection_from_git`, which fails closed: a base
it can't resolve, a diff it can't read or a test file that doesn't parse stops the job, since an
empty selection would pass it.

Every changed line selects every test it can affect, and a line the rules can't place widens the
selection instead of vanishing. Tests are found wherever pytest collects them: in `if`, `try` and
`with`, in nested classes, in `unittest.TestCase` subclasses whatever their name.
- A test is selected when its own lines (decorators included) change. A parametrized test is one
  node id, so pytest runs all its cases.
- A changed line in a class but outside its methods (an attribute, a decorator, a `parametrize`
  list, a nested class's header) selects every test in that class, nested classes included.
- A collected class has the tests and hooks of every base class of the same file, at any depth, so a
  changed line in a base selects the matching tests of each subclass. A class with a base the file
  doesn't define is selected by its node id (`path::TestX`) when anything in it changes, and pytest
  collects what it inherits; a base imported from another test file is the shared-code rule below.
- A changed autouse fixture or setup/teardown hook selects every test in its scope: class or module.
- A changed helper, fixture (its `name=` when it has one), module-level assignment or import selects
  the tests in the file that use a name it binds, through other helpers, fixtures and statements.
- Removed lines are placed in the old file by qualified name and select the matching tests that
  still exist; a deleted test selects nothing.
- Fail closed: a changed line (not blank, not a comment) that none of this places selects every test
  in its file, and the summary says which line.
A change to a shared helper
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
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
# Markers whose tests the stress job never runs; `perf` is deselected by default and times on purpose.
EXCLUDED_MARKERS = frozenset({"live", "compat", "image", "eval", "perf"})
# The directories those markers' tests live in, in case a file forgets its marker.
EXCLUDED_DIRS = frozenset({"live", "compat", "image", "evals"})
BROWSER_MARKER = "e2e"
# A test file's runs, a rough cost for a test the durations file doesn't know (seconds)
DEFAULT_SECONDS = {"plain": 3.0, "browser": 12.0}
# What a fresh process costs a test before it runs: the interpreter, the imports, collecting its file. Each
# run alone is a process of its own (#1117), so a quick test's run is mostly this. Measured: about 0.7 s for
# a unit test, 2.5 s for an integration test, which imports a broker and its fixtures (#1118).
START_SECONDS = 1.5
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
    widened: tuple[str, ...] = ()  # changed lines no rule placed, each of which selected its whole file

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
    """Names a node mentions: names, attributes, arguments and string constants (`usefixtures("x")`)."""
    out: set[str] = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
        elif isinstance(n, ast.arg):
            out.add(n.arg)
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.isidentifier():
            out.add(n.value)
    return frozenset(out)


def _start(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> int:
    return min([node.lineno, *(d.lineno for d in node.decorator_list)])


HOOKS = frozenset(
    {
        "setup_method", "teardown_method", "setup_class", "teardown_class", "setup_module",
        "teardown_module", "setup_function", "teardown_function", "setup", "teardown",
        "setUp", "tearDown", "setUpClass", "tearDownClass", "setUpModule", "tearDownModule",
        "asyncSetUp", "asyncTearDown",
    }
)  # fmt: skip


@dataclass
class Func:
    qualname: str  # "test_x" or "TestC::Inner::test_x"
    name: str
    start: int  # the first decorator's line, or the def's
    end: int
    is_test: bool
    markers: frozenset[str]
    refs: frozenset[str]  # names it mentions, and the arguments it takes (fixtures)
    cls: str | None = None  # the qualified name of its class
    names: frozenset[str] = frozenset()  # what else it is called: a fixture's `name=`
    scope: str | None = None  # "class" or "module" for a setup/teardown hook or an autouse fixture

    @property
    def called(self) -> frozenset[str]:
        """The names a test can reach it by: a renamed fixture is its `name=`, not its def's name."""
        return self.names or frozenset({self.name})


@dataclass
class Cls:
    qual: str
    name: str
    start: int
    end: int
    collected: bool  # pytest collects tests from it
    own: frozenset[int]  # its lines outside its methods and nested classes (a docstring excluded)
    refs: frozenset[str]  # what its own lines mention, or all of it when it isn't collected
    marks: frozenset[str] = frozenset()  # its markers, and its module's
    foreign: bool = False  # a collected class with a base this file doesn't define: pytest finds more
    local_base: bool = False  # another class of this file inherits from it


@dataclass
class Leaf:
    """A module-level statement that is not a def or a class: an assignment, an import, a call."""

    start: int
    end: int
    names: frozenset[str]  # what it binds
    refs: frozenset[str]
    kind: str  # "binds", "all" (pytestmark), "doc" (a docstring) or "other"


@dataclass
class Tree:
    lines: list[str]
    funcs: list[Func]
    classes: list[Cls]
    leaves: list[Leaf]


@dataclass
class Direct:
    """What a set of changed lines touches, before names are followed."""

    quals: set[str] = field(default_factory=set)  # tests whose own lines changed
    classes: set[str] = field(default_factory=set)  # classes all of whose tests are affected
    names: set[str] = field(default_factory=set)  # helpers, fixtures, imports and constants that changed
    module: bool = False  # every test in the file
    widen: list[str] = field(default_factory=list)  # why the whole file is selected, one line each

    def merge(self, other: Direct) -> None:
        self.quals |= other.quals
        self.classes |= other.classes
        self.names |= other.names
        self.module = self.module or other.module
        seen = {w.split(":")[0] for w in self.widen}  # one line, changed and removed, is one reason
        self.widen += [w for w in other.widen if w.split(":")[0] not in seen]


def _is_fixture(d: ast.expr) -> ast.Call | None | bool:
    """A `pytest.fixture` decorator: its call, True for the bare name, or None."""
    target = d.func if isinstance(d, ast.Call) else d
    name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
    if name != "fixture":
        return None
    return d if isinstance(d, ast.Call) else True


def _fixture_traits(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str | None, bool]:
    """A fixture's `name=` and whether it is autouse (anything but a literal False counts as autouse)."""
    name, auto = None, False
    for d in node.decorator_list:
        fx = _is_fixture(d)
        if isinstance(fx, ast.Call):
            for kw in fx.keywords:
                if (
                    kw.arg == "name"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    name = kw.value.value
                elif kw.arg == "autouse":
                    auto = not (isinstance(kw.value, ast.Constant) and kw.value.value is False)
    return name, auto


def _bound(node: ast.stmt) -> set[str]:
    out: set[str] = set()

    def target(t: ast.expr) -> None:
        if isinstance(t, ast.Name):
            out.add(t.id)
        elif isinstance(t, ast.Tuple | ast.List):
            for e in t.elts:
                target(e.value if isinstance(e, ast.Starred) else e)

    if isinstance(node, ast.Assign):
        for t in node.targets:
            target(t)
    elif isinstance(node, ast.AnnAssign | ast.AugAssign):
        target(node.target)
    elif isinstance(node, ast.Import):
        out |= {(a.asname or a.name.split(".")[0]) for a in node.names}
    elif isinstance(node, ast.ImportFrom):
        out |= {(a.asname or a.name) for a in node.names if a.name != "*"}
        if any(a.name == "*" for a in node.names):
            out.add("*")  # binds names we can't see
    return out


def _children(node: ast.stmt) -> list[list[ast.stmt]]:
    """The statement lists inside a compound statement (if, try, with, for, while, match)."""
    out: list[list[ast.stmt]] = []
    for attr in ("body", "orelse", "finalbody"):
        if isinstance(getattr(node, attr, None), list):
            out.append(getattr(node, attr))
    for h in getattr(node, "handlers", []):
        out.append(h.body)
    for c in getattr(node, "cases", []):
        out.append(c.body)
    return out


def _is_docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def scan(text: str, path: str) -> Tree:
    """Every function, class and module-level statement of a test file, wherever pytest finds them."""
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
    # unittest.TestCase subclasses are collected whatever their name; so are their local subclasses
    bases: dict[str, list[str]] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.ClassDef):
            bases[n.name] = [getattr(b, "attr", getattr(b, "id", "")) for b in n.bases]
    unit = {name for name, bs in bases.items() if any(b.endswith("TestCase") for b in bs)}
    while grown := {name for name, bs in bases.items() if name not in unit and unit & set(bs)}:
        unit |= grown
    classdefs: dict[str, ast.ClassDef] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.ClassDef):
            classdefs.setdefault(n.name, n)
    local_bases = {id(a) for cd in classdefs.values() for a in _ancestors(cd, classdefs)[0]}
    out = Tree(text.splitlines(), [], [], [])

    def class_marks(node: ast.ClassDef, marks: set[str]) -> set[str]:
        m = set(marks)
        for d in node.decorator_list:
            m |= _mark_names(d)
        for s in node.body:
            if isinstance(s, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "pytestmark" for t in s.targets
            ):
                m |= _mark_names(s.value)
        return m

    def walk(body: list[ast.stmt], cls: list[ast.ClassDef], marks: set[str], collected: bool) -> None:
        for node in body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                qual = "::".join([*(c.name for c in cls), node.name])
                fx_name, auto = _fixture_traits(node)
                is_test = node.name.startswith("test") and collected and not _is_fixture_any(node)
                m = set(marks)
                for d in node.decorator_list:
                    m |= _mark_names(d)
                scope = None
                if node.name in HOOKS or auto:
                    scope = "class" if cls else "module"
                out.funcs.append(
                    Func(
                        qual, node.name, _start(node), node.end_lineno or node.lineno, is_test,
                        frozenset(m), _refs(node), "::".join(c.name for c in cls) or None,
                        frozenset({fx_name} if fx_name else ()), scope,
                    )
                )  # fmt: skip
            elif isinstance(node, ast.ClassDef):
                m = class_marks(node, marks)
                ok = collected and (node.name.startswith("Test") or node.name in unit)
                qual = "::".join([*(c.name for c in cls), node.name])
                ancestors, foreign = _ancestors(node, classdefs)
                c = _cls(node, qual, ok)
                c.marks, c.foreign = frozenset(m), ok and foreign
                c.local_base = id(node) in local_bases
                out.classes.append(c)
                first = len(out.funcs)
                walk(node.body, [*cls, node], m, ok)
                if ok and ancestors:  # pytest also collects what the class inherits
                    defined = {f.name for f in out.funcs[first:] if f.cls == qual}
                    for a in ancestors:
                        n_funcs, n_classes = len(out.funcs), len(out.classes)
                        walk(a.body, [*cls, node], class_marks(a, m), True)
                        mine = [f for f in out.funcs[n_funcs:] if f.cls == qual and f.name not in defined]
                        defined |= {f.name for f in out.funcs[n_funcs:] if f.cls == qual}
                        del out.funcs[n_funcs:], out.classes[n_classes:]
                        out.funcs += mine
            else:
                kids = _children(node)
                if kids:
                    for k in kids:
                        walk(k, cls, marks, collected)
                elif not cls:
                    names = _bound(node)
                    kind = "binds" if names else "other"
                    if _is_docstring(node):
                        kind = "doc"
                    elif "pytestmark" in names:
                        kind = "all"
                    out.leaves.append(
                        Leaf(node.lineno, node.end_lineno or node.lineno, frozenset(names), _refs(node), kind)
                    )

    walk(tree.body, [], module_marks, True)
    return out


_PLAIN_BASES = frozenset({"object", "ABC", "Generic", "Protocol"})


def _base_name(b: ast.expr) -> str:
    if isinstance(b, ast.Subscript):
        b = b.value
    return b.attr if isinstance(b, ast.Attribute) else getattr(b, "id", "")


def _ancestors(node: ast.ClassDef, classdefs: dict[str, ast.ClassDef]) -> tuple[list[ast.ClassDef], bool]:
    """The classes of this file a class inherits from, in Python's own order (C3), and whether it
    has a base this file doesn't define (imported or computed), whose tests only pytest can name.
    The order matters: the first class to define a name wins, so a diamond's override must come
    before the root it overrides. If the bases have no consistent order, pytest can't build the
    class either; the plain depth-first walk is the fallback."""
    foreign = False

    def local(b: ast.expr) -> ast.ClassDef | None:
        cd = classdefs.get(_base_name(b)) if isinstance(b, ast.Name | ast.Subscript) else None
        return cd if cd is not None and cd is not node else None

    def bases_of(c: ast.ClassDef) -> list[ast.ClassDef]:
        nonlocal foreign
        out = []
        for b in c.bases:
            cd = local(b)
            if cd is not None:
                out.append(cd)
            elif _base_name(b) not in _PLAIN_BASES and not _base_name(b).endswith("TestCase"):
                foreign = True
        return out

    def mro(c: ast.ClassDef, path: tuple[int, ...]) -> list[ast.ClassDef] | None:
        if id(c) in path:
            return None
        parents = bases_of(c)
        seqs: list[list[ast.ClassDef]] = []
        for p in parents:
            m = mro(p, (*path, id(c)))
            if m is None:
                return None
            seqs.append(m)
        seqs.append(list(parents))
        merged = [c]
        while True:
            seqs = [q for q in seqs if q]
            if not seqs:
                return merged
            for q in seqs:
                head = q[0]
                if not any(head in t[1:] for t in seqs):
                    break
            else:
                return None
            merged.append(head)
            seqs = [[x for x in q if x is not head] for q in seqs]

    linear = mro(node, ())
    if linear is not None:
        return linear[1:], foreign
    out: list[ast.ClassDef] = []
    todo = list(node.bases)
    while todo:
        b = todo.pop(0)
        cd = local(b)
        if cd is not None:
            if cd not in out:
                out.append(cd)
                todo[:0] = cd.bases
        elif _base_name(b) not in _PLAIN_BASES and not _base_name(b).endswith("TestCase"):
            foreign = True
    return out, foreign


def _is_fixture_any(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(_is_fixture(d) for d in node.decorator_list)


def _cls(node: ast.ClassDef, qual: str, collected: bool) -> Cls:
    """A class's own lines: all of it but its methods, its nested classes' bodies and its docstring."""
    end = node.end_lineno or node.lineno
    lines = set(range(_start(node), end + 1))
    refs: set[str] = set()
    for d in [*node.decorator_list, *node.bases, *(k.value for k in node.keywords)]:
        refs |= _refs(d)
    skip: list[ast.stmt] = []

    def sweep(body: list[ast.stmt]) -> None:
        for s in body:
            if isinstance(s, ast.FunctionDef | ast.AsyncFunctionDef):
                skip.append(s)
            elif isinstance(s, ast.ClassDef):
                lines.difference_update(
                    range(s.body[0].lineno if s.body else s.lineno, (s.end_lineno or 0) + 1)
                )
            else:
                if _is_docstring(s) and s is node.body[0]:
                    lines.difference_update(range(s.lineno, (s.end_lineno or s.lineno) + 1))
                else:
                    refs.update(_refs(s) if _children(s) == [] else _header_refs(s))
                for k in _children(s):
                    sweep(k)

    sweep(node.body)
    for s in skip:
        lines.difference_update(range(_start(s), (s.end_lineno or s.lineno) + 1))
        if not collected:
            refs |= _refs(s)
    if not collected:
        refs = set(_refs(node))
    return Cls(qual, node.name, _start(node), end, collected, frozenset(lines), frozenset(refs))


def _header_refs(s: ast.stmt) -> set[str]:
    """Names in a compound statement's own expressions (its test, its context managers), not its body."""
    out: set[str] = set()
    for f, v in ast.iter_fields(s):
        if f in ("body", "orelse", "finalbody", "handlers", "cases"):
            continue
        for x in v if isinstance(v, list) else [v]:
            if isinstance(x, ast.AST):
                out |= _refs(x)
    return out


def functions(text: str, path: str) -> list[Func]:
    return scan(text, path).funcs


def _hits(ranges: Iterable[tuple[int, int]], lo: int, hi: int) -> bool:
    return any(a <= hi and lo <= b for a, b in ranges)


def _code(tree: Tree, n: int) -> bool:
    """Whether line n holds code: not blank, not a comment."""
    if not 1 <= n <= len(tree.lines):
        return False
    s = tree.lines[n - 1].strip()
    return bool(s) and not s.startswith("#")


def _direct(tree: Tree, ranges: list[tuple[int, int]]) -> Direct:
    """What the changed lines of one version of a file touch (every rule of the module docstring)."""
    d = Direct()
    placed: set[int] = set()
    for f in tree.funcs:
        if _hits(ranges, f.start, f.end):
            placed.update(range(f.start, f.end + 1))
            if f.is_test:
                d.quals.add(f.qualname)
            else:
                d.names |= f.called
                if f.scope == "class" and f.cls:
                    d.classes.add(f.cls)
                elif f.scope:
                    d.module = d.module or f.scope == "module"
    for c in tree.classes:
        whole = _hits(ranges, c.start, c.end)
        mine = {n for a, b in ranges for n in range(max(a, c.start), min(b, c.end) + 1) if n in c.own}
        own_hit = any(_code(tree, n) for n in mine)
        # a subclass inherits its attributes; its methods are matched one by one when a subclass copies
        # them (`scan`), so only a base's own lines select its subclasses wholesale
        if own_hit if c.local_base else whole:
            d.names.add(c.name)
        if not c.collected:
            if whole:
                placed.update(range(c.start, c.end + 1))
            continue
        placed |= c.own
        anywhere = any(_code(tree, n) for a, b in ranges for n in range(max(a, c.start), min(b, c.end) + 1))
        if own_hit or (c.foreign and anywhere):  # a foreign base's tests may use any of its lines
            d.classes.add(c.qual)
    for lf in tree.leaves:
        if _hits(ranges, lf.start, lf.end):
            placed.update(range(lf.start, lf.end + 1))
            if lf.kind == "all" or "*" in lf.names:
                d.module = True
            elif lf.kind == "binds":
                d.names |= lf.names
            elif lf.kind == "other":
                d.widen.append(f"line {lf.start}: `{tree.lines[lf.start - 1].strip()[:60]}` binds no name")
    for a, b in ranges:
        for n in range(max(a, 1), min(b, len(tree.lines)) + 1):
            if n not in placed and _code(tree, n):
                d.widen.append(f"line {n}: `{tree.lines[n - 1].strip()[:60]}` is placed by no rule")
    return d


def _expand(tree: Tree, d: Direct) -> list[Func]:
    """The tests a Direct affects: follow each changed name through the helpers, fixtures and statements."""
    binders: list[tuple[frozenset[str], frozenset[str]]] = [
        (f.called, f.refs) for f in tree.funcs if not f.is_test
    ]
    binders += [(frozenset({c.name}), c.refs) for c in tree.classes]
    binders += [(lf.names, lf.refs) for lf in tree.leaves if lf.kind == "binds"]
    helpers = set(d.names)
    grew = True
    while grew:  # a helper that uses a changed name has changed too
        grew = False
        for names, refs in binders:
            if refs & helpers and not names <= helpers:
                helpers |= names
                grew = True
    classes = set(d.classes) | {c.qual for c in tree.classes if c.collected and c.refs & helpers}
    module = d.module or bool(d.widen)
    for f in tree.funcs:
        if f.scope and not f.is_test and f.refs & helpers:  # a hook or autouse fixture that uses one
            if f.scope == "class" and f.cls:
                classes.add(f.cls)
            else:
                module = True
    out = []
    for f in tree.funcs:
        if not f.is_test:
            continue
        in_class = f.cls is not None and any(f.cls == c or f.cls.startswith(c + "::") for c in classes)
        if module or in_class or f.qualname in d.quals or f.refs & helpers:
            out.append(f)
    # a class with a base this file doesn't define is selected by its node id, so pytest collects what
    # it inherits; the tests it names itself are inside that node
    foreign = [c for c in tree.classes if c.collected and c.foreign]
    pick = [
        c for c in foreign
        if module or c.qual in classes or any(_under(f.cls, c.qual) for f in out)
    ]  # fmt: skip
    pick = [c for c in pick if not any(_under(c.qual, p.qual, True) for p in pick)]
    if pick:
        out = [f for f in out if not any(_under(f.cls, c.qual) for c in pick)]
        out += [Func(c.qual, c.name, c.start, c.end, True, c.marks, frozenset(), None) for c in pick]
        out.sort(key=lambda f: f.start)
    return out


def _under(qual: str | None, cls: str, strict: bool = False) -> bool:
    """Whether a qualified name is the class or inside it (strict: inside only)."""
    return qual is not None and (qual.startswith(cls + "::") or (not strict and qual == cls))


def _changed_in_file(
    path: str, hunks: Hunks, old: str | None, new: str | None, widened: list[str] | None = None
) -> list[Func]:
    """The tests in one test file this diff adds or changes: those whose lines changed, those a changed
    line can affect (a class's attributes and decorators, a hook, a name they use), and all of them
    when a changed line none of the rules places."""
    if hunks.deleted or new is None:
        return []
    now = scan(new, path)
    d = _direct(now, hunks.added)
    if old is not None and hunks.removed:
        d.merge(_direct(scan(old, path), hunks.removed))  # removed lines, placed by qualified name
    if widened is not None:
        widened += [f"{path} {w}" for w in d.widen]
    return _expand(now, d)


def select(diff: str, old: Mapping[str, str], new: Mapping[str, str]) -> Selection:
    """Node ids of the tests the diff adds or changes (the module's docstring has the rules)."""
    nodes: list[str] = []
    browser: set[str] = set()
    shared: list[str] = []
    widened: list[str] = []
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
        for f in _changed_in_file(path, hunks, old.get(path), new[path], widened):
            if f.markers & EXCLUDED_MARKERS or f.qualname in seen:
                continue
            seen.add(f.qualname)
            node = f"{path}::{f.qualname}"
            nodes.append(node)
            if BROWSER_MARKER in f.markers:
                browser.add(node)
    return Selection(tuple(nodes), frozenset(browser), tuple(shared), tuple(widened))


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
        # alone: every test RUNS times, each run a fresh process; together: RUNS runs of the whole selection,
        # each paying a start-up. Counted without the start-ups, a day of 211 quick tests was planned one
        # runner, for runs that need hours (#1118).
        cost = RUNS * (one_run + START_SECONDS * len(nodes)) + RUNS * (one_run / cores + 10)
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


# ---- the nightly window ---------------------------------------------------------------------

_DAILY = re.compile(r"(\d{1,2}) (\d{1,2}) \* \* \*")
DAY = timedelta(days=1)


def window_start(schedule: str, now: datetime) -> datetime:
    """Where a nightly run's selection starts (DESIGN.md §4.4): the slot before this run's, by its cron line.

    GitHub makes a scheduled run at its slot (`schedule`, the cron line that fired it: `M H * * *`, UTC) or
    later, the run checks out `main` as it was then, and its steps start later still. A window a day back from
    the step's own clock began after the last run's checkout whenever this run started later than that one,
    and what merged in between was in neither night (#1136). From the slot before this run's, every merge is
    in at least one night's selection, and one made during a run's delay is in two. A manual run (`schedule`
    empty) takes the day before `now`. Any other cron line raises SelectError: its period isn't a day.
    """
    if not schedule.strip():
        return now - DAY
    m = _DAILY.fullmatch(schedule.strip())
    if not m or int(m[1]) > 59 or int(m[2]) > 23:
        raise SelectError(f"not a daily cron line: {schedule!r}")
    now = now.astimezone(timezone.utc)
    slot = now.replace(hour=int(m[2]), minute=int(m[1]), second=0, microsecond=0)
    if slot > now:  # a run so late it started after midnight belongs to the day before's slot
        slot -= DAY
    return slot - DAY


# ---- git ------------------------------------------------------------------------------------


def _git(*args: str, root: Path = ROOT) -> str:
    r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise SelectError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.returncode}")
    return r.stdout


def nightly_base(schedule: str, now: datetime, root: Path = ROOT) -> str:
    """The commit a nightly run's selection starts from: HEAD as it was at `window_start`, by commit time (a
    merge's, on `main`). Raises SelectError when no commit is that old."""
    since = window_start(schedule, now).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = _git("rev-list", "-1", f"--before={since}", "HEAD", root=root).strip()
    if not base:
        raise SelectError(f"no commit before {since}: nothing to compare with")
    return base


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
    if sel.widened:
        lines += ["", "A changed line no rule places selects every test in its file:"]
        lines += [f"- {w}" for w in sel.widened]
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
    ap.add_argument(
        "--nightly-base",
        metavar="CRON",
        help="print a nightly run's base commit and stop: CRON is the cron line that fired the run, empty "
        "for a run by hand (window_start)",
    )
    args = ap.parse_args(argv)
    if args.nightly_base is not None:
        try:
            print(nightly_base(args.nightly_base, datetime.now(timezone.utc)))
        except SelectError as e:
            print(f"stress_select: {e}", file=sys.stderr)
            return 2
        return 0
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
