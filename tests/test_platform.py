"""Tests for the platform layer: backend selection, honest stubs, and that the
macOS backend keeps the old behaviour (command lines and error shapes)."""

import importlib.machinery
import importlib.util
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from atlas_desktop.platform import PlatformNotSupported, get_platform  # noqa: E402
from atlas_desktop.platform import macos as macos_mod  # noqa: E402


def _proc(returncode=0, stdout="", stderr=""):
    return type("Result", (), {"returncode": returncode, "stdout": stdout, "stderr": stderr})()


@unittest.skipUnless(sys.platform == "darwin" and __import__("shutil").which("osascript"),
                     "runs the real _ax.js through osascript (macOS only)")
class MacFocusNeverLaunchesTests(unittest.TestCase):
    """The REAL _ax.js activate, with names that must be refused. None of
    these can start or focus anything: they are rejected before any app is
    addressed."""

    def activate(self, name):
        import subprocess
        r = subprocess.run(["osascript", "-l", "JavaScript", str(ROOT / "_ax.js"), "activate",
                            json.dumps({"app": name})], capture_output=True, text=True, timeout=30)
        return json.loads(r.stdout)

    def test_a_path_is_refused(self):
        self.assertIn("invalid app name", self.activate("/tmp/atlas-no-such.app")["error"])

    def test_a_colon_is_refused(self):
        self.assertIn("invalid app name", self.activate("com.atlas.nosuch:x")["error"])

    def test_an_empty_name_is_refused(self):
        self.assertIn("invalid app name", self.activate("")["error"])

    def test_a_bundle_id_that_is_not_a_running_app_name_is_not_found(self):
        self.assertEqual("process not found: com.atlas.nosuch", self.activate("com.atlas.nosuch")["error"])

    def test_a_name_that_is_not_running_is_not_found_like_windows_and_linux(self):
        self.assertEqual("process not found: AtlasNoSuchApp", self.activate("AtlasNoSuchApp")["error"])


class SelectionTests(unittest.TestCase):
    def test_selects_by_sys_platform(self):
        self.assertEqual("macos", get_platform("darwin").name)
        self.assertEqual("windows", get_platform("win32").name)
        self.assertEqual("windows", get_platform("cygwin").name)
        self.assertEqual("linux", get_platform("linux").name)
        self.assertEqual("linux", get_platform("linux2").name)
        self.assertEqual("unknown", get_platform("freebsd13").name)

    def test_only_run_and_tested_backends_claim_implemented(self):
        self.assertTrue(get_platform("darwin").implemented)
        self.assertTrue(get_platform("win32").implemented)
        self.assertTrue(get_platform("linux").implemented)
        for name in ("freebsd13",):
            self.assertFalse(get_platform(name).implemented)


class StubTests(unittest.TestCase):
    CALLS = [
        ("click_xy", (1, 2)), ("type_text", ("x",)), ("key", ("return", {})),
        ("scroll", ("down", 1)), ("screenshot", ("/tmp/x.jpg", 1)), ("list_apps", ()),
        ("focus_app", ("A",)), ("windows_of", ("A",)),
        ("find_elements", ("A", "button", None, 5, 0)), ("cursor_position", ()),
        ("screen_width_points", ()), ("press_element", ("A", "button", "x", 0)), ("snapshot", ("A", 5, 0)), ("native_query", ("windows", {})),
    ]

    def test_every_method_raises_with_the_phase2_plan(self):
        wants = {"freebsd13": ("No backend exists",)}
        for plat, words in wants.items():
            backend = get_platform(plat)
            for method, args in self.CALLS:
                with self.assertRaises(PlatformNotSupported) as cm:
                    getattr(backend, method)(*args)
                msg = str(cm.exception)
                self.assertIn("not available on", msg)
                self.assertIn("nothing here has been run", msg)
                for w in words:
                    self.assertIn(w, msg)

    def test_stub_error_names_the_web_layer_routes(self):
        msg = str(self._raise(get_platform("freebsd13")))
        self.assertIn("CDP", msg)
        self.assertIn("Marionette", msg)

    def _raise(self, backend):
        try:
            backend.click_xy(1, 1)
        except PlatformNotSupported as e:
            return e


