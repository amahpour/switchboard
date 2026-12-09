"""docs/media/ui_shots.py's halves (#1118): CI's screenshots job runs a full run as two processes side by
side, ``--part 1/2`` and ``--part 2/2``, each in worlds of its own.

The script is run by hand and by CI, never under pytest, so it is loaded here as a file: nothing is shot, no
broker starts and no browser opens."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "docs" / "media" / "ui_shots.py"
spec = importlib.util.spec_from_file_location("ui_shots_for_parts", SCRIPT)
assert spec and spec.loader
ui_shots = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ui_shots)


def test_the_two_halves_are_the_full_run_each_shot_once_in_its_order() -> None:
    """Fails if a shot is in neither half or in both (CI would skip it, or shoot it twice), or if a half runs
    its shots out of the full run's order, which a shot that makes a room of its own depends on."""
    full = ui_shots.shots_for(None)
    first, second = ui_shots.shots_for("1/2"), ui_shots.shots_for("2/2")
    assert first and second
    assert first + second == full
    shots = [fn for _, fn in full]
    assert len({id(fn) for fn in shots}) == len(shots), "a shot is in a full run twice"
    assert second[0][1] is ui_shots.SECOND_HALF


def test_a_half_starts_only_the_worlds_its_shots_are_given() -> None:
    """Fails if a half starts a world none of its shots uses (time for nothing), or misses one it needs. The
    hosted brokers each belong to one half; the seeded desktop world is started fresh in both."""
    first = ui_shots.worlds_for(ui_shots.shots_for("1/2"))
    second = ui_shots.worlds_for(ui_shots.shots_for("2/2"))
    assert first == ["world"]
    assert second[0] == "world" and len(second) == len(set(second))
    assert set(ui_shots.worlds_for(ui_shots.shots_for(None))) == set(first) | set(second)
    for needs, _ in ui_shots.shots_for("2/2"):
        assert set(needs) <= set(second)


def test_an_unknown_part_is_refused() -> None:
    with pytest.raises(ValueError, match="--part"):
        ui_shots.shots_for("3/2")
