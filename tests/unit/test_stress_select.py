"""Which tests the stress job runs (scripts/stress_select.py, #1112; DESIGN.md §4.4).

Each test names the bug it catches: a flaky test that was added or changed and was not stressed, or a
selection that came out empty and let the job pass. They fail when their rule in `select` is broken.
"""

from __future__ import annotations

import difflib
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import child_env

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


CRON = "37 10 * * *"


def _dec(day: int, hour: int, minute: int) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


@pytest.mark.parametrize(("yesterday_late", "today_late"), [(0, 0), (2, 15), (15, 2), (1, 90), (2, 14 * 60)])
def test_no_merge_falls_between_two_nights_whatever_each_run_is_late(
    yesterday_late: int, today_late: int
) -> None:
    """#1136: GitHub makes a scheduled run at its slot or later, the run checks out `main` then, and its steps
    start later still. A night's window must begin no later than the night before's checkout, or a merge in
    between is in neither night. A window a day back from the step's own clock began after it whenever today's
    run was later than yesterday's. Fails if the window isn't the slot before the run's, by the cron."""
    yesterday_checkout = _dec(3, 10, 37) + timedelta(minutes=yesterday_late)
    today_step = _dec(4, 10, 37) + timedelta(minutes=today_late)  # 14 hours late: past midnight
    start = ss.window_start(CRON, today_step)
    assert start <= yesterday_checkout
    assert start == _dec(3, 10, 37)  # and no earlier: a day, not two


def test_a_run_by_hand_takes_the_day_before_it() -> None:
    now = _dec(4, 15, 0)
    assert ss.window_start("", now) == now - timedelta(days=1)


@pytest.mark.parametrize("cron", ["0 */6 * * *", "37 10 * * 1", "61 10 * * *", "37 24 * * *", "@daily"])
def test_a_schedule_whose_period_is_not_a_day_is_refused(cron: str) -> None:
    """The window is a day because the run is daily; any other cron line fails the job instead of guessing."""
    with pytest.raises(ss.SelectError):
        ss.window_start(cron, _dec(4, 11, 0))


