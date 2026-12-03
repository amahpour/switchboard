"""A lint for waits that don't wait in the tests (#1112 part 2; DESIGN.md §4.4).

    python3 scripts/wait_lint.py [path ...]     # print the findings under tests/ (or the given files)

`scripts/lint.py` runs it as a third tool beside Ruff and mypy and pins what it finds in
`.lint-baseline.json`, which can only shrink. `check_source` is pure (a path and its text go in,
findings come out), so each rule has a unit test on a small example (tests/unit/test_wait_lint.py).
Standard library only. It reads syntax, not types, so each rule says below where it draws its line,
what it misses and what it flags wrongly. A rule that flags many correct lines is worse than one
that misses a few, so each leans to missing.

Which code: only the files `tests/**/test_*.py`, and in them only a *test function's body*: a
function or method named `test*` at module level or in a class (any class, nested ones too). A nested
`def`, `lambda` or class inside a test is not part of its body (a thread's target or a fake that
sleeps stands for work, not for waiting). Misses: a helper, fixture or fake that a test calls.

`sleep-in-test`: a call to `time.sleep` or `asyncio.sleep` (also `sleep(...)` when the file does
`from time import sleep` / `from asyncio import sleep`) in a test body, awaited or not. Wait for the
event instead: `tests/fakes/waiting.py`'s `wait_for`, or Playwright's `expect`. Misses: `sleep`
under another name (`import time as t`, `getattr`). Flags wrongly: a sleep that is the point of the
test (a test of a rate limit that needs real seconds); it is pinned, not hidden.

`clock-assert`: an `assert` that reads a wall-clock measure. A loaded runner misses any bound on one.
A clock is `time.perf_counter`, `monotonic`, `time`, `process_time` (and their `_ns` forms), or the
bare name when imported from `time`. A *name computed from a clock* is a name assigned, in the same
test, from an expression holding a clock call or an already computed name (`start = time.monotonic()`,
`elapsed = time.monotonic() - start`, `took = elapsed * 1000`), found by repeating over the assignments
until nothing new is found; the value must be arithmetic (`+ - * /`, `round`, `int`, `float`, `abs`,
`max`, `min`) over clock calls and computed names, so a name that went through another call is not one,
and it is by name inside one function, not through attributes. An assert is looked at only where a
`Compare` operand is itself a clock reading, a computed name or arithmetic over them. A test
decorated `@pytest.mark.perf` times on purpose and is skipped. A
*deadline in a wait loop* is not an assert: a name assigned from a clock *plus* something
(`deadline = time.monotonic() + 5`) is a deadline, not a measure, and an `assert` that mentions a
deadline name is left alone, as is any `while` or `if` (only `assert` statements are looked at).
Misses: a measure passed through a function, an attribute or a container, `assert ... < limit` after
`pytest.approx`, and `self.assertLess` calls. Flags wrongly: a timestamp compared as data
(`before = time.time()` ... `assert row.ts >= before`), which is no timing bound but looks like one.

`browser-no-wait`: in `tests/e2e/` only, a call to `.is_visible()` (it answers now and doesn't wait;
`expect(x).to_be_visible()` does, #1045), `.bounding_box()` (a node a redraw can replace is
measured, #388, #646), or `.evaluate()` on a Locator (the same, #388, #646). Layout is read through
the page in one script, with a wait, as #1097's sides test does. `Locator.evaluate` is told from
`page.evaluate` by the receiver: it is a Locator when the receiver's expression holds `locator(`,
`get_by_*`, `.first`, `.last`, `.nth(`, `.filter(` or `query_selector`, or is a name assigned from
one in the same test; `page.evaluate`, `frame.evaluate` and every other receiver are left alone.
Misses: a Locator that arrives through a helper's return value or a parameter (`def f(loc): loc.evaluate`
is not in a test body at all), `evaluate_all`, `inner_text`, `is_hidden`, `is_enabled`. Flags wrongly:
an `is_visible()` that picks a branch (`if x.is_visible(): x.click()`) is no assert, and may be right;
those are pinned.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLOCKS = frozenset(
    {
        "perf_counter",
        "perf_counter_ns",
        "monotonic",
        "monotonic_ns",
        "time",
        "time_ns",
        "process_time",
        "process_time_ns",
    }
)
ROUNDING = frozenset({"round", "int", "float", "abs", "max", "min"})
LOCATOR_HINTS = ("locator", "get_by_", "query_selector")
LOCATOR_ATTRS = frozenset({"first", "last", "nth", "filter"})

SLEEP_MESSAGE = "sleep in a test body: wait for the event (wait_for or expect)"
CLOCK_MESSAGE = "assert on a wall-clock measure: a loaded runner misses the bound"
VISIBLE_MESSAGE = "is_visible() does not wait: use expect(...).to_be_visible() or to_be_hidden()"
BOX_MESSAGE = "bounding_box() measures a node a redraw can replace: read layout in one wait_js script"
EVALUATE_MESSAGE = "Locator.evaluate() measures a node a redraw can replace: read it through the page"


@dataclass(frozen=True)
class Finding:
    row: int
    rule: str
    message: str


def _from_imports(tree: ast.Module) -> dict[str, tuple[str, str]]:
    """`from time import sleep as s` -> {"s": ("time", "sleep")}."""
    names: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in ("time", "asyncio"):
            for alias in node.names:
                names[alias.asname or alias.name] = (node.module, alias.name)
    return names


def _own_nodes(function: ast.AST):
    """The nodes of a function's own body: not those of a nested def, lambda or class."""
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            stack.extend(ast.iter_child_nodes(node))


