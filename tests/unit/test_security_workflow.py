"""Security scans report after each merge to main, in no pull request, without changing the existing CI gate
(#1118)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_security_workflow_reports_every_layer_without_upload_or_gate() -> None:
    """Findings must be downloadable while code scanning and CI requirements stay untouched."""
    workflow = (ROOT / ".github/workflows/security.yml").read_text()
    assert "push:" in workflow and "main" in workflow
    assert "security-events: write" not in workflow
    assert "upload-sarif" not in workflow
    assert "upload: never" in workflow
    assert "security-extended" in workflow
    for layer in ("codeql", "bandit", "dependencies", "image", "zizmor", "gitleaks"):
        assert f"  {layer}:" in workflow
    assert workflow.count("actions/upload-artifact@") >= 6
    assert "continue-on-error: true" in workflow
    assert "ci_scope.py" in workflow
    codeql_config = (ROOT / ".github/codeql/codeql-config.yml").read_text()
    assert "web/static/vendor/mermaid" in codeql_config
    aggregate = (ROOT / ".github/workflows/test.yml").read_text().split("\n  ci:\n", 1)[1]
    assert "security" not in aggregate


def test_local_fast_scan_is_named_in_the_workflow_docs() -> None:
    """An agent can run the same quick checks before opening a PR."""
    command = "python scripts/security_scan.py"
    assert (ROOT / "scripts/security_scan.py").is_file()
    for name in ("CLAUDE.md", ".claude/skills/work-on-an-issue/SKILL.md", "CONTRIBUTING.md"):
        assert command in (ROOT / name).read_text()


def test_the_library_scan_needs_no_virtual_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without --disable-pip, pip-audit makes a virtual environment before it reads the pinned list, and on a
    Mac whose ensurepip crashes the scan ended in a missing pip-audit.json. Fails if the flag goes, or if
    --no-deps does, which pip-audit needs beside it for a list without hashes."""
    spec = importlib.util.spec_from_file_location("security_scan", ROOT / "scripts/security_scan.py")
    assert spec is not None and spec.loader is not None
    scan = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scan)
    asked: list[tuple[str, ...]] = []

    def tool(name: str, *args: str) -> subprocess.CompletedProcess[str]:
        asked.append((name, *args))
        row: dict[str, Any] = {"name": "left-pad", "version": "1", "vulns": [{"id": "A"}, {"id": "B"}]}
        Path(args[args.index("--output") + 1]).write_text(json.dumps({"dependencies": [row]}))
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(scan, "tool", tool)
    monkeypatch.setattr(scan, "mermaid_osv", lambda out: "Mermaid")
    assert scan.dependencies(tmp_path)[0] == "pip-audit: 2 advisory/advisories in 1 locked packages"
    assert len(asked) == 1 and asked[0][0] == "pip-audit"
    assert {"--disable-pip", "--no-deps"} <= set(asked[0])


def test_security_reports_run_after_each_merge_to_main_and_in_no_pull_request() -> None:
    """Nine jobs asked for a runner at the start of every pull request, on an account that runs 20 at once,
    and a long test job waiting behind them stretched the run (#1118); nothing in review reads the reports.
    They run for each push to main and by hand, with no concurrency group: a group keeps one run waiting and
    cancels the one before it, so a merge could go unscanned. Fails if a pull_request trigger or a group
    comes back."""
    workflow = (ROOT / ".github/workflows/security.yml").read_text()
    assert "\non:\n  push:\n    branches: [main]\n  workflow_dispatch:\n" in workflow
    assert "pull_request" not in workflow.split("\njobs:\n", 1)[0].split("\nname:", 1)[1]
    assert "\nconcurrency:" not in workflow


def test_the_ported_areas_run_only_inside_the_whole_suite_on_postgres() -> None:
    """The job that ran the tests marked `postgres` on Postgres ran nothing the `postgres-suite` job does
    not: every one of them is in the default run, which that job makes on Postgres (the same URL, the
    `store_on` fixture's Postgres case), and the job was not in the `ci` aggregate. Two runners for one
    set of tests went against the 20-runner limit (#1118). Fails if the job comes back."""
    workflow = (ROOT / ".github/workflows/test.yml").read_text()
    assert "\n  postgres:\n" not in workflow
    assert "-m postgres" not in workflow
    assert "\n  postgres-suite:\n" in workflow
