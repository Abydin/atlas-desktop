#!/usr/bin/env python3
"""Keep the packaged copies of the root files in step with the root files.

The repo root holds the source of truth (`desktop`, `_ax.js`, `_key.js`,
`_win.ps1`). The `atlas_desktop` package needs the same bytes under
`src/atlas_desktop/`. They are real file copies, not symlinks, because a
Windows checkout without symlink support turns a symlink into a tiny text
stub and the package then fails to import.

    python3 tools/sync_package_files.py           copy root files into the package
    python3 tools/sync_package_files.py --check   exit 1 if any copy differs

Edit the ROOT file, then run this script. Standard library only.
"""
import argparse
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE_DIR = os.path.join("src", "atlas_desktop")

# (root file, name of its copy inside PACKAGE_DIR)
PAIRS = (
    ("desktop", "cli.py"),
    ("_ax.js", "_ax.js"),
    ("_key.js", "_key.js"),
    ("_win.ps1", "_win.ps1"),
)


def pair_paths(root=ROOT):
    """(source path, packaged copy path) for every pair, under `root`."""
    return [(os.path.join(root, src), os.path.join(root, PACKAGE_DIR, dst))
            for src, dst in PAIRS]


def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def differing(root=ROOT):
    """Packaged copies that are missing, symlinks, or not byte-identical."""
    bad = []
    for src, dst in pair_paths(root):
        if os.path.islink(dst) or _read(src) is None or _read(src) != _read(dst):
            bad.append(dst)
    return bad


def sync(root=ROOT):
    """Make every packaged copy a real file with the root file's bytes."""
    changed = []
    for src, dst in pair_paths(root):
        if os.path.islink(dst):
            os.remove(dst)
        if _read(src) != _read(dst):
            shutil.copyfile(src, dst)
            changed.append(dst)
    return changed


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true",
                    help="change nothing; exit 1 if any packaged copy differs")
    args = ap.parse_args(argv)
    if args.check:
        bad = differing()
        for path in bad:
            print("differs from its root file: " + os.path.relpath(path, ROOT),
                  file=sys.stderr)
        if bad:
            print("run: python3 tools/sync_package_files.py", file=sys.stderr)
            return 1
        print("packaged copies match the root files")
        return 0
    changed = sync()
    for path in changed:
        print("updated " + os.path.relpath(path, ROOT))
    if not changed:
        print("already in sync")
    return 0


if __name__ == "__main__":
    sys.exit(main())
