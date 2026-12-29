""".github/scripts/release.py: the release a release PR carries (issues #33, #46)."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "release.py"
spec = importlib.util.spec_from_file_location("release_script", SCRIPT)
assert spec and spec.loader
rel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rel)


@pytest.mark.parametrize(
    "title",
    [
        "feat: tab icon (#31)",
        "fix(cli): colour only on a terminal",
        "ci!: drop py3.12",
        "docs: typo",
        "chore(deps): bump uv",
        "release: v0.7.0",
    ],
)
def test_good_titles(title: str) -> None:
    assert rel.check_title(title) is None
    assert rel.main(["--check-title", title]) == 0


@pytest.mark.parametrize(
    "title",
    [
        "Add a tab icon",
        "feat:no space",
        "feature: x",
        "Fix: capital",
        "feat(CLI): x",
        "",
        "release: 0.7.0",
        "release: v0.7",
        "release: next",
    ],
)
def test_bad_titles(title: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert rel.check_title(title)
    assert rel.main(["--check-title", title]) == 1
    assert "PR title" in capsys.readouterr().err


def test_every_merge_is_at_least_a_patch() -> None:
    assert rel.bump_kind([("docs: typo", "")]) == "patch"
    assert rel.bump_kind([("not conventional at all", "")]) == "patch"
    assert rel.bump_kind([("fix: x", ""), ("feat(web): y", "")]) == "minor"
    assert rel.bump_kind([("fix!: drop an option", "")]) == "minor"
    assert rel.bump_kind([("refactor: z", "BREAKING CHANGE: the old flag is gone")]) == "minor"
    assert rel.bump_kind([("release: v0.4.1", "")]) is None  # the release commit itself
    assert rel.bump_kind([]) is None


def test_next_version() -> None:
    assert rel.next_version("0.4.0", "patch") == "0.4.1"
    assert rel.next_version("0.4.9", "minor") == "0.5.0"
    assert rel.next_version("0.4.0", "minor", breaking_major=True) == "0.5.0"  # below 1.0: a minor
    assert rel.next_version("1.2.3", "minor", breaking_major=True) == "2.0.0"
    assert rel.next_version("0.58.0", "patch", force_major=True) == "1.0.0"  # a deliberate major
    assert rel.next_version("1.2.3", "patch", force_major=True) == "2.0.0"
    assert rel.next_version("1.2.3", "patch") == "1.2.4"  # without it, nothing changes


CHANGELOG = (
    "# Changelog\n\n## Unreleased\n\nIntro.\n\n### Added\n\n- A thing.\n\n## 0.4.0 (2026-09-28)\n\nOld.\n"
)


def test_cut_changelog_gathers_the_notes_above_the_last_release() -> None:
    # an old-style Unreleased section is gathered, and goes
    text, notes = rel.cut_changelog(CHANGELOG, "0.4.1", "2026-09-29", [], ["fix: x"])
    assert notes == "Intro.\n\n### Added\n\n- A thing.\n"
    assert text == (
        "# Changelog\n\n## 0.4.1 (2026-09-29)\n\nIntro.\n\n### Added\n\n- A thing.\n\n"
        "## 0.4.0 (2026-09-28)\n\nOld.\n"
    )
    # notes files (changes/*.md) go in above the last release
    text2, notes2 = rel.cut_changelog(text, "0.4.2", "2026-09-30", ["### Fixed\n\n- B.\n"], ["fix: b (#34)"])
    assert notes2 == "### Fixed\n\n- B.\n"
    assert text2.startswith(
        "# Changelog\n\n## 0.4.2 (2026-09-30)\n\n### Fixed\n\n- B.\n\n## 0.4.1 (2026-09-29)"
    )
    # no notes at all: the commits' titles are the notes
    text3, notes3 = rel.cut_changelog(text2, "0.4.3", "2026-09-30", [], ["docs: typo (#33)"])
    assert notes3 == "- docs: typo (#33)\n"
    assert text3.startswith("# Changelog\n\n## 0.4.3 (2026-09-30)\n\n- docs: typo (#33)\n\n## 0.4.2")
    # a first release goes at the end of the preamble
    first, _ = rel.cut_changelog("# Changelog\n\nIntro.\n", "1.0.0", "d", ["- One.\n"], [])
    assert first == "# Changelog\n\nIntro.\n\n## 1.0.0 (d)\n\n- One.\n"
    with pytest.raises(SystemExit):  # never a second section for the same version
        rel.cut_changelog(text3, "0.4.3", "2026-10-01", [], [])


def test_gather_notes_puts_each_heading_once_in_order() -> None:
    a = "The big one.\n\n### Fixed\n\n- A fix.\n\n### Added\n\n- A feature.\n"
    b = "### Added\n\n- Another feature.\n- And a third.\n\n### Deprecated\n\n- Old flag.\n"
    c = "### Fixed\n\nA paragraph, not a bullet.\n"
    assert rel.gather_notes(["", a, b, "\n", c]) == (
        "The big one.\n\n"
        "### Added\n\n- A feature.\n- Another feature.\n- And a third.\n\n"  # one list across files
        "### Fixed\n\n- A fix.\n\nA paragraph, not a bullet.\n\n"  # HEADING_ORDER first...
        "### Deprecated\n\n- Old flag."
    )  # ...then the rest, as seen
    assert rel.gather_notes(["### Fixed\n\n", "  \n"]) == ""  # empty files and headings add nothing
    assert rel.is_release_file("changes/a.md") and rel.is_release_file("uv.lock")
    assert not rel.is_release_file("changes/a.txt") and not rel.is_release_file("src/switchboard/cli.py")


def test_update_pins() -> None:
    text = "uv tool install git+https://github.com/amahpour/switchboard@v0.4.0   # comment\n"
    assert rel.update_pins(text, "0.4.1") == text.replace("@v0.4.0", "@v0.4.1")
    assert rel.update_pins("git+https://github.com/other/switchboard@v0.4.0", "9.9.9").endswith("@v0.4.0")
    # the image (issue #34): the examples and docs/DEPLOY.md name a release, never :latest
    image = "    image: ghcr.io/amahpour/switchboard:0.4.0   # a release\n"
    assert rel.update_pins(image, "0.5.0") == image.replace(":0.4.0", ":0.5.0")
    for other in (
        "ghcr.io/amahpour/switchboard:latest",
        "ghcr.io/x/switchboard:0.4.0@sha256:abababababababababababababababababababababababababababababababab",
        "ghcr.io/amahpour/switchboard:0.4.0-rc1",
        "python:3.13-slim-trixie@sha256:cdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcdcd",
    ):
        assert rel.update_pins(other, "0.5.0") == other  # not a release pin of this image


def test_update_pins_moves_the_voice_patchs_download_tag_and_only_that() -> None:
    """The voice patch's files are fetched from a release's tag of this repository (#713), so the tag in the
    docs moves with the release (a release is the commit that holds the files). Fails if the address is left
    on an old tag, or if another repository's raw address, or a path outside ``deploy/joinly/``, is moved."""
    base = "https://raw.githubusercontent.com/amahpour/switchboard/v0.4.0/deploy/joinly/server.py"
    assert rel.update_pins(base, "0.5.0") == base.replace("v0.4.0", "v0.5.0")
    for other in (
        "https://raw.githubusercontent.com/amahpour/joinly/v0.4.0/deploy/joinly/server.py",
        "https://raw.githubusercontent.com/amahpour/switchboard/v0.4.0/docs/DEPLOY.md",
        "https://raw.githubusercontent.com/amahpour/switchboard/main/deploy/joinly/server.py",
    ):
        assert rel.update_pins(other, "0.5.0") == other


def test_every_file_that_names_the_voice_patchs_address_is_one_a_release_rewrites() -> None:
    """A file that names ``…/switchboard/vX.Y.Z/deploy/joinly/…`` and is not in ``PIN_FILES`` would keep an
    old tag for ever, and all of them must name one tag. Fails when a new doc or manifest names it and the
    release script does not know of it."""
    address = re.compile(r"raw\.githubusercontent\.com/amahpour/switchboard/(v\d+\.\d+\.\d+)/deploy/joinly/")
    named: dict[str, set[str]] = {}
    for path in rel.git("ls-files", "-co", "--exclude-standard", root=rel.ROOT).splitlines():
        if not path.endswith((".md", ".yaml", ".yml", ".sh", ".toml")) or path.startswith(
            ("tests/", "changes/")
        ):
            continue
        if path == "CHANGELOG.md":
            continue  # history, written by a release
        tags = set(address.findall((rel.ROOT / path).read_text()))
        if tags:
            named[path] = tags
    assert named, "DEPLOY.md names it"
    assert set(named) <= set(rel.PIN_FILES), sorted(set(named) - set(rel.PIN_FILES))
    assert len({tag for tags in named.values() for tag in tags}) == 1, named


def test_pin_chart_moves_the_app_version_and_nothing_else() -> None:
    """The chart installs the image of its appVersion (#608), so a release has to move it with the image pins
    in the manifests. Fails if appVersion stays on the last release, if the chart's own `version` moves with
    it, or if a chart with no appVersion line is let through (the release would ship a chart that deploys the
    last release)."""
    new = rel.pin_chart(CHART, "0.5.0")
    assert new == CHART.replace('appVersion: "0.4.0"', 'appVersion: "0.5.0"')
    assert "version: 0.1.0" in new
    assert rel.pin_chart(new, "0.5.1") == CHART.replace('appVersion: "0.4.0"', 'appVersion: "0.5.1"')
    assert rel.is_release_file("deploy/helm/switchboard/Chart.yaml")
    assert not rel.is_release_file("deploy/helm/switchboard/values.yaml")
    for broken in (
        "version: 0.1.0\n",
        'appVersion: "latest"\n',
        '# appVersion: "0.4.0"\n',
        'appVersion: "0.4.0"\nappVersion: "0.4.0"\n',
    ):
        with pytest.raises(SystemExit, match="appVersion"):
            rel.pin_chart(broken, "0.5.0")


def test_pin_marketplace_moves_the_release_tag_the_plugins_are_pinned_to() -> None:
    """A release moves each plugin's `ref` to its own tag (#462), so the plugin an installed copy
    updates to is the release's and not whatever main holds. Fails if the ref stays on the last
    release, or anything beside it changes."""
    old = MARKETPLACE.replace("FOLDER", "plugins/claude")
    new = rel.pin_marketplace(old, "0.5.0")
    assert new == old.replace('"ref": "v0.4.0"', '"ref": "v0.5.0"')
    assert rel.pin_marketplace(new, "0.5.1") == old.replace('"ref": "v0.4.0"', '"ref": "v0.5.1"')
    assert rel.pin_marketplace('{"ref":"v0.4.0"}', "0.5.0") == '{"ref":"v0.5.0"}'  # however it is spaced


@pytest.mark.parametrize(
    "text",
    [
        '{"plugins": [{"name": "switchboard", "source": "./plugins/claude"}]}',  # a path in main's checkout
        '{"plugins": [{"name": "switchboard", "source": {"source": "local", "path": "./plugins/codex"}}]}',
        '{"plugins": [{"source": {"source": "git-subdir", "ref": "main"}}]}',  # a branch moves with main
        '{"plugins": [{"source": {"source": "git-subdir", "ref": "v0.4"}}]}',  # not a release tag
    ],
)
def test_a_marketplace_that_serves_main_stops_the_release(text: str) -> None:
    """A marketplace whose plugin names no release tag would hand main's plugin to everyone who
    updates, before the server that goes with it is out (#462). The release stops, and says which
    file, instead of passing it on. Fails if such a file is let through."""
    with pytest.raises(SystemExit, match=r"x/marketplace\.json has no plugin pinned to a release tag"):
        rel.pin_marketplace(text, "0.5.0", "x/marketplace.json")


def test_a_release_with_an_unpinned_marketplace_does_not_open(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / ".agents/plugins/marketplace.json").write_text('{"plugins": [{"source": "./plugins/codex"}]}\n')
    git(repo, "commit", "-qam", "fix: back to a path")
    with pytest.raises(SystemExit, match=r"\.agents/plugins/marketplace\.json has no plugin pinned"):
        rel.release(repo, tmp_path / "notes.md", "2026-09-29")


def test_a_release_pr_may_change_the_marketplaces() -> None:
    """The two marketplaces are release files (`is_release_file`), so a release's own
    changes to them are expected."""
    assert rel.is_release_file(".claude-plugin/marketplace.json")
    assert rel.is_release_file(".agents/plugins/marketplace.json")
    assert not rel.is_release_file("plugins/claude/hooks/hooks.json")  # a plugin's other files are not
    # the manifests are (#705): a release raises their version with the pin, and that is expected
    assert rel.is_release_file("plugins/claude/.claude-plugin/plugin.json")
    assert rel.is_release_file("plugins/codex/.codex-plugin/plugin.json")
    assert rel.is_release_file("plugins/cursor/.cursor-plugin/plugin.json")
    assert rel.is_release_file("plugins/devin/plugin.json")
    assert rel.is_release_file("plugins/opencode/package.json")


# ------------------------------------------------------------------ a real repo
def git(repo: Path, *args: str) -> str:
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "HOME": str(repo),
    }
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env
    ).stdout