def _is_perf(function: ast.FunctionDef | ast.AsyncFunctionDef, marks: frozenset[str] = frozenset()) -> bool:
    """`@pytest.mark.perf` (bare or called) times on purpose and is not run by the stress job. Only the
    marker itself counts: `pytest.mark.perf`, or `mark.perf` where the file did `from pytest import mark`;
    a decorator that merely has "perf" in its text does not."""
    for decorator in function.decorator_list:
        node = decorator.func if isinstance(decorator, ast.Call) else decorator
        if not (isinstance(node, ast.Attribute) and node.attr == "perf"):
            continue
        base = node.value
        if isinstance(base, ast.Attribute) and base.attr == "mark":
            if isinstance(base.value, ast.Name) and base.value.id == "pytest":
                return True
        elif isinstance(base, ast.Name) and base.id in marks:
            return True
    return False


def _mark_names(tree: ast.Module) -> frozenset[str]:
    """The names `mark` is imported as: `from pytest import mark as m` -> {"m"}."""
    return frozenset(
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "pytest"
        for alias in node.names
        if alias.name == "mark"
    )


def _test_functions(tree: ast.AST):
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test"):
            yield node
        elif isinstance(node, ast.ClassDef | ast.If | ast.Try | ast.With):
            yield from _test_functions(node)


def _module_and_attr(call: ast.Call, imported: dict[str, tuple[str, str]]) -> tuple[str, str] | None:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        if func.value.id in ("time", "asyncio"):
            return func.value.id, func.attr
    if isinstance(func, ast.Name) and func.id in imported:
        return imported[func.id]
    return None


def _is_clock(node: ast.AST, imported: dict[str, tuple[str, str]]) -> bool:
    if not isinstance(node, ast.Call):
        return False
    pair = _module_and_attr(node, imported)
    return pair is not None and pair[0] == "time" and pair[1] in CLOCKS


def _targets(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AnnAssign | ast.AugAssign):
        targets = [node.target]
    else:
        return []
    names: list[str] = []
    for target in targets:
        for part in ast.walk(target):
            if isinstance(part, ast.Name):
                names.append(part.id)
    return names


def _value(node: ast.AST) -> ast.AST | None:
    if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
        return node.value
    return None


def _clocky(node: ast.AST, measures: set[str], imported: dict[str, tuple[str, str]]) -> bool:
    """Is this expression a clock reading, a computed name, or plain arithmetic over those."""
    if _is_clock(node, imported):
        return True
    if isinstance(node, ast.Name):
        return node.id in measures
    if isinstance(node, ast.BinOp):
        return _clocky(node.left, measures, imported) or _clocky(node.right, measures, imported)
    if isinstance(node, ast.UnaryOp):
        return _clocky(node.operand, measures, imported)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ROUNDING:
        return any(_clocky(a, measures, imported) for a in node.args)
    return False


