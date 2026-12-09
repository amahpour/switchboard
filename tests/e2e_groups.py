"""How the browser tests (tests/e2e, marker ``e2e``) are grouped and shared out (#1118).

Under ``-m e2e -n N`` each group runs whole, in order, on one xdist worker (tests/conftest.py): a module's
tests share the module's world, and some open a room an earlier test made. ``test_web_ui.py``, the large
module, is three groups by a hash of the test's name, so three workers share it.

CI's browser jobs split the tests across runners as well (``--e2e-shard K/N``), and a runner takes whole
groups, never part of one: a split that dealt out single tests sent a test to one runner and the test that
made its room to the other (``test_call_card_ui.py``, #1118). The groups are dealt by their number of tests,
the largest first to the runner with the fewest, so no durations file has to be kept for them.
"""

from __future__ import annotations

import re
import zlib
from collections.abc import Mapping

WEB_UI = "test_web_ui.py"
WEB_UI_GROUPS = 3
_SHARD = re.compile(r"([1-9][0-9]*)/([1-9][0-9]*)")


def group(module: str, test: str) -> str:
    """The group of the test named ``test`` in the module file ``module``: the module itself, or for
    ``test_web_ui.py`` one of its three parts."""
    if module == WEB_UI:
        return f"{module}-{zlib.crc32(test.encode('utf-8')) % WEB_UI_GROUPS}"
    return module


def parse_shard(text: str) -> tuple[int, int]:
    """``"K/N"``, with 1 <= K <= N, as ``(K, N)``. Anything else raises ``ValueError``."""
    m = _SHARD.fullmatch(text.strip())
    if m is None or int(m[1]) > int(m[2]):
        raise ValueError(f"--e2e-shard takes K/N with 1 <= K <= N, not {text!r}")
    return int(m[1]), int(m[2])


def deal(counts: Mapping[str, int], shards: int) -> list[set[str]]:
    """Every group in ``counts`` (its number of tests) dealt to exactly one of ``shards`` runners: the
    largest group first, each to the runner with the fewest tests so far (the lower index on a tie), groups
    of the same size in name order. Every runner computes the same deal from the same collection."""
    out: list[set[str]] = [set() for _ in range(shards)]
    load = [0] * shards
    for name, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        i = load.index(min(load))
        out[i].add(name)
        load[i] += n
    return out