MARKETPLACE = """{
  "name": "switchboard",
  "plugins": [
    {
      "name": "switchboard",
      "source": {
        "source": "git-subdir",
        "url": "https://github.com/amahpour/switchboard.git",
        "path": "FOLDER",
        "ref": "v0.4.0"
      }
    }
  ]
}
"""


CHART = """\
# the chart
apiVersion: v2
name: switchboard
version: 0.1.0
appVersion: "0.4.0"
"""


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src" / "switchboard").mkdir(parents=True)
    (repo / "docs").mkdir()
    (repo / "pyproject.toml").write_text('[project]\nname = "switchboard-chat"\nversion = "0.4.0"\n')
    (repo / "src" / "switchboard" / "__init__.py").write_text('"""x"""\n\n__version__ = "0.4.0"\n')
    (repo / "uv.lock").write_text(
        '[[package]]\nname = "other"\nversion = "1.0"\n\n'
        '[[package]]\nname = "switchboard-chat"\nversion = "0.4.0"\nsource = { editable = "." }\n'
    )
    (repo / "CHANGELOG.md").write_text(CHANGELOG)
    pin = "uv tool install git+https://github.com/amahpour/switchboard@v0.4.0\n"
    (repo / "README.md").write_text(pin)
    (repo / "docs" / "INSTALL.md").write_text(pin)
    (repo / "deploy" / "compose").mkdir(parents=True)
    (repo / "deploy" / "compose" / "compose.yaml").write_text(
        "    image: ghcr.io/amahpour/switchboard:0.4.0\n"
    )
    (repo / "plugins" / "claude" / "meeting").mkdir(parents=True)  # the relay's Compose file (#623)
    (repo / "plugins" / "claude" / "meeting" / "compose.yaml").write_text(
        "    image: ${SB_RELAY_IMAGE:-ghcr.io/amahpour/switchboard:0.4.0}   # a release\n"
    )
    (repo / "plugins" / "codex" / "meeting").mkdir(parents=True)
    (repo / "plugins" / "codex" / "meeting" / "compose.yaml").write_text(
        "    image: ${SB_RELAY_IMAGE:-ghcr.io/amahpour/switchboard:0.4.0}\n"
    )
    for folder, manifest, version in (
        ("claude", ".claude-plugin", "1.2.9"),
        ("codex", ".codex-plugin", "0.8.4"),
        ("cursor", ".cursor-plugin", "0.3.8"),
        ("devin", "", "0.1.0"),
        ("opencode", "", "0.1.0"),
    ):
        where = repo / "plugins" / folder / manifest
        where.mkdir(parents=True, exist_ok=True)
        name = "package.json" if folder == "opencode" else "plugin.json"
        (where / name).write_text(
            f'{{\n  "name": "switchboard",\n  "version": "{version}",\n  "description": "x 1.0.0"\n}}\n'
        )
    (repo / "src" / "switchboard" / "plugin_versions.py").write_text('"""x"""\n\nUPDATE = {}\n')
    (repo / "deploy" / "helm" / "switchboard").mkdir(parents=True)
    (repo / "deploy" / "helm" / "switchboard" / "Chart.yaml").write_text(CHART)
    for rel_path, folder in (
        (".claude-plugin/marketplace.json", "plugins/claude"),
        (".agents/plugins/marketplace.json", "./plugins/codex"),
    ):
        (repo / rel_path).parent.mkdir(parents=True)
        (repo / rel_path).write_text(MARKETPLACE.replace("FOLDER", folder))
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "chore: start")
    git(repo, "tag", "v0.4.0")
    return repo


