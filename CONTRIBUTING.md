# Contributing

This is a small, personal tool, not a maintained framework. Contributions
are welcome, but keep expectations proportionate to that.

## Before opening a PR

- Match the existing style in the file you're touching rather than
  introducing a new convention.
- No new dependencies without a reason in the PR description, this tool is
  deliberately stdlib-only Python plus two `osascript`-run JS helpers.
- Run what the README lists under "Verify it works" before opening the
  PR, and say what you ran.
- No fabricated benchmarks or claims. If you didn't measure it, don't
  assert it.

## Bug reports

Open an issue with: what you ran, what you expected, what happened
instead, your macOS version, and whether `.calibration.json` existed at
the time (relevant for `dom`/`fill`/`select` issues).

## Editing the CLI and its helper scripts

The repo root holds the source of truth: `desktop`, `_ax.js`, `_key.js` and
`_win.ps1`. The `atlas_desktop` package needs the same bytes under
`src/atlas_desktop/` (`desktop` becomes `cli.py`). Those are real file
copies, not symlinks, so a Windows checkout without symlink support still
gets a working package.

1. Edit the ROOT file, never the copy under `src/atlas_desktop/`.
2. Run `python3 tools/sync_package_files.py` to refresh the copies. Add
   `--check` to only verify: it exits non-zero when any copy differs.
3. Commit the root file and its copy together.

`tests/test_packaging.py` fails if any packaged copy is not byte-identical
to its root file, and fails if any tracked path has git mode 120000 (a
symlink). Do not add symlinks to the repo.
