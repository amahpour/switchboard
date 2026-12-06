"""macOS runs the suite after each merge to main, and in no pull request but one that changes macos.yml
(#1118; CONTRIBUTING.md, "CI")."""

from __future__ import annotations

from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def test_every_pull_request_s_suite_runs_on_linux_alone() -> None:
    """A pull request waited up to 11 minutes for a macOS runner while none of its jobs took more than 5, so
    test.yml, the suite every pull request runs, names no macOS runner. Fails if one comes back into it."""
    assert "macos-" not in (WORKFLOWS / "test.yml").read_text(encoding="utf-8")


def test_every_merge_to_main_gets_its_own_macos_run() -> None:
    """macos.yml runs the suite on macOS for each push to main, and no run cancels another: a concurrency
    group keeps one run waiting and cancels the one before it, so a failure would no longer name the merge
    that caused it. Fails if the trigger or the runner goes, or a group comes in."""
    workflow = (WORKFLOWS / "macos.yml").read_text(encoding="utf-8")
    assert "\non:\n  push:\n    branches: [main]\n" in workflow
    assert "runs-on: macos-latest" in workflow
    assert "concurrency" not in workflow