def test_a_release_on_a_real_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_repo(tmp_path)
    out = tmp_path / "gh-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    notes = tmp_path / "notes.md"
    git(repo, "commit", "-q", "--allow-empty", "-m", "feat(cli): colour the framing (#30)")

    assert rel.main(["--notes", str(notes), "--root", str(repo), "--today", "2026-09-29"]) == 0
    assert out.read_text() == "released=true\nversion=0.5.0\n"
    assert 'version = "0.5.0"' in (repo / "pyproject.toml").read_text()
    assert '__version__ = "0.5.0"' in (repo / "src/switchboard/__init__.py").read_text()
    lock = (repo / "uv.lock").read_text()
    assert 'name = "switchboard-chat"\nversion = "0.5.0"' in lock
    assert 'name = "other"\nversion = "1.0"' in lock
    assert (
        "@v0.5.0" in (repo / "README.md").read_text() and "@v0.5.0" in (repo / "docs/INSTALL.md").read_text()
    )
    assert ":0.5.0\n" in (repo / "deploy/compose/compose.yaml").read_text()  # the image pin
    # the relay of a hosted call (#623) is that image, named in the plugin's own Compose file, which a release
    # has to move or a plugin of the new release would start the last one's relay
    assert (repo / "plugins/claude/meeting/compose.yaml").read_text() == (
        "    image: ${SB_RELAY_IMAGE:-ghcr.io/amahpour/switchboard:0.5.0}   # a release\n"
    )
    # the Helm chart's image tag (#608): appVersion moves, the chart's own version stays
    chart = (repo / "deploy/helm/switchboard/Chart.yaml").read_text()
    assert chart == CHART.replace('appVersion: "0.4.0"', 'appVersion: "0.5.0"')
    # Claude Code's plugin moves with every release (#462); Codex's only for something new (#1268, below)
    for market, ref in ((".claude-plugin/marketplace.json", "v0.5.0"), (CODEX_MARKET, "v0.4.0")):
        pinned = json.loads((repo / market).read_text())["plugins"][0]["source"]
        assert pinned["ref"] == ref and pinned["url"].endswith("/switchboard.git"), market
    assert notes.read_text() == "Intro.\n\n### Added\n\n- A thing.\n"
    assert (repo / "CHANGELOG.md").read_text().startswith("# Changelog\n\n## 0.5.0 (2026-09-29)\n\nIntro.")

    # what CI does next: commit and tag; then a docs-only merge with nothing under Unreleased
    git(repo, "commit", "-qam", "release: v0.5.0")
    git(repo, "tag", "v0.5.0")
    out.write_text("")
    assert rel.main(["--notes", str(notes), "--root", str(repo), "--today", "2026-09-30"]) == 0
    assert out.read_text() == "released=false\nversion=\n"  # only the release commit since v0.5.0
    git(repo, "commit", "-q", "--allow-empty", "-m", "docs: fix a typo (#31)")
    out.write_text("")
    assert rel.main(["--notes", str(notes), "--root", str(repo), "--today", "2026-09-30"]) == 0
    assert out.read_text() == "released=true\nversion=0.5.1\n"
    assert notes.read_text() == "- docs: fix a typo (#31)\n"