def test_the_nightly_base_is_main_at_the_window_start_by_commit_time(tmp_path: Path) -> None:
    """The base is the last commit made before the window starts, so a merge after the night before's slot is
    in this night's diff; with no commit that old, the job fails instead of selecting nothing."""
    _git(tmp_path, "init", "-q", "-b", "main")
    shas = {}
    for name, when in (("old", "2026-12-03T09:00:00Z"), ("late", "2026-12-03T10:45:00Z")):
        (tmp_path / name).write_text(name)
        env = child_env(tmp_path, GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
        for args in (["add", name], ["commit", "-q", "-m", name]):
            subprocess.run(
                ["git", "-c", "user.name=a", "-c", "user.email=a@example.com", *args],
                cwd=tmp_path,
                env=env,
                check=True,
                capture_output=True,
            )
        shas[name] = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()
    # today's run starts at 10:52, fifteen minutes late: "late" merged after yesterday's 10:37 slot
    assert ss.nightly_base(CRON, _dec(4, 10, 52), tmp_path) == shas["old"]
    with pytest.raises(ss.SelectError, match="no commit before"):
        ss.nightly_base(CRON, _dec(3, 11, 0), tmp_path)  # its window starts on the 2nd: nothing is that old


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


def test_many_quick_tests_need_more_than_one_runner_for_their_process_start_ups() -> None:
    """Every run alone is a fresh process (#1117): 200 tests of 10 ms cost 200 start-ups a run, not 2 s.
    Fails if the plan counts only the tests' own time: it gave a day of 211 quick tests one runner (#1118)."""
    nodes = tuple(f"tests/unit/test_quick.py::test_{i}" for i in range(200))
    plan = ss.plan_shards(ss.Selection(nodes), {n: 0.01 for n in nodes})
    assert plan["plain"] > 1
    alone = ss.RUNS * 200 * ss.START_SECONDS / plan["plain"]  # a runner's start-ups alone
    assert plan["plain"] == ss.MAX_SHARDS or alone <= ss.BUDGET_SECONDS


# ---- a change outside a test's body (#1114 F1, F4, F6) --------------------------------------------


def code(*lines: str) -> str:
    return "\n".join(lines) + "\n"


def names(sel: ss.Selection) -> set[str]:
    return {n.split("::", 1)[1] for n in sel.nodes}


def edit(old: str, a: str, b: str) -> str:
    assert old.count(a) == 1, a
    return old.replace(a, b)


MODULE = """\
import json
import pytest

CASES = [1, 2]
LIMIT = 5


@pytest.mark.parametrize("n", CASES)
def test_cases(n):
    assert n


def test_limit():
    assert LIMIT


def test_plain():
    assert json
    assert True
"""


def test_a_changed_module_constant_selects_the_tests_that_use_it() -> None:
    """A changed `parametrize` list or constant selected nothing, so the job passed with no test run."""
    assert names(run(MODULE, edit(MODULE, "CASES = [1, 2]", "CASES = [1, 2, 3]"))) == {"test_cases"}
    assert names(run(MODULE, edit(MODULE, "LIMIT = 5", "LIMIT = 6"))) == {"test_limit"}


def test_a_changed_constant_reaches_a_test_through_a_helper_and_a_fixture() -> None:
    old = code(
        "X = 1",
        "",
        "",
        "def h():",
        "    return X",
        "",
        "",
        "@pytest.fixture",
        "def fx():",
        "    return h()",
        "",
        "",
        "def test_t(fx):",
        "    assert fx",
        "",
        "",
        "def test_u():",
        "    assert 1",
    )
    assert names(run(old, edit(old, "X = 1", "X = 2"))) == {"test_t"}


def test_a_changed_import_selects_the_tests_that_use_the_name() -> None:
    assert names(run(MODULE, edit(MODULE, "import json", "import json as j"))) == {
        "test_plain"
    }  # json is gone
    added = edit(MODULE, "import pytest", "import pytest\nimport os")
    assert names(run(MODULE, added)) == set()  # nothing uses os
    used = edit(added, "    assert True", "    assert os")
    assert names(run(MODULE, used)) == {"test_plain"}


def test_a_changed_class_attribute_selects_every_test_in_the_class() -> None:
    old = code(
        "class TestC:",
        "    mode = 'a'",
        "",
        "    def test_1(self):",
        "        assert 1",
        "",
        "    def test_2(self):",
        "        assert 2",
        "",
        "",
        "def test_o():",
        "    assert 3",
    )
    assert names(run(old, edit(old, "'a'", "'b'"))) == {"TestC::test_1", "TestC::test_2"}


def test_a_changed_nested_class_header_selects_the_tests_of_the_outer_class_and_the_nested() -> None:
    old = code(
        "class TestC:",
        "    def test_1(self):",
        "        assert 1",
        "",
        "    class TestIn:",
        "        def test_2(self):",
        "            assert 2",
    )
    got = names(run(old, edit(old, "class TestIn:", "class TestIn(object):")))
    assert got == {"TestC::test_1", "TestC::TestIn::test_2"}


def test_a_test_inside_if_try_and_a_nested_class_is_found_and_named() -> None:
    new = """\
import sys

if sys.platform:
    def test_in_if():
        assert 1

try:
    def test_in_try():
        assert 1
except ImportError:
    pass


class TestOuter:
    class TestInner:
        def test_deep(self):
            assert 1
"""
    got = names(run(None, new))
    assert got == {"test_in_if", "test_in_try", "TestOuter::TestInner::test_deep"}


def test_a_unittest_testcase_is_collected_whatever_its_name() -> None:
    new = code(
        "import unittest",
        "",
        "",
        "class Checks(unittest.TestCase):",
        "    def test_a(self):",
        "        self.assertTrue(1)",
        "",
        "",
        "class NotTests:",
        "    def test_b(self):",
        "        pass",
    )
    assert names(run(None, new)) == {"Checks::test_a"}


def test_a_fixture_renamed_with_name_is_found_by_that_name() -> None:
    old = code(
        "import pytest",
        "",
        "",
        '@pytest.fixture(name="world")',
        "def make_world():",
        "    return 1",
        "",
        "",
        "def test_t(world):",
        "    assert world",
        "",
        "",
        "def test_u(make_world):",
        "    assert 1",
    )
    got = names(run(old, edit(old, "return 1\n\n\ndef test_t", "return 2\n\n\ndef test_t")))
    assert got == {"test_t"}


def test_a_removed_class_decorator_selects_the_tests_that_remain() -> None:
    """A change that only deletes lines was placed by the new file alone, so a removed `skip` or
    `parametrize` on a class selected none of its tests."""
    old = code(
        "import pytest",
        "",
        "",
        "@pytest.mark.skip",
        "class TestC:",
        "    def test_1(self):",
        "        assert 1",
        "",
        "    def test_2(self):",
        "        assert 2",
        "",
        "",
        "def test_o():",
        "    assert 3",
    )
    got = names(run(old, edit(old, "@pytest.mark.skip\n", "")))
    assert got == {"TestC::test_1", "TestC::test_2"}


def test_a_removed_class_attribute_selects_the_class() -> None:
    old = code(
        "class TestC:",
        "    mode = 'a'",
        "    other = 1",
        "",
        "    def test_1(self):",
        "        assert 1",
        "",
        "",
        "def test_o():",
        "    assert 3",
    )
    assert names(run(old, edit(old, "    mode = 'a'\n", ""))) == {"TestC::test_1"}


def test_a_changed_autouse_fixture_selects_every_test_in_its_module_or_class() -> None:
    """No test names an autouse fixture, so a change to it selected nothing."""
    old = code(
        "import pytest",
        "",
        "",
        "@pytest.fixture(autouse=True)",
        "def env():",
        "    return 1",
        "",
        "",
        "def test_a():",
        "    assert 1",
        "",
        "",
        "class TestC:",
        "    @pytest.fixture(autouse=True)",
        "    def inner(self):",
        "        return 1",
        "",
        "    def test_b(self):",
        "        assert 1",
        "",
        "",
        "def test_z():",
        "    assert 1",
    )
    assert names(run(old, edit(old, "def env():\n    return 1", "def env():\n    return 2"))) == {
        "test_a", "test_z", "TestC::test_b",
    }  # fmt: skip
    assert names(
        run(old, edit(old, "def inner(self):\n        return 1", "def inner(self):\n        return 2"))
    ) == {"TestC::test_b"}


@pytest.mark.parametrize("hook", ["setup_method", "teardown_method", "setup_class", "setup_module", "setUp"])
def test_a_changed_setup_or_teardown_hook_selects_every_test_in_its_scope(hook: str) -> None:
    arg = "cls" if hook == "setup_class" else "self" if hook != "setup_module" else "mod"
    tail = "def test_o():\n    assert 3\n"
    if hook == "setup_module":
        old = code(
            f"def {hook}({arg}):",
            "    pass",
            "",
            "",
            "class TestC:",
            "    def test_1(self):",
            "        assert 1",
            "",
            "",
            f"{tail}",
        )
        got = names(run(old, edit(old, "    pass", "    x = 1")))
        assert got == {"TestC::test_1", "test_o"}
        return
    old = code(
        "class TestC:",
        f"    def {hook}({arg}):",
        "        pass",
        "",
        "    def test_1(self):",
        "        assert 1",
        "",
        "",
        f"{tail}",
    )
    got = names(run(old, edit(old, "        pass", "        x = 1")))
    assert got == {"TestC::test_1"}


def test_a_helper_a_hook_uses_selects_the_hooks_scope() -> None:
    old = code(
        "def prep():",
        "    return 1",
        "",
        "",
        "class TestC:",
        "    def setup_method(self):",
        "        prep()",
        "",
        "    def test_1(self):",
        "        assert 1",
        "",
        "",
        "def test_o():",
        "    assert 3",
    )
    assert names(run(old, edit(old, "return 1", "return 2"))) == {"TestC::test_1"}


def test_a_changed_line_no_rule_places_selects_the_whole_file_and_says_which() -> None:
    """Fail closed: a module-level call that binds nothing could affect any test."""
    old = code(
        "import sys",
        "",
        "sys.path.insert(0, 'a')",
        "",
        "",
        "def test_a():",
        "    assert 1",
        "",
        "",
        "def test_b():",
        "    assert 2",
    )
    sel = run(old, edit(old, "'a'", "'b'"))
    assert names(sel) == {"test_a", "test_b"}
    assert len(sel.widened) == 1 and "line 3" in sel.widened[0] and T in sel.widened[0]
    assert "line 3" in ss.summary_text(sel, {})


def test_a_changed_blank_line_or_comment_outside_a_body_selects_nothing() -> None:
    assert names(run(BASE, BASE.replace("\n\n\ndef test_b", "\n\n# note\n\ndef test_b"))) == set()
    cls = "class TestC:\n    # x\n    def test_1(self):\n        assert 1\n"
    assert names(run(cls, cls.replace("# x", "# y"))) == set()


def test_an_import_in_a_big_file_selects_only_the_tests_that_use_it() -> None:
    """The real tests/e2e/test_web_ui.py: touching one top import selects its users, not the whole file."""
    path = "tests/e2e/test_web_ui.py"
    old = (ROOT / path).read_text()
    tree = ss.scan(old, path)
    tests = [f for f in tree.funcs if f.is_test]
    for lf in tree.leaves:
        users = {f.qualname for f in tests if f.refs & lf.names}
        if lf.kind == "binds" and lf.names and lf.start == lf.end and 0 < len(users) < len(tests) // 2:
            break
    else:  # the file would have to stop importing anything its tests use
        pytest.fail("no import in the file is used by some tests and not by most")
    lines = old.splitlines(keepends=True)
    lines[lf.start - 1] = lines[lf.start - 1].rstrip("\n") + "  # touched\n"
    assert names(run(old, "".join(lines), path)) == users


# ---- inherited tests (#1114 F9) -------------------------------------------------------------

INHERIT = code(
    "class Base:",
    "    def test_x(self):",
    "        assert 1",
    "",
    "    def test_y(self):",
    "        assert 1",
    "",
    "    def setup_method(self, m):",
    "        self.v = 1",
    "",
    "",
    "class TestDerived(Base):",
    "    def test_own(self):",
    "        assert 1",
    "",
    "",
    "class TestOther:",
    "    def test_z(self):",
    "        assert 1",
)


def test_a_changed_base_test_selects_the_subclass_test_it_inherits_and_no_other() -> None:
    """Pytest collects `TestDerived::test_x`, which has no def of its own; the scan saw only `Base`'s
    uncollected method, so a change to it selected nothing and the job passed."""
    sel = run(
        INHERIT,
        edit(INHERIT, "    def test_x(self):\n        assert 1", "    def test_x(self):\n        assert 2"),
    )
    assert names(sel) == {"TestDerived::test_x"}


def test_a_changed_hook_in_the_subclass_selects_the_inherited_test() -> None:
    """A class whose only test is inherited has a hook that matters; its change selected nothing."""
    old = code(
        "class Base:",
        "    def test_x(self):",
        "        assert 1",
        "",
        "",
        "class TestDerived(Base):",
        "    def setup_method(self, m):",
        "        self.v = 1",
    )
    assert names(run(old, edit(old, "self.v = 1", "self.v = 2"))) == {"TestDerived::test_x"}


def test_a_changed_hook_in_a_base_selects_the_tests_of_its_subclass() -> None:
    """A hook the base defines runs before every test of the subclass."""
    sel = run(INHERIT, edit(INHERIT, "self.v = 1", "self.v = 2"))
    assert names(sel) == {"TestDerived::test_x", "TestDerived::test_y", "TestDerived::test_own"}


def test_inheritance_through_two_levels_reaches_the_last_class() -> None:
    old = code(
        "class Root:",
        "    def test_r(self):",
        "        assert 1",
        "",
        "    def setup_method(self, m):",
        "        self.v = 1",
        "",
        "",
        "class Mid(Root):",
        "    def test_m(self):",
        "        assert 1",
        "",
        "",
        "class TestLeaf(Mid):",
        "    pass",
    )
    assert names(run(old, edit(old, "assert 1\n\n    def setup", "assert 2\n\n    def setup"))) == {
        "TestLeaf::test_r"
    }
    assert names(run(old, edit(old, "self.v = 1", "self.v = 2"))) == {"TestLeaf::test_r", "TestLeaf::test_m"}


def test_a_test_the_subclass_overrides_is_its_own_and_the_base_change_does_not_select_it() -> None:
    old = INHERIT.replace("    def test_own", "    def test_x(self):\n        assert 1\n\n    def test_own")
    sel = run(
        old, edit(old, "    def test_y(self):\n        assert 1", "    def test_y(self):\n        assert 2")
    )
    assert names(sel) == {"TestDerived::test_y"}


FOREIGN = code(
    "from helpers import Base",
    "",
    "",
    "class TestDerived(Base):",
    "    def setup_method(self, m):",
    "        self.v = 1",
    "",
    "    def test_own(self):",
    "        assert 1",
    "",
    "",
    "def test_plain():",
    "    assert 1",
)


def test_a_class_with_an_imported_base_is_selected_by_its_node_id_when_anything_in_it_changes() -> None:
    """Pytest collects what the imported base defines, which the file doesn't show: the class node is the
    only name for it. Its own tests are inside the node, so they are not listed twice."""
    for a, b in (
        ("self.v = 1", "self.v = 2"),
        ("assert 1\n\n\ndef test_plain", "assert 2\n\n\ndef test_plain"),
    ):
        assert names(run(FOREIGN, edit(FOREIGN, a, b))) == {"TestDerived"}
    # a change elsewhere in the file leaves it out
    assert names(
        run(FOREIGN, edit(FOREIGN, "def test_plain():\n    assert 1", "def test_plain():\n    assert 2"))
    ) == {"test_plain"}
    # a file widened by a line no rule places selects the class by node id too
    widened = FOREIGN + "\nprint('x')\n"
    assert names(run(FOREIGN, widened)) == {"TestDerived", "test_plain"}


DIAMOND = code(
    "class Root:",
    "    def test_x(self):",
    "        assert 1",
    "",
    "",
    "class Left(Root):",
    "    pass",
    "",
    "",
    "class Right(Root):",
    "    def test_x(self):",
    "        assert 'right'",
    "",
    "",
    "class TestDerived(Left, Right):",
    "    pass",
)


def test_a_diamond_selects_the_override_pytest_runs_not_the_root_it_replaced() -> None:
    """`TestDerived(Left, Right)` runs Right's `test_x` (C3 order: Derived, Left, Right, Root). A
    depth-first walk copied Root's first, so editing Right's override selected nothing (#1114 F9)."""
    sel = run(DIAMOND, edit(DIAMOND, "assert 'right'", "assert 'changed'"))
    assert names(sel) == {"TestDerived::test_x"}


def test_a_diamond_does_not_select_for_the_root_method_it_is_shadowed_by() -> None:
    """Root's `test_x` is shadowed in `TestDerived`, so changing it selects no test of that class."""
    sel = run(DIAMOND, edit(DIAMOND, "assert 1", "assert 2"))
    assert "TestDerived::test_x" not in names(sel)
