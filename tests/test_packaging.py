"""Packaging guards: the package must not depend on git symlinks.

A Windows checkout without symlink support turns a symlink into a tiny text
stub, so the packaged files have to be real copies of the root files and must
stay byte-identical to them (tools/sync_package_files.py keeps them so)."""

import importlib.util
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location(
    "sync_package_files", ROOT / "tools" / "sync_package_files.py")
sync_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync_tool)


def _git_tracked_symlinks():
    out = subprocess.run(["git", "ls-files", "-s"], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout
    return [line.split("\t", 1)[1] for line in out.splitlines()
            if line.startswith("120000 ")]


class PackagedCopiesTests(unittest.TestCase):
    def test_every_packaged_copy_is_a_real_file_identical_to_its_root_file(self):
        for src, dst in sync_tool.pair_paths(str(ROOT)):
            with self.subTest(copy=pathlib.Path(dst).name):
                self.assertFalse(pathlib.Path(dst).is_symlink(), dst + " is a symlink")
                self.assertTrue(pathlib.Path(dst).is_file(), dst + " is missing")
                self.assertEqual(pathlib.Path(src).read_bytes(),
                                 pathlib.Path(dst).read_bytes(),
                                 "run: python3 tools/sync_package_files.py")

    def test_check_mode_agrees(self):
        self.assertEqual(sync_tool.differing(str(ROOT)), [])
        self.assertEqual(sync_tool.main(["--check"]), 0)


@unittest.skipUnless(shutil.which("git") and (ROOT / ".git").exists(),
                     "needs git and a git checkout")
class NoTrackedSymlinksTests(unittest.TestCase):
    def test_no_tracked_path_has_symlink_mode(self):
        self.assertEqual(_git_tracked_symlinks(), [],
                         "git mode 120000 breaks Windows checkouts without symlinks")


if __name__ == "__main__":
    unittest.main()