class MacOSBackendTests(unittest.TestCase):
    def setUp(self):
        self.p = macos_mod.MacOSPlatform()
        self.p.cliclick_path = "/bin/echo"  # executable, so the access check passes

    def test_click_commands(self):
        with mock.patch.object(macos_mod.subprocess, "run", return_value=_proc()) as run:
            self.p.click_xy(10, 20)
            self.p.click_xy(10, 20, double=True)
            self.p.click_xy(10, 20, right=True)
            self.p.type_text("hi there")
        self.assertEqual(["m:10,20", "w:120", "c:10,20"], run.call_args_list[0][0][0][1:])
        self.assertEqual(["m:10,20", "w:120", "dc:10,20"], run.call_args_list[1][0][0][1:])
        self.assertEqual(["m:10,20", "w:120", "rc:10,20"], run.call_args_list[2][0][0][1:])
        self.assertEqual(["t:hi there"], run.call_args_list[3][0][0][1:])

    def test_cliclick_missing_and_failure_shapes(self):
        self.p.cliclick_path = "/nonexistent/cliclick"
        self.assertIn("cliclick not found at /nonexistent/cliclick", self.p.click_xy(1, 1)["error"])
        self.assertIsNone(self.p.cursor_position())
        self.p.cliclick_path = "/bin/echo"
        with mock.patch.object(macos_mod.subprocess, "run", return_value=_proc(1, "", "boom\n")):
            self.assertEqual({"error": "cliclick failed: boom"}, self.p.click_xy(1, 1))

    def test_cursor_position_parse(self):
        with mock.patch.object(macos_mod.subprocess, "run", return_value=_proc(0, "12,34\n")):
            self.assertEqual({"x": 12, "y": 34}, self.p.cursor_position())
        with mock.patch.object(macos_mod.subprocess, "run", return_value=_proc(0, "nonsense")):
            self.assertIsNone(self.p.cursor_position())

    def test_native_query_command_line_and_permission_rewrite(self):
        with mock.patch.object(macos_mod.subprocess, "run",
                               return_value=_proc(0, json.dumps({"windows": []}))) as run:
            self.assertEqual({"windows": []}, self.p.native_query("windows", {"app": "A"}))
        argv = run.call_args[0][0]
        self.assertEqual(["osascript", "-l", "JavaScript"], argv[:3])
        self.assertTrue(argv[3].endswith("_ax.js"))
        self.assertEqual(["windows", '{"app": "A"}'], argv[4:])
        with mock.patch.object(macos_mod.subprocess, "run",
                               return_value=_proc(1, "", "execution error: not authorized to send apple events (-1743)")):
            out = self.p.native_query("windows", {})
        self.assertEqual(macos_mod.AX_PERMISSION_HELP, out["error"])
        with mock.patch.object(macos_mod.subprocess, "run",
                               return_value=_proc(0, json.dumps({"error": "not allowed assistive access"}))):
            self.assertEqual(macos_mod.AX_PERMISSION_HELP, self.p.native_query("find", {})["error"])
        with mock.patch.object(macos_mod.subprocess, "run", return_value=_proc(0, "garbage")):
            self.assertTrue(self.p.native_query("find", {})["error"].startswith("could not parse AX output: "))
        with mock.patch.object(macos_mod.subprocess, "run", return_value=_proc(1, "", "bad")):
            self.assertEqual({"error": "osascript failed: bad"}, self.p.key("a", {}))

    def test_every_helper_call_has_a_timeout_and_a_hang_becomes_a_typed_error(self):
        def hang(argv, **kw):
            self.assertIsNotNone(kw.get("timeout"), argv)
            raise macos_mod.subprocess.TimeoutExpired(argv, kw["timeout"])
        with mock.patch.object(macos_mod.subprocess, "run", side_effect=hang):
            for out in (self.p.native_query("windows", {}), self.p.key("a", {}), self.p.click_xy(1, 1),
                        self.p.type_text("x"), self.p.screenshot("/nonexistent/out.jpg", 1)):
                self.assertTrue(out.get("timeout"), out)
                self.assertIn("timed out after", out["error"])
            self.assertIsNone(self.p.cursor_position())

    def test_a_sips_hang_gives_a_timeout_error_and_the_workdir_is_removed(self):
        made = []
        real = macos_mod.tempfile.mkdtemp

        def spy(*a, **k):
            made.append(real(*a, **k))
            return made[-1]

        def run(argv, **kw):
            self.assertIsNotNone(kw.get("timeout"), argv)
            if argv[0].endswith("sips"):
                raise macos_mod.subprocess.TimeoutExpired(argv, kw["timeout"])
            return _proc()
        with mock.patch.object(macos_mod.subprocess, "run", side_effect=run), \
                mock.patch.object(macos_mod.tempfile, "mkdtemp", spy):
            out = self.p.screenshot("/nonexistent/out.jpg", 1)
        self.assertTrue(out.get("timeout"))
        self.assertIn("sips", out["error"])
        self.assertFalse(os.path.exists(made[0]))

    def test_key_passes_mods_to_key_js(self):
        with mock.patch.object(macos_mod.subprocess, "run", return_value=_proc(0, '{"ok": true}')) as run:
            self.p.key("a", {"cmd": True})
        argv = run.call_args[0][0]
        self.assertTrue(argv[3].endswith("_key.js"))
        self.assertEqual({"key": "a", "cmd": True}, json.loads(argv[4]))

    def test_scroll_counts_presses_and_reports_first_error(self):
        with mock.patch.object(self.p, "key", return_value={"ok": True}) as key, \
                mock.patch.object(macos_mod.time, "sleep"):
            out = self.p.scroll("up", 3)
        self.assertEqual({"ok": True, "presses": 3, "direction": "up"}, out)
        self.assertEqual("up", key.call_args[0][0])
        with mock.patch.object(self.p, "key", return_value={"error": "e"}), \
                mock.patch.object(macos_mod.time, "sleep"):
            out = self.p.scroll("down", 2)
        self.assertEqual({"ok": False, "presses": 2, "direction": "down", "error": "e"}, out)

    @unittest.skipIf(sys.platform == "win32", "POSIX permission bits do not exist on Windows")
    def test_screenshot_raw_capture_is_in_a_private_dir_that_is_removed(self):
        import os
        import stat
        seen = {}

        def fake(cmd, **kw):
            if cmd[0].endswith("screencapture"):
                raw = cmd[-1]
                d = os.path.dirname(raw)
                seen["dir"], seen["mode"] = d, stat.S_IMODE(os.stat(d).st_mode)
                seen["existed"] = os.path.lexists(raw)
            return _proc()
        with mock.patch.object(macos_mod.subprocess, "run", fake):
            self.assertEqual({"ok": True}, self.p.screenshot("/tmp/o.jpg", 1))
        self.assertEqual(0o700, seen["mode"])
        self.assertFalse(seen["existed"])
        self.assertFalse(os.path.exists(seen["dir"]))

    def test_screenshot_pins_display_and_downsamples(self):
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd)
            return _proc()
        with mock.patch.object(macos_mod.subprocess, "run", fake):
            self.assertEqual({"ok": True}, self.p.screenshot("/tmp/o.jpg", 2))
        self.assertEqual(["/usr/sbin/screencapture", "-x", "-C", "-D", "2"], calls[0][:5])
        self.assertEqual("/usr/bin/sips", calls[1][0])
        self.assertIn("/tmp/o.jpg", calls[1])
        with mock.patch.object(macos_mod.subprocess, "run", return_value=_proc(1, "", "nope ")):
            self.assertEqual({"error": "screencapture failed: nope"}, self.p.screenshot("/tmp/o.jpg", 1))


