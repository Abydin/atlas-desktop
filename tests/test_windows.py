"""Tests for the Windows backend with fakes: no ctypes, no PowerShell, no
Windows needed. They pin argument building, escaping, key mapping and the JSON
shapes. What actually ran on a real Windows machine is in the README."""

import base64
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from atlas_desktop.platform import get_platform  # noqa: E402
from atlas_desktop.platform import windows as win  # noqa: E402

HOSTILE = [
    'he said "hi"', "it's", "$(calc.exe)", "`n`r; Remove-Item *", "a'; Stop-Process -Name x; '",
    "line1\nline2", "caf\u00e9 \u2603 \U0001F600", "%PATH% & whoami | more", "{\"k\": [1,2]}", "",
]


class FakeNative(object):
    """Stands in for the ctypes layer. Records everything."""

    def __init__(self):
        self.events = []
        self.cursor = (5, 6)
        self.inject_limit = None
        self.windows = []
        self.names = {}
        self.fg = 0
        self.foreground_calls = []
        self.monitor_list = [{"x": 0, "y": 0, "w": 1920, "h": 1080, "primary": True, "scale": 1.5}]
        self.unlocked = True
        self.elevated = {}
        self.self_elevated = False
        self.scan = {"a": (0x41, False), "A": (0x41, True), "c": (0x43, False), "!": (0x31, True)}

    def send(self, events):
        self.events.extend(events)
        if self.inject_limit is not None:
            return min(self.inject_limit, len(events))
        return len(events)

    def get_cursor(self):
        return self.cursor

    def set_cursor(self, x, y):
        self.cursor = (x, y)
        return True

    def monitors(self):
        return self.monitor_list

    def input_desktop_ok(self):
        return self.unlocked

    def enum_windows(self):
        return self.windows

    def process_name(self, pid):
        return self.names.get(pid)

    def foreground_hwnd(self):
        return self.fg

    def activate(self, hwnd):
        self.foreground_calls.append(hwnd)
        self.fg = hwnd
        return True

    def vk_scan(self, ch):
        return self.scan.get(ch)

    def is_elevated(self, pid):
        return self.elevated.get(pid)

    def self_is_elevated(self):
        return self.self_elevated

    def last_error(self):
        return 5


def W(hwnd, pid, title, rect=(100, 100, 500, 400), **kw):
    d = {"hwnd": hwnd, "pid": pid, "title": title, "rect": rect, "visible": True,
         "cloaked": False, "toolwindow": False, "noactivate": False, "minimized": False, "hosted_pid": None}
    d.update(kw)
    return d


def make():
    n = FakeNative()
    return win.WindowsPlatform(native=n, runner=mock.Mock()), n


def down_up(events):
    return [(e[0], e[1], e[-1]) for e in events]


class ArgEncodingTests(unittest.TestCase):
    def test_args_travel_as_base64_never_as_text(self):
        for s in HOSTILE:
            argv = win.build_ps_argv("C:\\x\\_win.ps1", "find", {"name": s, "role": "button"})
            self.assertEqual(argv[-2], "find")
            blob = argv[-1]
            self.assertRegex(blob, r"^[A-Za-z0-9+/=]+$")
            self.assertEqual(s, json.loads(base64.b64decode(blob).decode("utf-8"))["name"])
            if len(s) > 2:
                for part in argv[:-1]:
                    self.assertNotIn(s, part)

    def test_powershell_path_is_absolute_even_when_the_file_is_missing(self):
        import ntpath
        with mock.patch.dict(os.environ, {"SystemRoot": "D:\\Missing"}):
            exe = win._powershell_exe()
        self.assertEqual("D:\\Missing\\System32\\WindowsPowerShell\\v1.0\\powershell.exe", exe)
        self.assertTrue(ntpath.isabs(exe))

    def test_argv_shape_is_a_file_invocation_not_a_command_string(self):
        argv = win.build_ps_argv("C:\\x\\_win.ps1", "press", {})
        self.assertTrue(argv[0].lower().endswith("powershell.exe"))
        import ntpath
        self.assertTrue(ntpath.isabs(argv[0]), argv[0])  # never a bare name searched in the cwd
        self.assertIn("-NoProfile", argv)
        self.assertIn("-File", argv)
        self.assertNotIn("-Command", argv)
        self.assertEqual("C:\\x\\_win.ps1", argv[argv.index("-File") + 1])


