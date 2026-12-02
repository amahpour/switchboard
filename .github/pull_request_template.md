<!-- Open with one or two sentences: what was wrong or missing, and what this does about it.
     Title: Conventional Commits (`fix(web): …`); it becomes the one squash commit on main.
     Delete the comments, and a section that doesn't apply. CLAUDE.md has the rules. -->

## What it does

<!-- The behavior now, and how it was before. -->

## Previews

<!-- Anything a person sees: before and after, light and dark, the phone when it changed, from a
     throwaway home (docs/media/ui_shots.py, cli_shots.py), on design-assets under pr-<number>/
     or a branch of your fork, linked by commit SHA. Nothing visible? Say so in one line. -->

## Verification

<!-- The change working: the command and what it printed, or a picture. For something a person
     does in the web UI, a short recording (docs/media/ui_record.py, the record-verification
     skill). For a bug fix, the failing case passing. Then the tests added, each seen to fail
     without the change. -->

```console
$ uv run pytest -q -n auto
```

<!-- The `stress` job's result (it runs the tests this pull request adds or changes 30 times alone and 30
     times under load, shuffled): passed, or what it failed on and what fixed it; "no test added or changed"
     if none was. A new test with timing, processes or sockets in it is checked there, in place of a
     20-run loop run by hand. `uv run python scripts/stress.py` runs it locally. -->

Stress:

## Docs

<!-- Every pull request: what you searched the docs for, and each doc you updated (README,
     docs/USAGE.md, the feature's guide in docs/guide/, DESIGN.md, SECURITY.md, CONTRIBUTING.md,
     CLAUDE.md, the skill), plus changes/<name>.md for anything a user would notice. docs/ is
     also the site: `uv run --group docs zensical build --strict` builds it as CI does.
     "Checked, nothing to change" is an answer; an empty section isn't. -->

Closes #
