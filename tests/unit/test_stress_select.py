"""Which tests the stress job runs (scripts/stress_select.py, #1112; DESIGN.md §4.4).

Each test names the bug it catches: a flaky test that was added or changed and was not stressed, or a
selection that came out empty and let the job pass. They fail when their rule in `select` is broken.
"""

from __future__ import annotations

import difflib
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import stress_select as ss  # noqa: E402

T = "tests/unit/test_x.py"
BASE = """\
import pytest


def helper(x):
    return x + 1


def test_a():
    assert helper(1) == 2


def test_b():
    assert 1 == 1


def test_c():
    assert helper(2) == 3


@pytest.mark.parametrize("n", [1, 2, 3])
def test_p(n):
    assert n
"""


def diff_of(path: str, old: str | None, new: str | None) -> str:
    """A `git diff -U0` of one file."""
    a = old.splitlines(keepends=True) if old is not None else []
    b = new.splitlines(keepends=True) if new is not None else []
    head = f"diff --git a/{path} b/{path}\n"
    body = list(
        difflib.unified_diff(
            a,
            b,
            "/dev/null" if old is None else f"a/{path}",
            "/dev/null" if new is None else f"b/{path}",
            n=0,
        )
    )
    return head + "".join(line if line.endswith("\n") else line + "\n" for line in body)


def run(old: str | None, new: str | None, path: str = T) -> ss.Selection:
    old_files = {} if old is None else {path: old}
    new_files = {} if new is None else {path: new}
    return ss.select(diff_of(path, old, new), old_files, new_files)


def test_an_added_test_is_selected() -> None:
    """A new test, the one a flaky test hides in, is stressed (without this rule nothing is)."""
    sel = run(BASE, BASE + "\n\ndef test_new():\n    assert True\n")
    assert sel.nodes == (f"{T}::test_new",)


def test_a_whole_new_file_selects_all_its_tests() -> None:
    sel = run(None, BASE)
    assert sel.nodes == (f"{T}::test_a", f"{T}::test_b", f"{T}::test_c", f"{T}::test_p")


def test_a_changed_body_is_selected_and_a_change_elsewhere_in_the_file_is_not() -> None:
    """Only the changed test runs 30 times: a comment in the module header selects nothing."""
    sel = run(BASE, BASE.replace("assert 1 == 1", "assert 2 == 2"))
    assert sel.nodes == (f"{T}::test_b",)
    assert run(BASE, "# a header comment\n" + BASE).nodes == ()
    assert run(BASE, BASE.replace("import pytest", "import pytest\nimport os")).nodes == ()


def test_a_line_removed_from_a_body_selects_the_test_but_a_removed_test_does_not() -> None:
    """The deleted statement changed `test_a`; a deleted `test_b` is gone and can't be run."""
    two = BASE.replace("    assert helper(1) == 2\n", "    y = 2\n    assert helper(1) == 2\n")
    assert run(two, BASE).nodes == (f"{T}::test_a",)
    without_b = BASE.replace("def test_b():\n    assert 1 == 1\n\n\n", "")
    assert run(BASE, without_b).nodes == ()
    assert run(BASE, None).nodes == ()  # the whole file deleted


def test_a_changed_decorator_selects_the_test() -> None:
    sel = run(BASE, BASE.replace("[1, 2, 3]", "[1, 2, 3, 4]"))
    assert sel.nodes == (f"{T}::test_p",)


def test_a_parametrized_test_is_selected_once_with_all_its_cases() -> None:
    """One node id, no `[1]` suffix: pytest runs every case, and no case is stressed on its own."""
    new = BASE.replace("    assert n\n", "    assert n\n    assert n > 0\n")
    sel = run(BASE, new)
    assert sel.nodes == (f"{T}::test_p",)
    assert "[" not in sel.nodes[0]


def test_a_changed_helper_selects_the_tests_that_call_it_not_the_others() -> None:
    sel = run(BASE, BASE.replace("return x + 1", "return 1 + x"))
    assert sel.nodes == (f"{T}::test_a", f"{T}::test_c")


def test_a_helper_that_calls_a_changed_helper_selects_its_callers_too() -> None:
    old = BASE.replace("def test_b", "def wrapper():\n    return helper(0)\n\n\ndef test_b").replace(
        "assert 1 == 1", "assert wrapper() == 1"
    )
    sel = run(old, old.replace("return x + 1", "return 1 + x"))
    assert sel.nodes == (f"{T}::test_a", f"{T}::test_b", f"{T}::test_c")


def test_a_changed_fixture_selects_the_tests_that_take_it() -> None:
    old = BASE.replace("def test_b():", "def test_b(thing):").replace(
        "def helper(x):", "@pytest.fixture\ndef thing():\n    return 1\n\n\ndef helper(x):"
    )
    sel = run(old, old.replace("return 1\n", "return 2\n"))
    assert sel.nodes == (f"{T}::test_b",)


def test_a_test_method_is_named_with_its_class() -> None:
    old = "class TestC:\n    def test_m(self):\n        assert 1\n\n    def test_n(self):\n        assert 1\n"
    sel = run(old, old.replace("assert 1\n\n", "assert 2\n\n"))
    assert sel.nodes == (f"{T}::TestC::test_m",)


def test_a_changed_class_decorator_selects_every_test_in_it() -> None:
    old = "class TestC:\n    def test_m(self):\n        assert 1\n\n    def test_n(self):\n        assert 1\n"
    new = "@pytest.mark.skip\n" + old
    assert run(old, new).nodes == (f"{T}::TestC::test_m", f"{T}::TestC::test_n")