class KeyMappingTests(unittest.TestCase):
    def test_cmd_maps_to_ctrl_and_option_to_alt(self):
        p, n = make()
        out = p.key("a", {"cmd": True, "option": True, "shift": True})
        self.assertTrue(out["ok"])
        self.assertEqual(["ctrl", "shift", "alt"], out["mods"])
        seq = [(e[1], e[-1]) for e in n.events]
        self.assertEqual([(0x11, False), (0x10, False), (0x12, False), (0x41, False),
                          (0x41, True), (0x12, True), (0x10, True), (0x11, True)], seq)

    def test_cmd_and_control_together_press_ctrl_once(self):
        p, n = make()
        out = p.key("c", {"cmd": True, "control": True})
        self.assertEqual(["ctrl"], out["mods"])
        self.assertEqual(2 + 2, len(n.events))

    def test_named_keys(self):
        p, n = make()
        for name, vk in (("return", 0x0D), ("enter", 0x0D), ("tab", 0x09), ("space", 0x20),
                         ("escape", 0x1B), ("esc", 0x1B), ("left", 0x25), ("up", 0x26),
                         ("right", 0x27), ("down", 0x28), ("home", 0x24), ("end", 0x23),
                         ("pageup", 0x21), ("pagedown", 0x22), ("f5", 0x74), ("backspace", 0x08),
                         ("del", 0x2E)):
            n.events = []
            self.assertTrue(p.key(name.upper(), {})["ok"], name)
            self.assertEqual(vk, n.events[0][1], name)

    def test_delete_keeps_macos_meaning_and_forwarddelete_is_del(self):
        p, n = make()
        p.key("delete", {})
        self.assertEqual(0x08, n.events[0][1])
        n.events = []
        p.key("forwarddelete", {})
        self.assertEqual(0x2E, n.events[0][1])

    def test_extended_flag_only_on_navigation_keys(self):
        p, n = make()
        p.key("left", {})
        self.assertTrue(n.events[0][2])
        n.events = []
        p.key("tab", {})
        self.assertFalse(n.events[0][2])

    def test_uppercase_or_symbol_char_adds_shift(self):
        p, n = make()
        out = p.key("A", {})
        self.assertEqual(["shift"], out["mods"])
        self.assertEqual(0x10, n.events[0][1])

    def test_unknown_key_is_an_error_and_sends_nothing(self):
        p, n = make()
        out = p.key("notakey", {})
        self.assertIn("error", out)
        self.assertEqual([], n.events)
        self.assertIn("error", p.key("", {}))

    def test_partial_injection_releases_modifiers_and_errors(self):
        p, n = make()
        n.inject_limit = 1
        out = p.key("a", {"cmd": True})
        self.assertIn("error", out)
        self.assertIn("SendInput", out["error"])
        # modifier release events were still attempted
        ups = [e for e in n.events if e[-1] is True and e[1] == 0x11]
        self.assertTrue(ups)


class InputTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(win.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_type_text_is_paced_per_character(self):
        p, n = make()
        p.type_text("abc")
        self.assertEqual(3, len([c for c in self.sleep.call_args_list if c[0][0] == win.DEFAULT_TYPE_DELAY]))
        with mock.patch.dict(win.os.environ, {"ATLAS_DESKTOP_TYPE_DELAY": "0.05"}):
            self.assertEqual(0.05, win.type_delay())
        with mock.patch.dict(win.os.environ, {"ATLAS_DESKTOP_TYPE_DELAY": "junk"}):
            self.assertEqual(win.DEFAULT_TYPE_DELAY, win.type_delay())

    def test_type_text_uses_unicode_units_and_maps_newline_tab(self):
        p, n = make()
        self.assertEqual({"ok": True}, p.type_text("a\n\t\u2603"))
        kinds = [(e[0], e[1]) for e in n.events if not e[-1]]
        self.assertEqual([("char", ord("a")), ("key", 0x0D), ("key", 0x09), ("char", 0x2603)], kinds)

    def test_type_text_astral_char_is_a_surrogate_pair(self):
        p, n = make()
        p.type_text("\U0001F600")
        units = [e[1] for e in n.events if e[0] == "char" and not e[-1]]
        self.assertEqual([0xD83D, 0xDE00], units)

    def test_type_text_reports_blocked_injection(self):
        p, n = make()
        n.inject_limit = 0
        out = p.type_text("hi")
        self.assertIn("error", out)

    def test_click_moves_then_presses(self):
        p, n = make()
        self.assertEqual({"ok": True}, p.click_xy(10, 20))
        self.assertEqual((10, 20), n.cursor)
        self.assertEqual([("mouse", "left_down", None), ("mouse", "left_up", None)],
                         [(e[0], e[1], e[2]) for e in n.events])

    def test_double_and_right_click(self):
        p, n = make()
        p.click_xy(1, 2, double=True)
        self.assertEqual(["left_down", "left_up"] * 2, [e[1] for e in n.events])
        n.events = []
        p.click_xy(1, 2, right=True)
        self.assertEqual(["right_down", "right_up"], [e[1] for e in n.events])

    def test_scroll_is_a_real_wheel_event_and_matches_macos_shape(self):
        p, n = make()
        out = p.scroll("down", 3)
        self.assertEqual({"ok": True, "presses": 3, "direction": "down"}, out)
        self.assertEqual([("wheel", -120)] * 3, [(e[1], e[2]) for e in n.events])
        n.events = []
        p.scroll("up", 1)
        self.assertEqual(120, n.events[0][2])

    def test_scroll_failure_shape(self):
        p, n = make()
        n.inject_limit = 0
        out = p.scroll("up", 2)
        self.assertFalse(out["ok"])
        self.assertIn("error", out)
        self.assertEqual("up", out["direction"])

    def test_cursor_position(self):
        p, n = make()
        n.cursor = (7, 8)
        self.assertEqual({"x": 7, "y": 8}, p.cursor_position())
        n.get_cursor = lambda: None
        self.assertIsNone(p.cursor_position())

    def test_locked_session_is_reported_not_silently_ignored(self):
        p, n = make()
        n.unlocked = False
        for out in (p.click_xy(1, 1), p.type_text("x"), p.key("a", {}), p.scroll("up", 1)):
            self.assertIn("error", out)
            self.assertIn("interactive", out["error"])
        self.assertEqual([], n.events)

    def test_guard_carries_the_specific_reason_when_the_session_check_knows_it(self):
        p, n = make()
        n.unlocked = False
        n.session_state = lambda: {"error": "locked", "reason": "session_locked"}
        for out in (p.click_xy(1, 1), p.type_text("x"), p.screenshot("x.jpg", 1)):
            self.assertEqual(out["reason"], "session_locked")
        self.assertEqual([], n.events)

    def test_guard_falls_back_to_no_interactive_desktop(self):
        p, n = make()
        n.unlocked = False
        n.session_state = lambda: None
        self.assertEqual(p.click_xy(1, 1)["reason"], "no_interactive_desktop")

    def test_guard_is_quiet_on_an_unlocked_desktop(self):
        p, n = make()
        n.session_state = lambda: (_ for _ in ()).throw(AssertionError("must not be asked"))
        self.assertEqual({"ok": True}, {k: v for k, v in p.click_xy(1, 1).items() if k == "ok"})


class AppWindowTests(unittest.TestCase):
    def setUp(self):
        self.p, self.n = make()
        self.n.names = {10: "notepad.exe", 20: "chrome.exe", 30: "ApplicationFrameHost.exe", 40: "CalculatorApp.exe"}
        self.n.windows = [
            W(1, 10, "Untitled - Notepad"),
            W(2, 20, "Tab - Chrome"),
            W(3, 10, "", visible=False),
            W(4, 20, "ghost", cloaked=True),
            W(5, 30, "Calculator", hosted_pid=40),
            W(6, 20, "tool", toolwindow=True),
            W(7, 10, "Second", rect=(0, 0, 1920, 1080)),
        ]
        self.n.fg = 1

    def test_list_apps_shape_and_filtering(self):
        apps = self.p.list_apps()
        self.assertEqual([{"name": "notepad", "bundleId": "notepad.exe", "active": True, "pid": 10},
                          {"name": "chrome", "bundleId": "chrome.exe", "active": False, "pid": 20},
                          {"name": "CalculatorApp", "bundleId": "CalculatorApp.exe", "active": False, "pid": 40}],
                         apps)

    def test_windows_of_shape_and_fullscreen(self):
        out = self.p.windows_of("Notepad")
        self.assertEqual("notepad", out["app"])
        w0, w1 = out["windows"]
        self.assertEqual({"title": "Untitled - Notepad", "x": 100, "y": 100, "w": 400, "h": 300,
                          "fullScreen": False, "index": 0, "elevated": None}, w0)
        self.assertTrue(w1["fullScreen"])
        self.assertEqual(1, w1["index"])

    def test_windows_of_accepts_exe_name_and_default_is_foreground(self):
        self.assertEqual("notepad", self.p.windows_of("notepad.exe")["app"])
        self.assertEqual("notepad", self.p.windows_of(None)["app"])

    def test_not_running_is_an_error_and_never_launches(self):
        with mock.patch.object(win.subprocess, "Popen") as popen, \
                mock.patch.object(win.subprocess, "run") as run:
            self.assertEqual({"error": "process not found: Nope"}, self.p.windows_of("Nope"))
            self.assertEqual({"error": "process not found: Nope"}, self.p.focus_app("Nope"))
            self.p.press_element("Nope", "button", "x", 0)
            self.p.find_elements("Nope", "button", None, 5, 0)
        popen.assert_not_called()
        run.assert_not_called()
        self.assertEqual([], self.n.foreground_calls)

    def test_focus_activates_the_apps_top_window_and_verifies(self):
        self.n.fg = 2
        self.assertEqual({"ok": True, "app": "notepad"}, self.p.focus_app("notepad"))
        self.assertEqual([1], self.n.foreground_calls)

    def test_focus_reports_when_foreground_did_not_change(self):
        self.n.activate = lambda hwnd: True  # claims success, foreground stays 2
        self.n.fg = 2
        out = self.p.focus_app("notepad")
        self.assertIn("could not activate", out["error"])

    def test_elevated_target_is_flagged(self):
        self.n.elevated = {10: True}
        out = self.p.windows_of("notepad")
        self.assertTrue(out["windows"][0]["elevated"])
        self.n.fg = 2
        focus = self.p.focus_app("notepad")
        self.assertIn("elevated", focus.get("warning", ""))

    def test_frame_without_core_window_child_resolves_by_title(self):
        # seen live on Windows 11: the app's real window is a cloaked top-level
        # sibling with the same title, not a child of the frame
        self.n.names[50] = "XboxPcApp.exe"
        self.n.windows = [W(8, 30, "XBOX"), W(9, 50, "XBOX", cloaked=True), W(10, 30, "Other")]
        names = [a["name"] for a in self.p.list_apps()]
        self.assertEqual(["XboxPcApp", "ApplicationFrameHost"], names)
        self.assertEqual("XboxPcApp", self.p.windows_of("xboxpcapp")["app"])

    def test_popup_and_tooltip_windows_sort_after_the_main_window(self):
        # seen live: Notepad's tooltip hosts ("Pop-upHost") come first in z-order,
        # so window index 0 was a tooltip with no menu bar in it
        self.n.windows = [W(20, 10, "Pop-upHost", noactivate=True), W(21, 10, "Pop-upHost", noactivate=True),
                          W(22, 10, "main.txt - Notepad")]
        out = self.p.windows_of("notepad")["windows"]
        self.assertEqual(["main.txt - Notepad", "Pop-upHost", "Pop-upHost"], [w["title"] for w in out])
        self.assertEqual([0, 1, 2], [w["index"] for w in out])
        self.p._runner.return_value = {"matches": []}
        self.p.find_elements("notepad", "button", None, 5, 0)
        self.assertEqual([22, 20, 21], self.p._runner.call_args[0][1]["hwnds"])

    def test_hosted_app_resolves_through_the_frame_window(self):
        out = self.p.windows_of("CalculatorApp")
        self.assertEqual("Calculator", out["windows"][0]["title"])


class ScreenTests(unittest.TestCase):
    def test_screen_width_and_native_query_screen_shape(self):
        p, n = make()
        n.monitor_list = [
            {"x": 0, "y": 0, "w": 1920, "h": 1080, "primary": True, "scale": 1.5},
            {"x": 1920, "y": 0, "w": 1000, "h": 800, "primary": False, "scale": 1.0},
        ]
        self.assertEqual({"widthPoints": 1920}, p.screen_width_points())
        self.assertEqual({"widthPoints": 1920}, p.screen_width_points(0))
        self.assertEqual({"widthPoints": 1000}, p.screen_width_points(2))
        self.assertIn("error", p.screen_width_points(3))
        self.assertEqual({"widthPoints": 1920, "heightPoints": 1080, "backingScaleFactor": 1.5,
                          "originXQuartz": 0, "originYQuartz": 0, "screenIndex": 0},
                         p.native_query("screen", {"index": 0}))
        at = p.native_query("screen", {"atX": 2000, "atY": 10})
        self.assertEqual(1, at["screenIndex"])
        self.assertTrue(at["trustworthy"])
        off = p.native_query("screen", {"atX": 99999, "atY": 10})
        self.assertFalse(off["trustworthy"])

    def test_screenshot_builds_args_and_returns_ok(self):
        p, n = make()
        p._runner.return_value = {"ok": True}
        self.assertEqual({"ok": True}, p.screenshot("C:\\o\\shot.jpg", 1))
        cmd, args = p._runner.call_args[0][:2]
        self.assertEqual("screenshot", cmd)
        self.assertEqual({"out": "C:\\o\\shot.jpg", "left": 0, "top": 0, "width": 1920,
                          "height": 1080, "maxSide": 1600, "format": "jpeg", "quality": 60}, args)
        p.screenshot("C:\\o\\shot.PNG", 1)
        self.assertEqual("png", p._runner.call_args[0][1]["format"])
        self.assertIn("error", p.screenshot("x.jpg", 9))

    def test_screenshot_refuses_a_locked_screen(self):
        p, n = make()
        n.unlocked = False
        self.assertIn("interactive", p.screenshot("x.jpg", 1)["error"])
        p._runner.assert_not_called()


class UiaTests(unittest.TestCase):
    def test_find_press_pass_args_to_the_script_and_return_its_json(self):
        p, n = make()
        n.names = {10: "notepad.exe"}
        n.windows = [W(1, 10, "x")]
        p._runner.return_value = {"app": "notepad", "matches": []}
        self.assertEqual({"app": "notepad", "matches": []}, p.find_elements("Notepad", "button", "Fi'le", 7, 1))
        cmd, args = p._runner.call_args[0][:2]
        self.assertEqual("find", cmd)
        self.assertEqual({"app": "notepad", "hwnds": [1], "role": "button", "name": "Fi'le",
                          "limit": 7, "windowIndex": 1}, args)
        p._runner.return_value = {"ok": True}
        p.press_element("notepad", "menuitem", "File", 2)
        cmd, args = p._runner.call_args[0][:2]
        self.assertEqual(("press", "menuitem", "File", 2), (cmd, args["role"], args["name"], args["index"]))

    def test_snapshot_is_find_without_filters(self):
        p, n = make()
        n.names = {10: "notepad.exe"}
        n.windows = [W(1, 10, "x")]
        p._runner.return_value = {"matches": []}
        p.snapshot("notepad", 9, 0)
        args = p._runner.call_args[0][1]
        self.assertIsNone(args["role"])
        self.assertIsNone(args["name"])

    def test_runner_error_shapes(self):
        proc = type("R", (), {"returncode": 1, "stdout": b"", "stderr": b"boom"})()
        with mock.patch.object(win.subprocess, "run", return_value=proc):
            out = win.run_powershell("find", {})
        self.assertEqual({"error": "powershell failed: boom"}, out)
        proc = type("R", (), {"returncode": 0, "stdout": b"garbage", "stderr": b""})()
        with mock.patch.object(win.subprocess, "run", return_value=proc):
            self.assertTrue(win.run_powershell("find", {})["error"].startswith("could not parse UIA output: "))
        proc = type("R", (), {"returncode": 0, "stdout": '{"ok": true, "n": "\u00e9"}'.encode("utf-8"), "stderr": b""})()
        with mock.patch.object(win.subprocess, "run", return_value=proc) as run:
            self.assertEqual({"ok": True, "n": "\u00e9"}, win.run_powershell("press", {"a": 1}))
        self.assertTrue(run.call_args[1]["creationflags"] & 0x08000000)  # CREATE_NO_WINDOW
        self.assertFalse(run.call_args[1].get("shell"))

    def test_runner_timeout_is_an_error(self):
        with mock.patch.object(win.subprocess, "run", side_effect=win.subprocess.TimeoutExpired("p", 1)):
            self.assertIn("timed out", win.run_powershell("press", {})["error"])


class SelectionTests(unittest.TestCase):
    def test_windows_backend_is_implemented_and_reports_capabilities(self):
        p = get_platform("win32")
        self.assertTrue(p.implemented)
        caps = win.WindowsPlatform(native=FakeNative(), runner=mock.Mock()).capabilities()
        self.assertEqual("windows", caps["platform"])
        self.assertTrue(caps["implemented"])


if __name__ == "__main__":
    unittest.main()
