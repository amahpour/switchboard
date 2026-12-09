"""The lint for waits that don't wait (scripts/wait_lint.py, #1112; DESIGN.md §4.4).

Each rule has an example it must catch, and one it must leave alone: a rule that flags correct lines is
worse than one that misses a few. The baseline tests check how scripts/lint.py pins and shrinks.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import lint  # noqa: E402
import wait_lint as wl  # noqa: E402

UNIT = "tests/unit/test_x.py"
E2E = "tests/e2e/test_x.py"


def rules(source: str, path: str = UNIT) -> list[str]:
    return [f.rule for f in wl.check_source(path, source)]


def test_sleep_in_a_test_body_is_found() -> None:
    """A test that sleeps for 'by now' passes on an idle machine and fails under load (#97, #310)."""
    src = "import time\ndef test_a():\n    time.sleep(1)\n"
    assert rules(src) == ["sleep-in-test"]
    assert rules("import asyncio\nasync def test_a():\n    await asyncio.sleep(0.1)\n") == ["sleep-in-test"]
    assert rules("from time import sleep as nap\nclass TestA:\n    def test_a(self):\n        nap(1)\n") == [
        "sleep-in-test"
    ]


def test_a_sleep_outside_a_test_body_is_left_alone() -> None:
    """A fake or a nested worker that sleeps stands for work; a helper is not a test body."""
    src = (
        "import time\n"
        "def helper():\n    time.sleep(1)\n"
        "def test_a():\n    def worker():\n        time.sleep(1)\n    f = lambda: time.sleep(1)\n"
    )
    assert rules(src) == []
    assert rules("import time\ndef test_a():\n    time.sleep(1)\n", "tests/fakes/fake_agent.py") == []


def test_an_assert_on_elapsed_time_is_found() -> None:
    """A loaded runner misses a bound on a wall-clock measure (#264, #779, #945, #994)."""
    direct = "import time\ndef test_a():\n    t = time.monotonic()\n    assert time.monotonic() - t < 1\n"
    assert rules(direct) == ["clock-assert"]
    computed = (
        "import time\ndef test_a():\n    t = time.perf_counter()\n    took = time.perf_counter() - t\n"
        "    ms = round(took * 1000)\n    assert ms < 50\n"
    )
    assert rules(computed) == ["clock-assert"]
    imported = (
        "from time import monotonic\ndef test_a():\n    s = monotonic()\n    assert monotonic() - s < 1\n"
    )
    assert rules(imported) == ["clock-assert"]


def test_a_deadline_in_a_wait_loop_is_not_an_assert() -> None:
    """`deadline = clock + n` and a loop on it wait; a name that went through a call is no measure."""
    src = (
        "import time\ndef test_a():\n    deadline = time.monotonic() + 5\n"
        "    while time.monotonic() < deadline:\n        pass\n    assert time.monotonic() < deadline\n"
        "    t = time.monotonic()\n    seen = fetch(t)\n    assert seen < 3\n    assert 1 < 2\n"
        "    assert {x - 1 for x in t}\n"
    )
    assert rules(src) == []
    perf = "import time\n@pytest.mark.perf\ndef test_a():\n    t = time.time()\n"
    assert rules(perf + "    assert time.time() - t < 1\n") == []


def test_browser_calls_that_do_not_wait_are_found_in_e2e_only() -> None:
    """is_visible() answers now (#1045); bounding_box() and Locator.evaluate() measure a node a redraw
    can replace (#388, #646)."""
    src = (
        "def test_a(page):\n    assert page.locator('#a').is_visible()\n"
        "    box = page.locator('#b').bounding_box()\n"
        "    el = page.get_by_role('x')\n    el.evaluate('e => e.scrollTop')\n"
        "    page.locator('#c').first.evaluate('e => 1')\n"
    )
    assert rules(src, E2E) == ["browser-no-wait"] * 4
    assert rules(src) == []


def test_page_evaluate_is_not_a_locator_evaluate() -> None:
    """One script through the page, with a wait, is what the rule asks for."""
    src = "def test_a(page):\n    page.evaluate('1')\n    frame = page.frame('f')\n    frame.evaluate('2')\n"
    assert rules(src, E2E) == []


def test_rows_pin_by_source_and_the_baseline_only_shrinks(tmp_path: Path, monkeypatch) -> None:
    """The lint pins a finding by path, rule, message and the line's hash, and a baseline that grows
    over the base's fails; a tool the base doesn't list yet (a new rule) may pin its first rows."""
    row = ["tests/unit/test_x.py", "sleep-in-test", wl.SLEEP_MESSAGE, "0" * 16]
    pinned = tmp_path / ".lint-baseline.json"
    pinned.write_text(json.dumps({"ruff": [], "mypy": [], "waits": [row]}))
    monkeypatch.setattr(lint, "BASELINE", pinned)
    actual = {"ruff": [], "mypy": [], "waits": [row]}

    class Old:
        def __init__(self, returncode: int, stdout: str) -> None:
            self.returncode, self.stdout = returncode, stdout

    def base(content: dict | None):
        return lambda *a, **k: Old(0, json.dumps(content)) if content is not None else Old(1, "")

    monkeypatch.setattr(lint, "run", base({"ruff": [], "mypy": []}))  # the rule lands
    assert lint.compare(actual, "base")
    monkeypatch.setattr(lint, "run", base({"ruff": [], "mypy": [], "waits": []}))  # then it may not grow
    assert not lint.compare(actual, "base")
    monkeypatch.setattr(lint, "run", base({"ruff": [], "mypy": [], "waits": [row, row]}))  # and may shrink
    assert lint.compare(actual, "base")
    new = {"ruff": [], "mypy": [], "waits": [row, [*row[:3], "1" * 16]]}  # a finding not pinned fails
    assert not lint.compare(new, "base")


def test_the_checked_in_baseline_lists_every_tool() -> None:
    """The file pins the three tools by name, so a rule that lands has a list to shrink."""
    pinned = json.loads((ROOT / ".lint-baseline.json").read_text())
    assert sorted(pinned) == ["mypy", "ruff", "waits"]
    assert wl.scan(["tests/unit/test_wait_lint.py"]) == []


def test_only_the_perf_marker_exempts_a_test() -> None:
    """The exemption matched "perf" anywhere in a decorator's text, so `parametrize("performance", ...)`
    turned every rule off for its test (#1116 F2). Only `pytest.mark.perf`, bare or called, or `mark.perf`
    after `from pytest import mark`, is the marker."""
    body = "def test_a():\n    time.sleep(1)\n"
    head = "import time\nimport pytest\n"
    for deco in ('@pytest.mark.parametrize("performance", [1])', "@performance_check", "@perf", "@x.perf"):
        assert rules(f"{head}{deco}\n{body}") == ["sleep-in-test"], deco
    for deco in ("@pytest.mark.perf", "@pytest.mark.perf(reason='x')"):
        assert rules(f"{head}{deco}\n{body}") == [], deco
    aliased = "import time\nfrom pytest import mark as m\n@m.perf\n" + body
    assert rules(aliased) == []
    assert rules("import time\nfrom pytest import mark\n@mark.perf()\n" + body) == []
    assert rules("import time\n@mark.perf\n" + body) == ["sleep-in-test"]  # no import: not pytest's


def test_an_unparsable_test_file_fails_naming_its_path() -> None:
    """A bare SyntaxError said nothing about which file (#1116)."""
    with pytest.raises(SyntaxError, match="tests/unit/test_x.py"):
        wl.check_source(UNIT, "def test_a(:\n")


def test_a_pinned_row_with_no_finding_is_stale_and_fails(tmp_path: Path, monkeypatch, capsys) -> None:
    """A fixed line whose row stays could let the same line come back unnoticed, so the baseline can only
    shrink for real: a row without a finding fails as STALE, counted as a multiset (#1116 F1)."""
    row = ["tests/unit/test_x.py", "sleep-in-test", wl.SLEEP_MESSAGE, "0" * 16]
    pinned = tmp_path / ".lint-baseline.json"
    monkeypatch.setattr(lint, "BASELINE", pinned)

    class Old:
        returncode, stdout = 1, ""

    monkeypatch.setattr(lint, "run", lambda *a, **k: Old())
    pinned.write_text(json.dumps({"ruff": [], "mypy": [], "waits": [row]}))
    assert not lint.compare({"ruff": [], "mypy": [], "waits": []}, "base")
    assert "STALE tests/unit/test_x.py sleep-in-test" in capsys.readouterr().out
    pinned.write_text(json.dumps({"ruff": [], "mypy": [], "waits": [row, row]}))
    assert not lint.compare({"ruff": [], "mypy": [], "waits": [row]}, "base")
    out = capsys.readouterr().out
    assert out.count("STALE") == 1
    assert lint.compare({"ruff": [], "mypy": [], "waits": [row, row]}, "base")
