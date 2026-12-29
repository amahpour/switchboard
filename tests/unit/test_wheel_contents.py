"""The wheel ships the package, its static files and the hook, and nothing from tests/."""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from switchboard import DIST_NAME

ROOT = Path(__file__).resolve().parents[2]


def test_wheel_contents(tmp_path: Path) -> None:
    pytest.importorskip("hatchling")
    # PEP 517 build_wheel straight from the dev venv: offline, no build isolation.
    r = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, hatchling.build as b; print(b.build_wheel(sys.argv[1]))",
            str(tmp_path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stderr
    [whl] = list(tmp_path.glob(f"{DIST_NAME.replace('-', '_')}-*.whl"))  # switchboard-chat on PyPI (#233)
    names = zipfile.ZipFile(whl).namelist()
    assert "switchboard/__init__.py" in names
    assert "switchboard/broker/hook_replies.py" in names
    assert not [
        n for n in names if n.startswith("switchboard/hook/")
    ]  # the hook script went in 0.38.0 (#385)
    for f in (
        "index.html",
        "login.html",
        "app.js",
        "md.js",
        "pictures.js",
        "style.css",
        "favicon.svg",
        "favicon-32.png",
        "apple-touch-icon.png",
    ):
        assert f"switchboard/web/static/{f}" in names
    assert not [n for n in names if n.startswith("tests/") or "/tests/" in n or "conftest" in n]
    assert not [n for n in names if "codex_trust" in n or n.endswith(".db")]
    entry = next(n for n in names if n.endswith("entry_points.txt"))
    assert "switchboard = switchboard.cli:main" in zipfile.ZipFile(whl).read(entry).decode()