def _clock_names(function: ast.AST, imported: dict[str, tuple[str, str]]) -> tuple[set[str], set[str]]:
    """(measures, deadlines): names computed from a clock in this function."""
    assigns = [n for n in _own_nodes(function) if _value(n) is not None]
    measures: set[str] = set()
    deadlines: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in assigns:
            value = _value(node)
            assert value is not None
            if not _clocky(value, measures, imported):
                continue
            is_deadline = (
                isinstance(value, ast.BinOp)
                and isinstance(value.op, ast.Add)
                and any(_is_clock(side, imported) for side in (value.left, value.right))
            )
            for name in _targets(node):
                bucket = deadlines if is_deadline else measures
                if name not in bucket and name not in deadlines | measures:
                    bucket.add(name)
                    changed = True
    return measures, deadlines


def _is_locator_expr(node: ast.AST, locator_names: set[str]) -> bool:
    for part in ast.walk(node):
        if isinstance(part, ast.Attribute) and (
            part.attr in LOCATOR_ATTRS or any(h in part.attr for h in LOCATOR_HINTS)
        ):
            return True
        if isinstance(part, ast.Name) and part.id in locator_names:
            return True
    return False


def _locator_names(function: ast.AST) -> set[str]:
    names: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in _own_nodes(function):
            value = _value(node)
            if value is None or not _is_locator_expr(value, names):
                continue
            for name in _targets(node):
                if name not in names:
                    names.add(name)
                    changed = True
    return names


def check_source(path: str, source: str) -> list[Finding]:
    """Every finding in one file; `path` (relative, with `/`) says which rules apply."""
    parts = Path(path).parts
    if "tests" not in parts or not Path(path).name.startswith("test_"):
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError as error:
        raise SyntaxError(f"{path}: the wait lint can't parse it: {error}") from error
    marks = _mark_names(tree)
    imported = _from_imports(tree)
    browser = "e2e" in parts
    found: list[Finding] = []
    for function in _test_functions(tree):
        if _is_perf(function, marks):
            continue
        measures, deadlines = _clock_names(function, imported)
        locators = _locator_names(function) if browser else set()
        for node in _own_nodes(function):
            if isinstance(node, ast.Call):
                pair = _module_and_attr(node, imported)
                if pair is not None and pair[1] == "sleep":
                    found.append(Finding(node.lineno, "sleep-in-test", SLEEP_MESSAGE))
                func = node.func
                if browser and isinstance(func, ast.Attribute):
                    if func.attr == "is_visible":
                        found.append(Finding(node.lineno, "browser-no-wait", VISIBLE_MESSAGE))
                    elif func.attr == "bounding_box":
                        found.append(Finding(node.lineno, "browser-no-wait", BOX_MESSAGE))
                    elif func.attr == "evaluate" and _is_locator_expr(func.value, locators):
                        found.append(Finding(node.lineno, "browser-no-wait", EVALUATE_MESSAGE))
            elif isinstance(node, ast.Assert):
                names = {p.id for p in ast.walk(node.test) if isinstance(p, ast.Name)}
                if names & deadlines:
                    continue
                compares = [c for c in ast.walk(node.test) if isinstance(c, ast.Compare)]
                operands = [o for c in compares for o in (c.left, *c.comparators)]
                if any(_clocky(o, measures, imported) for o in operands):
                    found.append(Finding(node.lineno, "clock-assert", CLOCK_MESSAGE))
    return sorted(found, key=lambda f: (f.row, f.rule))


def scan(paths: list[str] | None = None) -> list[tuple[str, Finding]]:
    """(path, finding) for the given files, or every test file under tests/."""
    files = paths or sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests").rglob("test_*.py"))
    return [(p, f) for p in files for f in check_source(p, (ROOT / p).read_text())]


def main() -> int:
    rows = scan(sys.argv[1:] or None)
    for path, finding in rows:
        print(f"{path}:{finding.row}: {finding.rule}: {finding.message}")
    return 1 if rows else 0


if __name__ == "__main__":
    sys.exit(main())
