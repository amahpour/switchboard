"""How CI's browser jobs share out the e2e tests across runners (tests/e2e_groups.py, ``--e2e-shard``, #1118).

A runner takes whole groups. A split that dealt out single tests sent a test to one runner and the test that
made its room to the other, and it timed out waiting for the room (``test_call_card_ui.py``). These fail if a
group is split, a test runs on two runners or on none, or the deal depends on the order of collection.
"""

from __future__ import annotations

import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import e2e_groups
import pytest
from conftest import keep_e2e_shard, pytest_configure


class Item:
    """What ``keep_e2e_shard`` reads of a collected test: its file, its name and whether it is marked e2e."""

    def __init__(self, module: str, name: str, *, e2e: bool = True) -> None:
        self.path = Path("tests/e2e") / module
        self.name = name
        self.e2e = e2e

    def get_closest_marker(self, name: str) -> object | None:
        return object() if name == "e2e" and self.e2e else None


def collection() -> list[Item]:
    items = [Item(e2e_groups.WEB_UI, f"test_page_{i}[chromium]") for i in range(30)]
    for module, n in (("test_board_ui.py", 9), ("test_calls_ui.py", 4), ("test_home_ui.py", 4)):
        items += [Item(module, f"test_{module}_{i}[chromium]") for i in range(n)]
    return [*items, Item("test_helpers.py", "test_not_a_browser_test", e2e=False)]


def shard(items: list[Item], k: int, n: int) -> tuple[list[Item], list[Item]]:
    """The tests runner ``k`` of ``n`` keeps, and the ones it deselects."""
    dropped: list[Any] = []
    config = SimpleNamespace(hook=SimpleNamespace(pytest_deselected=lambda items: dropped.extend(items)))
    kept = list(items)
    keep_e2e_shard(config, kept, k, n)  # type: ignore[arg-type]
    return kept, dropped


@pytest.mark.parametrize("n", [1, 2, 3])
def test_every_browser_test_runs_on_exactly_one_runner_with_its_whole_group(n: int) -> None:
    items = collection()
    e2e = [item for item in items if item.e2e]
    runner_of: dict[int, int] = {}
    for k in range(1, n + 1):
        kept, dropped = shard(items, k, n)
        assert len(kept) + len(dropped) == len(items)
        assert items[-1] in kept  # not a browser test: left for -m to deselect, on every runner
        for item in kept:
            if item.e2e:
                assert id(item) not in runner_of, f"{item.name} runs on two runners"
                runner_of[id(item)] = k
    assert {id(item) for item in e2e} == set(runner_of)  # none left out
    groups: dict[str, set[int]] = {}
    for item in e2e:
        groups.setdefault(e2e_groups.group(item.path.name, item.name), set()).add(runner_of[id(item)])
    assert all(len(runners) == 1 for runners in groups.values()), groups  # no group is split


def test_the_deal_balances_the_runners_by_tests_and_ignores_the_order_of_collection() -> None:
    counts = {"test_web_ui.py-0": 63, "test_web_ui.py-1": 68, "test_web_ui.py-2": 57, "test_board_ui.py": 31}
    counts |= {f"test_{i}_ui.py": 1 + i % 13 for i in range(40)}
    for n in (2, 3):
        deal = e2e_groups.deal(counts, n)
        assert set().union(*deal) == set(counts) and sum(map(len, deal)) == len(counts)
        loads = [sum(counts[g] for g in part) for part in deal]
        assert max(loads) - min(loads) <= max(counts.values())  # largest first, each to the lightest runner
        shuffled = list(counts.items())
        random.Random(n).shuffle(shuffled)
        assert e2e_groups.deal(dict(shuffled), n) == deal  # every runner deals the same


def test_the_groups_are_the_modules_and_three_parts_of_the_web_ui_module() -> None:
    assert e2e_groups.group("test_board_ui.py", "test_a[chromium]") == "test_board_ui.py"
    parts = {e2e_groups.group(e2e_groups.WEB_UI, f"test_{i}[chromium]") for i in range(60)}
    assert parts == {"test_web_ui.py-0", "test_web_ui.py-1", "test_web_ui.py-2"}


@pytest.mark.parametrize("text", ["0/2", "3/2", "2", "1/0", "-1/2", "a/b", "1/2/3", ""])
def test_a_shard_that_is_not_k_of_n_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="K/N"):
        e2e_groups.parse_shard(text)


def test_a_shard_is_read_as_k_and_n() -> None:
    assert e2e_groups.parse_shard("2/3") == (2, 3)
    assert e2e_groups.parse_shard(" 1/2 ") == (1, 2)


@pytest.mark.parametrize(("shard", "markexpr"), [("1/2", "not e2e"), ("1/2", ""), ("3/2", "e2e")])
def test_a_wrong_shard_stops_the_run_before_it_collects(shard: str, markexpr: str) -> None:
    """Without ``-m e2e``, or with a K over N, the run stops: it never runs some other part of the tests, or
    all of them, as if it were one runner's part."""
    options = {"e2e_shard": shard, "markexpr": markexpr}
    config = SimpleNamespace(getoption=options.__getitem__, stash=pytest.Stash())
    with pytest.raises(pytest.UsageError):
        pytest_configure(config)  # type: ignore[arg-type]