class CliSeamTests(unittest.TestCase):
    """The monolith must route native commands through PLATFORM and turn a
    stub's PlatformNotSupported into the usual JSON error."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_loader(
            "atlas_desktop_platform_cli_test",
            importlib.machinery.SourceFileLoader("atlas_desktop_platform_cli_test", str(ROOT / "desktop")))
        cls.desktop = importlib.util.module_from_spec(spec)
        sys.modules["atlas_desktop_platform_cli_test"] = cls.desktop
        spec.loader.exec_module(cls.desktop)

    def test_main_reports_unsupported_platform_as_json_error(self):
        d = self.desktop
        with mock.patch.object(d, "PLATFORM", get_platform("freebsd13")), \
                mock.patch.object(sys, "argv", ["desktop", "list-apps"]), \
                mock.patch("builtins.print") as pr, \
                self.assertRaises(SystemExit) as cm:
            d.main()
        self.assertEqual(1, cm.exception.code)
        err = json.loads(pr.call_args[0][0])["error"]
        self.assertIn("list_apps is not available on unknown", err)
        self.assertIn("No backend exists", err)

    def test_list_apps_goes_through_the_backend(self):
        d = self.desktop
        fake = mock.Mock()
        fake.list_apps.return_value = [{"name": "X"}]
        with mock.patch.object(d, "PLATFORM", fake), mock.patch("builtins.print") as pr:
            d.cmd_list_apps(None)
        self.assertEqual([{"name": "X"}], json.loads(pr.call_args[0][0]))


if __name__ == "__main__":
    unittest.main()