@pytest.mark.parametrize("marker", ["live", "compat", "image", "eval", "perf"])
def test_excluded_markers_stay_out(marker: str) -> None:
    """A live, compat, image, eval or perf test needs what CI hasn't; stressing it would fail the job."""
    on_test = f"import pytest\n\n\n@pytest.mark.{marker}\ndef test_z():\n    assert 1\n"
    on_class = (
        f"import pytest\n\n\n@pytest.mark.{marker}\nclass TestZ:\n    def test_z(self):\n        assert 1\n"
    )
    on_module = f"import pytest\n\npytestmark = pytest.mark.{marker}\n\n\ndef test_z():\n    assert 1\n"
    for text in (on_test, on_class, on_module):
        assert run(None, text).nodes == ()
    assert run(None, "import pytest\n\n\ndef test_z():\n    assert 1\n").nodes == (f"{T}::test_z",)


def test_a_test_in_an_excluded_directory_stays_out_even_without_its_marker() -> None:
    assert run(None, "def test_z():\n    assert 1\n", "tests/live/test_live_z.py").nodes == ()


def test_browser_tests_are_told_apart() -> None:
    text = "import pytest\n\npytestmark = pytest.mark.e2e\n\n\ndef test_ui():\n    assert 1\n"
    sel = run(None, text, "tests/e2e/test_ui.py")
    assert sel.nodes == ("tests/e2e/test_ui.py::test_ui",)
    assert sel.browser == frozenset(sel.nodes)
    assert sel.plain == ()


@pytest.mark.parametrize("path", ["tests/conftest.py", "tests/ui_world.py", "tests/fakes/fake_agent.py"])
def test_a_shared_helper_selects_nothing_by_itself_and_is_listed(path: str) -> None:
    """Changing conftest.py would select a suite's worth of tests; it is listed for the reader instead."""
    sel = run("x = 1\n", "x = 2\n", path)
    assert sel.nodes == ()
    assert sel.shared == (path,)


def test_a_shared_helper_beside_a_test_selects_only_the_test() -> None:
    diff = diff_of("tests/conftest.py", "x = 1\n", "x = 2\n") + diff_of(
        T, BASE, BASE.replace("== 1\n", "== 1  # c\n")
    )
    sel = ss.select(
        diff,
        {"tests/conftest.py": "x = 1\n", T: BASE},
        {"tests/conftest.py": "x = 2\n", T: BASE.replace("== 1\n", "== 1  # c\n")},
    )
    assert sel.nodes == (f"{T}::test_b",)
    assert sel.shared == ("tests/conftest.py",)


def test_a_file_that_is_not_a_test_or_not_python_is_ignored() -> None:
    assert ss.select(diff_of("docs/x.md", "a\n", "b\n"), {}, {}).nodes == ()
    assert ss.select(diff_of("tests/fixtures/payloads/x.json", "{}\n", '{"a": 1}\n'), {}, {}).shared == ()


def test_a_diff_with_no_text_for_its_file_fails_closed() -> None:
    """If the job can't read what changed it must fail, not select nothing and pass."""
    with pytest.raises(ss.SelectError):
        ss.select(diff_of(T, BASE, BASE + "\ndef test_n():\n    pass\n"), {T: BASE}, {})
    with pytest.raises(ss.SelectError):
        ss.select(diff_of(T, BASE, BASE + "\ndef test_n():\n    pass\n"), {}, {T: BASE})


def test_a_test_file_that_does_not_parse_fails_closed() -> None:
    with pytest.raises(ss.SelectError):
        run(BASE, "def test_a(:\n")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=a", "-c", "user.email=a@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def test_an_unreadable_base_fails_closed_and_the_working_tree_is_read(tmp_path: Path) -> None:
    """A base git can't resolve raises; with a real one, a changed and an untracked test file are found."""
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text(BASE)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "one")
    _git(tmp_path, "switch", "-q", "-c", "work")
    with pytest.raises(ss.SelectError):
        ss.selection_from_git("no-such-ref", tmp_path)
    (tmp_path / "tests" / "test_x.py").write_text(BASE.replace("assert 1 == 1", "assert 2 == 2"))
    (tmp_path / "tests" / "test_new.py").write_text("def test_n():\n    assert 1\n")
    sel = ss.selection_from_git("main", tmp_path)
    assert sel.nodes == ("tests/test_new.py::test_n", "tests/test_x.py::test_b")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "two")
    assert ss.selection_from_git("HEAD", tmp_path).nodes == ()  # nothing changed since HEAD
    assert ss.selection_from_git("main", tmp_path).nodes == sel.nodes  # committed or not, the same


def test_shards_keep_every_test_and_a_big_selection_needs_more_than_one() -> None:
    """Sharding spreads tests over runners; it never drops one."""
    nodes = tuple(f"tests/unit/test_big.py::test_{i}" for i in range(60))
    sel = ss.Selection(nodes)
    durations = {n: 30.0 for n in nodes}
    plan = ss.plan_shards(sel, durations)
    assert plan["plain"] > 1
    got = [
        n
        for i in range(1, plan["plain"] + 1)
        for n in ss.shard_nodes(sel, "plain", i, plan["plain"], durations)
    ]
    assert sorted(got) == sorted(nodes)
    assert ss.plan_shards(ss.Selection(nodes[:1]), {}) == {"plain": 1}
    assert ss.plan_shards(ss.Selection(), {}) == {}