def test_nothing_is_released_when_main_moved_on(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(tmp_path)
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix: a (#1)")
    first = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix: b (#2)")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")  # main is at b ...
    git(repo, "checkout", "-q", first)  # ... while this run is for a
    assert rel.release(repo, tmp_path / "n.md", "2026-09-29") is None
    assert "release from origin/main" in capsys.readouterr().out
    assert 'version = "0.4.0"' in (repo / "pyproject.toml").read_text()


def test_a_tag_off_main_is_not_the_last_release(tmp_path: Path) -> None:
    """A release commit whose push to main was refused, but whose tag got out (before the push
    was atomic), must not be the base of the next release."""
    repo = make_repo(tmp_path)
    git(repo, "commit", "-q", "--allow-empty", "-m", "feat: x (#39)")
    base = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "commit", "-q", "--allow-empty", "-m", "release: v0.5.0")
    git(repo, "tag", "v0.5.0")  # the stray tag...
    git(repo, "checkout", "-q", "-B", "main", base)  # ...off main, which moved on without it
    git(repo, "commit", "-q", "--allow-empty", "-m", "docs: y (#38)")
    assert rel.last_version(repo) == "0.4.0"
    assert [s for s, _ in rel.commits_since("0.4.0", repo)] == ["docs: y (#38)", "feat: x (#39)"]


def test_a_missing_tag_or_version_stops_the_release(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    git(repo, "tag", "-d", "v0.4.0")
    with pytest.raises(SystemExit):
        rel.last_version(repo)
    (repo / "pyproject.toml").write_text("[project]\n")
    with pytest.raises(SystemExit):
        rel.set_version(repo, "1.0.0")


def test_the_script_needs_an_action() -> None:
    with pytest.raises(SystemExit):
        rel.main([])


def test_major_without_open_pr_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`--major` is a way to cut a PR, so alone or with another action it is an argparse error and
    nothing is changed (a release that went out as 1.0.0 by accident can't be taken back)."""
    repo = make_repo(tmp_path)
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix: a (#1)")
    for argv in (["--major"], ["--notes", str(tmp_path / "n.md"), "--major"], ["--merged", "x", "--major"]):
        with pytest.raises(SystemExit) as stop:
            rel.main([*argv, "--root", str(repo)])
        assert stop.value.code == 2
        err = capsys.readouterr().err
        assert "--major only works with --open-pr" in err or "is required" in err  # bare: no action at all
    assert 'version = "0.4.0"' in (repo / "pyproject.toml").read_text()


def test_a_deliberate_major_from_below_1_0_is_1_0_0_whatever_the_commits_say(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)  # 0.4.0
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix: a (#1)")  # a patch by the commits
    assert rel.release(repo, tmp_path / "n.md", "2026-09-29", major=True) == "1.0.0"
    assert 'version = "1.0.0"' in (repo / "pyproject.toml").read_text()
    assert "@v1.0.0" in (repo / "README.md").read_text()
    assert ":1.0.0\n" in (repo / "deploy/compose/compose.yaml").read_text()


def test_a_deliberate_major_from_1_x_is_the_next_major(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    git(repo, "tag", "v1.2.3")
    git(repo, "commit", "-q", "--allow-empty", "-m", "docs: a (#1)")
    assert rel.release(repo, tmp_path / "n.md", "2026-09-29", major=True) == "2.0.0"


def test_without_major_the_bump_is_the_commits_own(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix: a (#1)")
    assert rel.release(repo, tmp_path / "n.md", "2026-09-29") == "0.4.1"


def test_a_major_with_nothing_to_release_still_releases_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)  # tagged v0.4.0, nothing since
    assert rel.release(repo, tmp_path / "n.md", "2026-09-29", major=True) is None
    assert "nothing to release" in capsys.readouterr().out
    assert 'version = "0.4.0"' in (repo / "pyproject.toml").read_text()


def test_the_title_of_a_major_release_is_the_usual_one() -> None:
    assert rel.check_title("release: v1.0.0") is None
    assert rel.MERGED_RELEASE_RE.match("release: v1.0.0 (#9)")


# ------------------------------------------------------------------ release PRs (#46)
def test_notes_for_reads_a_release_back_out_of_the_changelog() -> None:
    text, notes = rel.cut_changelog(CHANGELOG, "0.4.1", "2026-09-29", [], [])
    assert rel.notes_for(text, "0.4.1") == notes == "Intro.\n\n### Added\n\n- A thing.\n"
    assert rel.notes_for(text, "0.4.0") == "Old.\n"  # the last section runs to the end
    with pytest.raises(SystemExit):
        rel.notes_for(text, "0.4.2")


def test_merged_names_the_release_its_pyproject_carries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)  # pyproject.toml says 0.4.0
    assert rel.merged_release("release: v0.4.0 (#47)", repo) == "0.4.0"  # the squash commit's title
    assert rel.merged_release("release: v0.4.0", repo) == "0.4.0"
    for other in ("fix: x (#3)", "release: v0.4.0 and more", "chore(release): v0.4.0"):
        assert rel.merged_release(other, repo) is None
    with pytest.raises(SystemExit, match="pyproject.toml says 0.4.0"):
        rel.merged_release("release: v0.4.1 (#47)", repo)  # never tag a version the build won't report
    assert rel.main(["--merged", "release: v0.4.0 (#47)", "--root", str(repo)]) == 0
    assert rel.main(["--merged", "docs: y (#48)", "--root", str(repo)]) == 0
    assert rel.main(["--notes-for", "0.4.0", "--root", str(repo)]) == 0
    assert capsys.readouterr().out == "0.4.0\n\nOld.\n"


FAKE_GH = """#!/bin/sh
echo "$*" >> "$GH_LOG"
case "$1 $2" in
  "pr list") printf '%s\\n' "$GH_OPEN_PRS" ;;
  "pr create") echo "https://github.com/amahpour/switchboard/pull/99" ;;
esac
"""


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """(a checkout, its origin): a release-ready repo whose origin is a local bare repo, and a
    stand-in `gh` on PATH that logs its arguments."""
    repo = make_repo(tmp_path)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    git(repo, "remote", "add", "origin", str(origin))
    # main carries this very script, so the copy that runs is main's own (open_pr refuses any other)
    (repo / rel.SCRIPT_PATH).parent.mkdir(parents=True)
    (repo / rel.SCRIPT_PATH).write_bytes(SCRIPT.read_bytes())
    git(repo, "add", rel.SCRIPT_PATH)
    git(repo, "commit", "-q", "-m", "feat(cli): colour the framing (#30)")
    git(repo, "push", "-q", "origin", "main", "--tags")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "gh").write_text(FAKE_GH)
    (tmp_path / "bin" / "gh").chmod(0o755)
    for k, v in {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GH_LOG": str(tmp_path / "gh.log"),
        "GH_OPEN_PRS": "[]",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin")
    return repo, origin


def test_open_pr_cuts_the_release_on_a_branch_and_leaves_the_checkout_alone(
    remote: tuple[Path, Path],
) -> None:
    repo, origin = remote
    (repo / "changes").mkdir()
    (repo / "changes" / "colour.md").write_text("### Added\n\n- Colour.\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "docs: a note for the colour (#30)")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "switch", "-q", "-c", "my-work")  # the caller's own branch, mid-edit
    (repo / "README.md").write_text("an edit in progress\n")

    assert rel.open_pr(repo, "2026-09-30") == "https://github.com/amahpour/switchboard/pull/99"

    shown = git(origin, "show", "release/v0.5.0:pyproject.toml")
    assert 'version = "0.5.0"' in shown
    assert git(origin, "log", "-1", "--format=%s", "release/v0.5.0").strip() == "release: v0.5.0"
    assert "## 0.5.0 (2026-09-30)" in git(origin, "show", "release/v0.5.0:CHANGELOG.md")
    assert "- Colour." in git(origin, "show", "release/v0.5.0:CHANGELOG.md")
    assert "changes/colour.md" not in git(
        origin, "ls-tree", "-r", "--name-only", "release/v0.5.0"
    )  # gathered
    assert git(origin, "rev-parse", "release/v0.5.0^") == git(origin, "rev-parse", "main")  # from origin/main
    log = (repo.parent / "gh.log").read_text().splitlines()
    assert log[0].startswith("pr list --state open")
    assert log[1].startswith(
        "pr create --base main --head release/v0.5.0 --title release: v0.5.0 --body-file "
    )
    # the caller's checkout: same branch, same edit, no release in it, no worktree left behind
    assert git(repo, "branch", "--show-current").strip() == "my-work"
    assert (repo / "README.md").read_text() == "an edit in progress\n"
    assert 'version = "0.4.0"' in (repo / "pyproject.toml").read_text()
    assert len(git(repo, "worktree", "list").splitlines()) == 1


def test_open_pr_major_cuts_1_0_0_and_the_body_says_why(remote: tuple[Path, Path]) -> None:
    repo, origin = remote  # 0.4.0 with a feat since: the commits alone would give 0.5.0
    assert rel.open_pr(repo, "2026-09-30", major=True) == "https://github.com/amahpour/switchboard/pull/99"
    assert 'version = "1.0.0"' in git(origin, "show", "release/v1.0.0:pyproject.toml")
    assert git(origin, "log", "-1", "--format=%s", "release/v1.0.0").strip() == "release: v1.0.0"
    log = (repo.parent / "gh.log").read_text().splitlines()
    assert log[1].startswith(
        "pr create --base main --head release/v1.0.0 --title release: v1.0.0 --body-file "
    )


def test_open_pr_major_body_is_marked(remote: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = remote
    bodies: list[str] = []
    real = rel.gh

    def spy(*args: str, root: Path = rel.ROOT) -> str:
        if args[:2] == ("pr", "create"):
            bodies.append(Path(args[args.index("--body-file") + 1]).read_text())
        return real(*args, root=root)

    monkeypatch.setattr(rel, "gh", spy)
    rel.open_pr(repo, "2026-09-30", major=True)
    assert "deliberate major release" in bodies[0] and "`--major`" in bodies[0]
    rel.open_pr(repo, "2026-09-30")  # the usual release says nothing of the sort
    assert "deliberate major" not in bodies[1]


def test_open_pr_refuses_while_a_release_pr_is_open(
    remote: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, origin = remote
    monkeypatch.setenv(
        "GH_OPEN_PRS",
        json.dumps([{"number": 7, "headRefName": "release/v0.4.1"}, {"number": 8, "headRefName": "fix/x"}]),
    )
    with pytest.raises(SystemExit, match="release PR #7 is still open"):
        rel.open_pr(repo, "2026-09-30")
    assert git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads").split() == ["main"]


@pytest.mark.parametrize("main_has", ["an older copy", "no copy"])
def test_open_pr_refuses_to_run_a_copy_of_the_script_that_is_not_mains(
    remote: tuple[Path, Path], main_has: str
) -> None:
    """What a release stamps is written in the script, so a stale copy stamps a stale set: v1.11.0 ran
    from a checkout of v1.10.0 and left Devin's and OpenCode's manifests at 1.10.0. Fails if open_pr
    runs a copy that differs from origin/main's, or guesses when main has none."""
    repo, origin = remote
    if main_has == "an older copy":
        (repo / rel.SCRIPT_PATH).write_text(SCRIPT.read_text().replace('"plugins/devin"', '"plugins/x"'))
        git(repo, "commit", "-qam", "ci: an older release script (#31)")
    else:
        git(repo, "rm", "-q", rel.SCRIPT_PATH)
        git(repo, "commit", "-qm", "ci: no release script (#31)")
    git(repo, "push", "-q", "origin", "main")
    with pytest.raises(SystemExit, match=r"release\.py is not origin/main's: run main's own copy"):
        rel.open_pr(repo, "2026-09-30")
    assert git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads").split() == ["main"]
    assert len(git(repo, "worktree", "list").splitlines()) == 1
    assert "pr create" not in (repo.parent / "gh.log").read_text()


def test_open_pr_cuts_from_the_commit_it_checked_even_if_main_moves_in_between(
    remote: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The script is checked against one commit of origin/main, and the release must be cut from that
    same commit: a fetch that moves origin/main in between would otherwise let an older copy's rules
    stamp a newer main (#901). With the commit pinned, the moved main is seen and nothing is released.
    Fails if open_pr resolves origin/main again for its worktree."""
    repo, origin = remote
    real = rel.own_copy_is_mains

    def check_then_main_moves(*args: object, **kwargs: object) -> bool:
        ok = real(*args, **kwargs)  # type: ignore[arg-type]
        git(repo, "commit", "-q", "--allow-empty", "-m", "feat: another merge lands (#31)")
        git(repo, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q", "origin", "main")  # origin/main moves after the check
        return ok

    monkeypatch.setattr(rel, "own_copy_is_mains", check_then_main_moves)
    assert rel.open_pr(repo, "2026-09-30") is None
    assert "main has moved on" in capsys.readouterr().out
    assert git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads").split() == ["main"]
    assert len(git(repo, "worktree", "list").splitlines()) == 1


def test_open_pr_with_nothing_to_release(
    remote: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, origin = remote
    git(repo, "tag", "v0.5.0")  # the feat is released already
    git(repo, "push", "-q", "origin", "v0.5.0")
    assert rel.main(["--open-pr", "--root", str(repo), "--today", "2026-09-30"]) == 0
    assert capsys.readouterr().out.endswith("nothing to release: no PR opened\n")
    assert git(origin, "for-each-ref", "--format=%(refname:short)", "refs/heads").split() == ["main"]
    assert len(git(repo, "worktree", "list").splitlines()) == 1


def test_a_release_gathers_the_notes_files_and_deletes_them(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "changes").mkdir()
    (repo / "changes" / "README.md").write_text("# How to write these\n\n### Fixed\n\n- Not a note.\n")
    (repo / "changes" / "zeta.md").write_text("### Fixed\n\n- Zeta, added first.\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "fix: zeta (#40)")
    (repo / "changes" / "alpha.md").write_text("### Fixed\n\n- Alpha, added second.\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "fix: alpha (#41)")

    assert rel.release(repo, tmp_path / "notes.md", "2026-09-30") == "0.4.1"
    notes = (tmp_path / "notes.md").read_text()
    # the old Unreleased text first, then the files in the order they were added (not by name)
    assert (
        notes
        == "Intro.\n\n### Added\n\n- A thing.\n\n### Fixed\n\n- Zeta, added first.\n- Alpha, added second.\n"
    )
    assert "## 0.4.1 (2026-09-30)\n\n" + notes in (repo / "CHANGELOG.md").read_text()
    assert sorted(p.name for p in (repo / "changes").iterdir()) == ["README.md"]  # gathered, the README stays


def test_a_release_sets_every_plugin_to_the_releases_version_changed_or_not(tmp_path: Path) -> None:
    """The plugin of switchboard X.Y.Z is X.Y.Z (#841; the maintainer, 2026-11-17: "They should trail with
    each other."). Claude Code and Codex keep an installed plugin by its manifest `version` alone, so every
    release sets Claude Code's, Codex's, Cursor's, Devin's and OpenCode's to the release's own, whether
    or not a file of that plugin changed, and nothing but the number moves. Only the script keeps this.
    Fails if a manifest keeps its old version (a plugin with no change in it included), or the stamp
    touches anything else.
    """
    repo = make_repo(tmp_path)
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix(cli): a fix (#30)")  # no plugin file changed
    assert rel.release(repo, tmp_path / "notes.md", "2026-09-30") == "0.4.1"
    for folder, manifest in (
        ("claude", ".claude-plugin/plugin.json"),
        ("codex", ".codex-plugin/plugin.json"),
        ("cursor", ".cursor-plugin/plugin.json"),
        ("devin", "plugin.json"),  # #887: Devin's hook reads its version from here
        ("opencode", "package.json"),  # #887: OpenCode's listener reads it from here
    ):
        text = (repo / "plugins" / folder / manifest).read_text()
        assert json.loads(text)["version"] == "0.4.1", folder
        assert text.replace("0.4.1", "9.9.9") == (
            '{\n  "name": "switchboard",\n  "version": "9.9.9",\n  "description": "x 1.0.0"\n}\n'
        ), folder
    # the broker's own table is derived from the package version, so no release rewrites it
    assert (repo / "src/switchboard/plugin_versions.py").read_text() == '"""x"""\n\nUPDATE = {}\n'
    assert not rel.is_release_file("src/switchboard/plugin_versions.py")


CODEX_MARKET = ".agents/plugins/marketplace.json"


def ship(repo: Path, tmp_path: Path, *, major: bool = False) -> dict[str, str]:
    """Release what is on the repo's main, commit and tag it as CI does; the ref of each marketplace after."""
    version = rel.release(repo, tmp_path / "notes.md", "2026-12-29", major=major)
    assert version is not None
    git(repo, "commit", "-qam", f"release: v{version}")
    git(repo, "tag", f"v{version}")
    return {
        name: json.loads((repo / market).read_text())["plugins"][0]["source"]["ref"]
        for name, market in (("claude", ".claude-plugin/marketplace.json"), ("codex", CODEX_MARKET))
    }


def test_codexs_plugin_stays_on_its_tag_while_only_the_releases_numbers_move(tmp_path: Path) -> None:
    """Codex keeps one hash of the whole plugin with the person's approval of its hooks (0.166's
    `trusted_content_hash`), so a plugin that differs in nothing but its version stops every hook until they
    approve again (#1268). Two releases in a row, because the second compares with a tag two releases old:
    both the version and the relay's image have moved twice by then. Fails if either release moves Codex's
    marketplace, holds Claude Code's back, or stops stamping the plugin itself (#841)."""
    repo = make_repo(tmp_path)
    for change, version in (("feat(cli): a (#30)", "0.5.0"), ("fix(web): b (#31)", "0.5.1")):
        git(repo, "commit", "-q", "--allow-empty", "-m", change)
        assert ship(repo, tmp_path) == {"claude": f"v{version}", "codex": "v0.4.0"}
        manifest = json.loads((repo / "plugins/codex/.codex-plugin/plugin.json").read_text())
        assert manifest["version"] == version
        assert f"switchboard:{version}" in (repo / "plugins/codex/meeting/compose.yaml").read_text()


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        ("plugins/codex/hooks/hooks.json", "", "{}\n"),  # a new file
        ("plugins/codex/.codex-plugin/plugin.json", '"x 1.0.0"', '"x 1.0.1"'),  # not the plugin's version
        ("plugins/codex/meeting/compose.yaml", "    image:", "    init: true\n    image:"),
        ("plugins/codex/meeting/compose.yaml", "", None),  # gone
        ("src/switchboard/meeting/relay.py", "", "x = 1\n"),  # what the relay's image runs
    ],
)
def test_codexs_plugin_moves_when_there_is_something_new_in_it(
    tmp_path: Path, path: str, old: str, new: str | None
) -> None:
    """A change a Codex user should have reaches them with the next release, also when the plugin sat on an
    older tag before it, and then the plugin stays again. Fails if the change is taken for one of a release's
    own (the version in the manifest, the image's tag in the Compose file), or the ref keeps moving after."""
    repo = make_repo(tmp_path)
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix: a (#30)")
    assert ship(repo, tmp_path)["codex"] == "v0.4.0"
    file = repo / path
    if new is None:
        file.unlink()
    else:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(file.read_text().replace(old, new) if old else new)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "fix: something for Codex (#31)")
    assert ship(repo, tmp_path) == {"claude": "v0.4.2", "codex": "v0.4.2"}
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix: c (#32)")
    assert ship(repo, tmp_path) == {"claude": "v0.4.3", "codex": "v0.4.2"}


@pytest.mark.parametrize(
    ("path", "after", "line"),
    [
        (
            "plugins/codex/.codex-plugin/plugin.json",
            '"x 1.0.0',
            " git+https://github.com/amahpour/switchboard@v0.2.{}",
        ),
        (
            "plugins/codex/meeting/compose.yaml",
            "switchboard:0.4.0}\n",
            '    x-note: {{"version": "0.2.{}"}}\n',
        ),
    ],
)
def test_a_number_that_a_release_does_not_write_is_a_change(
    tmp_path: Path, path: str, after: str, line: str
) -> None:
    """A release writes the version into the manifest and the image's tag into the Compose file, and never the
    other way round, so a tag that changes in the manifest, or a version in the Compose file, is somebody's
    edit. Fails if both files are compared with both kinds of number taken out."""
    repo = make_repo(tmp_path)
    file = repo / path
    text = file.read_text()
    file.write_text(text.replace(after, after + line.format(0)))
    git(repo, "commit", "-qam", "fix: name a number (#30)")
    assert ship(repo, tmp_path)["codex"] == "v0.4.1"
    file.write_text(file.read_text().replace("0.2.0", "0.2.1"))
    git(repo, "commit", "-qam", "fix: another number (#31)")
    assert ship(repo, tmp_path)["codex"] == "v0.4.2"


def test_a_release_stops_when_codexs_tag_is_not_here(tmp_path: Path) -> None:
    """With nothing to compare with, the script can't say whether Codex's plugin is new. Fails if it guesses,
    or stops without naming the tag."""
    repo = make_repo(tmp_path)
    market = repo / CODEX_MARKET
    market.write_text(market.read_text().replace("v0.4.0", "v0.3.9"))
    git(repo, "commit", "-qam", "fix: a tag nobody made")
    with pytest.raises(SystemExit, match=r"names v0\.3\.9, which is not a tag here"):
        rel.release(repo, tmp_path / "notes.md", "2026-12-29")


def test_a_major_release_moves_codexs_plugin_with_nothing_changed_in_it(tmp_path: Path) -> None:
    """A plugin works with servers of its own major version only (#850), so a plugin left on the old major
    would warn in every session. Fails if a major release leaves it there."""
    repo = make_repo(tmp_path)
    git(repo, "commit", "-q", "--allow-empty", "-m", "feat: a (#30)")
    assert ship(repo, tmp_path, major=True) == {"claude": "v1.0.0", "codex": "v1.0.0"}


def test_a_manifest_with_no_version_stops_the_release() -> None:
    """A manifest the stamp cannot read stops the release, as a marketplace with no pin does."""
    with pytest.raises(SystemExit, match="plugin.json has no"):
        rel.stamp_plugin('{"name": "switchboard"}', "1.9.0", "plugin.json")
    assert rel.stamp_plugin('{"version": "0.16.9"}', "1.9.0") == '{"version": "1.9.0"}'


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_the_plugins_relay_image_is_a_pin_a_release_moves(harness: str) -> None:
    """``plugins/claude/meeting/compose.yaml`` starts the relay from switchboard's image (#623), and the
    plugin is installed from a release's tag, so the tag in it has to be the release's. Fails if the file is
    not among the files a release rewrites, or if its image is named in a way the pin does not match (a
    ``:latest``, or a
    second image line that a release would half move)."""
    path = f"plugins/{harness}/meeting/compose.yaml"
    assert path in rel.PIN_FILES and rel.is_release_file(path)
    text = (rel.ROOT / path).read_text()
    moved = rel.update_pins(text, "9.9.9")
    changed = [b for a, b in zip(text.splitlines(), moved.splitlines(), strict=True) if a != b]
    assert len(changed) == 1 and "ghcr.io/amahpour/switchboard:9.9.9" in changed[0], changed
    assert "switchboard:latest" not in text


def test_the_install_docs_carry_no_pin_a_release_would_move() -> None:
    """README and docs/INSTALL.md install `switchboard-chat` from PyPI, unpinned (#233). A
    GitHub example left in them is for releases before 0.21.1, and a release must not move it
    to the new version (the first 0.21.1 release PR did, #236)."""
    for rel_path in ("README.md", "docs/INSTALL.md"):
        text = (rel.ROOT / rel_path).read_text()
        assert rel.update_pins(text, "9.9.9") == text, rel_path


def test_a_release_pins_and_stamps_the_one_claude_plugin() -> None:
    """The Claude Code marketplace lists one plugin, which reaches up to three switchboards (#1121; the
    separate second-switchboard plugin of #1100 is gone), and a release moves its `ref` and sets its
    manifest's version. Runs on this repository's own files. Fails if a second Claude Code plugin comes back
    to the marketplace or the manifest table, or the entry isn't moved."""
    root = Path(__file__).resolve().parents[2]
    text = (root / ".claude-plugin" / "marketplace.json").read_text()
    plugins = json.loads(rel.pin_marketplace(text, "9.9.9"))["plugins"]
    assert {p["name"]: p["source"]["ref"] for p in plugins} == {"switchboard": "v9.9.9"}
    assert "plugins/claude-second" not in rel.PLUGIN_MANIFESTS
    manifest = (root / rel.PLUGIN_MANIFESTS["plugins/claude"]).read_text()
    assert json.loads(rel.stamp_plugin(manifest, "9.9.9"))["version"] == "9.9.9"
