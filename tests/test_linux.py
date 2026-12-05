"""Tests for the Linux backend with fakes: tool detection, command lines, key
mapping, output parsing and the honest errors for missing tools. What ran on a
real X display is in the README."""

import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from atlas_desktop.platform import get_platform  # noqa: E402
from atlas_desktop.platform import linux as lin  # noqa: E402

ALL = ("xdotool", "wmctrl", "xclip", "xprop", "xwininfo", "xrandr", "import", "maim", "scrot", "convert")

XRANDR = """Screen 0: minimum 16 x 16, current 3840 x 1080, maximum 32767 x 32767
HDMI-1 connected 1920x1080+1920+0 (normal left inverted right x axis y axis) 527mm x 296mm
   1920x1080     60.00*+
DP-1 connected primary 1920x1080+0+0 (normal left inverted right x axis y axis) 527mm x 296mm
   1920x1080     60.00*+
DP-2 disconnected (normal left inverted right x axis y axis)
"""

WMCTRL = (
    "0x03a00003  0 4242 10   20   800  600  xterm.XTerm   host AtlasXtermTest\n"
    "0x03a00004  0 4343 0    0    1920 1080 firefox.Firefox host Mozilla Firefox - a title with  spaces\n"
)

TREE = """
xwininfo: Window id: 0x390 (the root window) (has no name)

  Root window id: 0x390 (the root window) (has no name)
  Parent window id: 0x0 (none)
     4 children:
     0x200028 (has no name): ()  440x231+-32768+-32768  +-32768+-32768
        1 child:
        0x40000c "AtlasXtermTest": ("xterm" "XTerm")  364x134+38+59  +-32730+-32709
           1 child:
           0x40001b (has no name): ()  364x134+0+0  +-32730+-32709
     0x200027 "Weston WM": ()  10x10+0+0  +0+0
"""


class Fake(object):
    """Records commands and answers by program name."""

    def __init__(self, tools=ALL, env=None, answers=None):
        self.tools = set(tools)
        self.env = {"DISPLAY": ":0"} if env is None else env
        self.answers = answers or {}
        self.calls = []

    def which(self, t):
        return "/usr/bin/" + t if t in self.tools else None

    def run(self, argv, timeout=30):
        self.calls.append(list(argv))
        ans = self.answers.get(argv[0], (0, "", ""))
        if callable(ans):
            ans = ans(argv)
        return ans

    def backend(self, comm=None):
        return lin.LinuxPlatform(run=self.run, which=self.which, environ=self.env,
                                 comm=comm or (lambda pid: {"4242": "xterm", "4343": "firefox"}.get(str(pid))))


def writes_last_arg(rc=0, err=""):
    """A fake tool that leaves a non-empty file at its last argument, as a working capture does."""
    def run(argv):
        with open(argv[-1], "wb") as fh:
            fh.write(b"img")
        return (rc, "", err)
    return run


class DetectionTests(unittest.TestCase):
    def test_detect_reports_present_and_missing(self):
        f = Fake(tools=("xclip", "xprop"))
        d = f.backend().detect()
        self.assertEqual("x11", d["session"])
        self.assertTrue(d["tools"]["xclip"])
        self.assertFalse(d["tools"]["xdotool"])
        self.assertEqual("/usr/bin/xclip", d["paths"]["xclip"])

    def test_session_types(self):
        self.assertEqual("wayland", Fake(env={"WAYLAND_DISPLAY": "wayland-0"}).backend().detect()["session"])
        self.assertEqual("x11", Fake(env={"DISPLAY": ":0", "WAYLAND_DISPLAY": "w"}).backend().detect()["session"])
        self.assertIsNone(Fake(env={}).backend().detect()["session"])

    def test_backend_is_selected_and_implemented_flag_is_set(self):
        self.assertEqual("linux", get_platform("linux").name)
        self.assertTrue(get_platform("linux").implemented)

    def test_capabilities_do_not_claim_missing_tools(self):
        c = Fake(tools=("xclip",)).backend().capabilities()
        self.assertFalse(c["tools"]["xdotool"])
        self.assertFalse(c["input"])
        self.assertFalse(c["elementTree"])
        self.assertTrue(Fake().backend().capabilities()["input"])


class MissingToolTests(unittest.TestCase):
    def test_every_input_method_names_the_missing_tool_and_runs_nothing(self):
        f = Fake(tools=("xclip",))
        b = f.backend()
        for out in (b.click_xy(1, 2), b.type_text("x"), b.key("a", {}), b.scroll("up", 1)):
            self.assertIn("xdotool", out["error"])
            self.assertIn("never installs", out["error"])
        self.assertIsNone(b.cursor_position())
        self.assertEqual([], f.calls)

    def test_wayland_only_session_is_refused_with_a_reason(self):
        f = Fake(env={"WAYLAND_DISPLAY": "wayland-0"})
        out = f.backend().click_xy(1, 2)
        self.assertIn("Wayland", out["error"])
        self.assertEqual([], f.calls)

    def test_no_display_is_refused(self):
        out = Fake(env={}).backend().type_text("x")
        self.assertIn("DISPLAY", out["error"])

    def test_element_tree_is_honestly_unavailable(self):
        b = Fake().backend()
        for out in (b.find_elements("xterm", None, None, 5, 0), b.press_element("xterm", "button", "x", 0),
                    b.snapshot("xterm", 5, 0)):
            self.assertIn("AT-SPI", out["error"])


class InputTests(unittest.TestCase):
    def test_click_commands(self):
        f = Fake()
        b = f.backend()
        self.assertEqual({"ok": True}, b.click_xy(10, 20))
        b.click_xy(10, 20, double=True)
        b.click_xy(10, 20, right=True)
        self.assertEqual(["xdotool", "mousemove", "--sync", "10", "20", "click", "1"], f.calls[0])
        self.assertEqual(["xdotool", "mousemove", "--sync", "10", "20", "click", "--repeat", "2", "--delay", "60", "1"],
                         f.calls[1])
        self.assertEqual("3", f.calls[2][-1])

    def test_type_text_passes_text_as_one_argv_after_double_dash(self):
        f = Fake()
        b = f.backend()
        for s in ("it's \"q\" $(x) `y`; | & é", "-rf --version", "line1\nline2", ""):
            f.calls = []
            if s == "":
                self.assertEqual({"ok": True}, b.type_text(s))
                self.assertEqual([], f.calls)
                continue
            self.assertEqual({"ok": True}, b.type_text(s))
            self.assertEqual(["xdotool", "type", "--delay", "12", "--", s], f.calls[0])

    def test_failed_command_is_an_error_dict(self):
        f = Fake(answers={"xdotool": (1, "", "Can't open display")})
        out = f.backend().click_xy(1, 1)
        self.assertEqual({"error": "xdotool failed: Can't open display"}, out)

    def test_cmd_maps_to_ctrl_option_to_alt(self):
        f = Fake()
        b = f.backend()
        out = b.key("a", {"cmd": True, "option": True, "shift": True})
        self.assertEqual(["xdotool", "key", "ctrl+shift+alt+a"], f.calls[0])
        self.assertEqual({"ok": True, "key": "a", "mods": ["ctrl", "shift", "alt"]}, out)
        f.calls = []
        b.key("c", {"cmd": True, "control": True})
        self.assertEqual("ctrl+c", f.calls[0][-1])

    def test_named_and_punctuation_keys(self):
        f = Fake()
        b = f.backend()
        for k, want in (("return", "Return"), ("ENTER", "KP_Enter"), ("delete", "BackSpace"),
                        ("forwarddelete", "Delete"), ("pageup", "Prior"), ("pagedown", "Next"),
                        ("escape", "Escape"), ("space", "space"), ("f5", "F5"), (".", "period"),
                        ("-", "minus"), ("A", "A"), ("7", "7")):
            f.calls = []
            self.assertTrue(b.key(k, {})["ok"], k)
            self.assertEqual(want, f.calls[0][-1], k)

    def test_unknown_key_errors_and_runs_nothing(self):
        f = Fake()
        b = f.backend()
        self.assertIn("unknown key", b.key("notakey", {})["error"])
        self.assertIn("error", b.key("", {}))
        self.assertEqual([], f.calls)

    def test_scroll_uses_wheel_buttons_and_macos_shape(self):
        f = Fake()
        b = f.backend()
        self.assertEqual({"ok": True, "presses": 3, "direction": "down"}, b.scroll("down", 3))
        self.assertEqual(["xdotool", "click", "--repeat", "3", "--delay", "10", "5"], f.calls[0])
        b.scroll("up", 1)
        self.assertEqual("4", f.calls[1][-1])
        f2 = Fake(answers={"xdotool": (1, "", "boom")})
        out = f2.backend().scroll("up", 2)
        self.assertFalse(out["ok"])
        self.assertEqual("up", out["direction"])

    def test_cursor_position_parse(self):
        f = Fake(answers={"xdotool": (0, "X=12\nY=34\nSCREEN=0\nWINDOW=1\n", "")})
        self.assertEqual({"x": 12, "y": 34}, f.backend().cursor_position())
        self.assertEqual(["xdotool", "getmouselocation", "--shell"], f.calls[0])
        f = Fake(answers={"xdotool": (0, "garbage", "")})
        self.assertIsNone(f.backend().cursor_position())
        f = Fake(answers={"xdotool": (1, "", "x")})
        self.assertIsNone(f.backend().cursor_position())


class ScreenTests(unittest.TestCase):
    def setUp(self):
        self.f = Fake(answers={"xrandr": (0, XRANDR, "")})
        self.b = self.f.backend()

    def test_displays_primary_first_and_width(self):
        self.assertEqual({"widthPoints": 1920}, self.b.screen_width_points())
        self.assertEqual({"widthPoints": 1920}, self.b.screen_width_points(2))
        self.assertIn("error", self.b.screen_width_points(3))
        info = self.b.native_query("screen", {"index": 1})
        self.assertEqual({"widthPoints": 1920, "heightPoints": 1080, "originXQuartz": 1920,
                          "originYQuartz": 0, "screenIndex": 1}, info)
        self.assertEqual(1, self.b.native_query("screen", {"atX": 2000, "atY": 5})["screenIndex"])
        self.assertFalse(self.b.native_query("screen", {"atX": 9999, "atY": 5})["trustworthy"])

    def test_no_xrandr_is_an_error_not_a_guess(self):
        out = Fake(tools=("xdotool",)).backend().screen_width_points()
        self.assertIn("xrandr", out["error"])

    def test_screenshot_with_imagemagick_import_is_one_command_to_1600(self):
        f = Fake(tools=("import", "xrandr"), answers={"xrandr": (0, XRANDR, ""), "import": writes_last_arg()})
        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "o.jpg")
            out = f.backend().screenshot(dest, 1)
            self.assertEqual({"ok": True}, out)
            self.assertTrue(os.path.getsize(dest) > 0)
        argv = f.calls[-1]
        self.assertEqual("import", argv[0])
        self.assertIn("1600x1600>", argv)
        self.assertTrue(argv[-1].endswith(".jpg"))

    def test_screenshot_second_display_crops(self):
        f = Fake(tools=("import", "xrandr"), answers={"xrandr": (0, XRANDR, ""), "import": writes_last_arg()})
        with tempfile.TemporaryDirectory() as d:
            f.backend().screenshot(os.path.join(d, "o.jpg"), 2)
        self.assertIn("1920x1080+1920+0", f.calls[-1])

    def test_screenshot_maim_then_convert(self):
        f = Fake(tools=("maim", "convert", "xrandr"),
                 answers={"xrandr": (0, XRANDR, ""), "maim": writes_last_arg(), "convert": writes_last_arg()})
        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "o.jpg")
            self.assertEqual({"ok": True}, f.backend().screenshot(dest, 1))
            self.assertTrue(os.path.getsize(dest) > 0)
        self.assertEqual("maim", f.calls[-2][0])
        self.assertEqual("convert", f.calls[-1][0])
        self.assertIn("1600x1600>", f.calls[-1])

    def test_import_that_exits_zero_without_a_file_falls_through_to_maim(self):
        # WSLg: `import -window root x.jpg` prints "missing an image filename", rc 0, no file.
        f = Fake(tools=("import", "maim", "scrot", "convert", "xrandr"),
                 answers={"xrandr": (0, XRANDR, ""), "import": (0, "", "import: missing an image filename"),
                          "maim": writes_last_arg(), "convert": writes_last_arg()})
        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "o.jpg")
            self.assertEqual({"ok": True}, f.backend().screenshot(dest, 1))
            self.assertTrue(os.path.getsize(dest) > 0)
        names = [c[0] for c in f.calls if c[0] != "xrandr"]
        self.assertEqual(["import", "maim", "convert"], names)

    def test_import_failing_with_an_error_falls_through_to_scrot(self):
        f = Fake(tools=("import", "scrot", "convert", "xrandr"),
                 answers={"xrandr": (0, "Screen 0\nDP-1 connected primary 1920x1080+0+0 (normal)\n", ""),
                          "import": (1, "", "import: unable to open X server"),
                          "scrot": writes_last_arg(), "convert": writes_last_arg()})
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual({"ok": True}, f.backend().screenshot(os.path.join(d, "o.png"), 1))
        self.assertEqual(["import", "scrot", "convert"], [c[0] for c in f.calls if c[0] != "xrandr"])

    def test_a_zero_byte_or_missing_raw_capture_never_reaches_convert(self):
        def empty(argv):
            open(argv[-1], "wb").close()
            return (0, "", "")
        f = Fake(tools=("maim", "convert", "xrandr"),
                 answers={"xrandr": (0, XRANDR, ""), "maim": empty, "convert": writes_last_arg()})
        with tempfile.TemporaryDirectory() as d:
            out = f.backend().screenshot(os.path.join(d, "o.jpg"), 1)
            self.assertFalse(os.path.exists(os.path.join(d, "o.jpg")))
        self.assertIn("maim", out["error"])
        self.assertNotIn("convert", [c[0] for c in f.calls])

    def test_a_stale_file_at_the_destination_is_not_mistaken_for_a_capture(self):
        f = Fake(tools=("import", "xrandr"), answers={"xrandr": (0, XRANDR, ""), "import": (0, "", "")})
        with tempfile.TemporaryDirectory() as d:
            dest = os.path.join(d, "o.jpg")
            with open(dest, "wb") as fh:
                fh.write(b"old")
            out = f.backend().screenshot(dest, 1)
        self.assertIn("error", out)

    def test_all_routes_failing_names_every_route_tried(self):
        f = Fake(tools=("import", "maim", "scrot", "convert", "xrandr"),
                 answers={"xrandr": (0, "Screen 0\nDP-1 connected primary 1920x1080+0+0 (normal)\n", ""),
                          "import": (0, "", "missing an image filename"),
                          "maim": (1, "", "maim: cannot open display"), "scrot": (0, "", "")})
        out = f.backend().screenshot("/tmp/o.jpg", 1)
        for word in ("import", "maim", "scrot", "every route", "missing an image filename"):
            self.assertIn(word, out["error"])

    def test_convert_rc_zero_but_no_output_is_a_failed_route(self):
        f = Fake(tools=("maim", "convert", "xrandr"),
                 answers={"xrandr": (0, XRANDR, ""), "maim": writes_last_arg(), "convert": (0, "", "")})
        out = f.backend().screenshot("/tmp/o.jpg", 1)
        self.assertIn("convert", out["error"])

    @unittest.skipIf(sys.platform == "win32", "POSIX permission bits do not exist on Windows")
    def test_capture_path_is_in_a_private_dir_that_is_removed(self):
        import os
        import stat
        seen = {}

        def runner(argv):
            if argv[0] == "maim":
                path = argv[-1]
                d = os.path.dirname(path)
                seen["dir"], seen["path"] = d, path
                seen["mode"] = stat.S_IMODE(os.stat(d).st_mode)
                seen["path_existed"] = os.path.lexists(path)
                seen["tmp_parent"] = os.path.realpath(os.path.dirname(d)) == os.path.realpath(__import__("tempfile").gettempdir())
                open(path, "wb").write(b"raw")
            return (0, "", "")
        f = Fake(tools=("maim", "convert", "xrandr"),
                 answers={"xrandr": (0, XRANDR, ""), "maim": runner, "convert": writes_last_arg()})
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual({"ok": True}, f.backend().screenshot(os.path.join(d, "o.jpg"), 1))
        self.assertEqual(0o700, seen["mode"])
        self.assertFalse(seen["path_existed"])
        self.assertTrue(os.path.basename(seen["dir"]).startswith("atlas-desktop-"))
        self.assertNotEqual(os.path.realpath(seen["dir"]), os.path.realpath(__import__("tempfile").gettempdir()))
        self.assertFalse(os.path.exists(seen["dir"]))

    def test_private_dir_is_removed_when_the_capture_fails(self):
        import os
        seen = {}

        def runner(argv):
            seen["dir"] = os.path.dirname(argv[-1])
            return (1, "", "boom")
        f = Fake(tools=("scrot", "convert", "xrandr"), answers={"xrandr": (0, "Screen 0\nDP-1 connected primary 1920x1080+0+0 (normal)\n", ""), "scrot": runner})
        out = f.backend().screenshot("/tmp/o.jpg", 1)
        self.assertIn("scrot failed", out["error"])
        self.assertFalse(os.path.exists(seen["dir"]))

    def test_screenshot_without_a_tool_names_what_is_needed(self):
        out = Fake(tools=("xdotool", "xrandr"), answers={"xrandr": (0, XRANDR, "")}).backend().screenshot("/tmp/o.jpg", 1)
        self.assertIn("ImageMagick", out["error"])
        self.assertIn("never installs", out["error"])


class WindowIdPatternTests(unittest.TestCase):
    def test_a_window_id_with_a_trailing_newline_is_never_handed_to_a_command(self):
        # `$` matches before a final newline; whatever the pattern, such an id
        # must be refused before it reaches wmctrl or xdotool.
        f = Fake()
        p = f.backend()
        for bad in ("0x1f\n", "0x1f ", "0x", "1f", ""):
            with mock.patch.object(p, "_x_ready", return_value=None), \
                    mock.patch.object(p, "_resolve", return_value=("xterm", [{"id": bad}])):
                out = p.focus_app("xterm")
            self.assertIn("not a hex X window id", out.get("error", ""), repr(bad))
        self.assertEqual([], f.calls)


class WindowTests(unittest.TestCase):
    def test_wmctrl_listing_apps_and_windows(self):
        f = Fake(answers={"wmctrl": (0, WMCTRL, ""), "xprop": (0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3a00003\n", "")})
        b = f.backend()
        self.assertEqual(["wmctrl", "-l", "-p", "-G", "-x"], f.calls[0] if b.list_apps() else None)
        apps = b.list_apps()
        self.assertEqual([{"name": "xterm", "bundleId": "xterm.XTerm", "active": True, "pid": 4242},
                          {"name": "firefox", "bundleId": "firefox.Firefox", "active": False, "pid": 4343}], apps)
        w = b.windows_of("XTERM")
        self.assertEqual({"app": "xterm", "windows": [{"title": "AtlasXtermTest", "x": 10, "y": 20, "w": 800,
                                                       "h": 600, "fullScreen": None, "index": 0}]}, w)
        self.assertEqual("Mozilla Firefox - a title with  spaces", b.windows_of("firefox")["windows"][0]["title"])

    def test_xwininfo_fallback_parses_only_windows_with_a_class(self):
        def xprop(argv):
            if "_NET_ACTIVE_WINDOW" in argv:
                return (0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x0\n", "")
            return (0, '_NET_WM_PID(CARDINAL) = 312\nWM_STATE(WM_STATE):\n\t\twindow state: Normal\n_NET_WM_STATE(ATOM) = \n', "")
        f = Fake(tools=("xprop", "xwininfo"), answers={"xwininfo": (0, TREE, ""), "xprop": xprop},
                 )
        b = f.backend(comm=lambda pid: "xterm")
        apps = b.list_apps()
        self.assertEqual([{"name": "xterm", "bundleId": "xterm.XTerm", "active": False, "pid": 312}], apps)
        w = b.windows_of("xterm")["windows"][0]
        self.assertEqual("AtlasXtermTest", w["title"])
        self.assertFalse(w["fullScreen"])
        # +-32730 is a rootless-server placeholder: reported as unknown, never as a position
        self.assertIsNone(w["x"])
        self.assertIsNone(w["y"])
        self.assertEqual(364, w["w"])
        full = b.windows_of("xterm")["windows"][0]
        self.assertIs(False, full["positionTrusted"])

    def _wslg_answers(self, wm_rc=1, wm_out=""):
        def xprop(argv):
            if "_NET_ACTIVE_WINDOW" in argv:
                return (0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x0\n", "")
            return (0, '_NET_WM_PID(CARDINAL) = 312\nWM_STATE(WM_STATE):\n\t\twindow state: Normal\n', "")
        return {"wmctrl": (wm_rc, wm_out, "Cannot get client list properties. (_NET_CLIENT_LIST or _WIN_CLIENT_LIST)"
                           if wm_rc else ""),
                "xwininfo": (0, TREE, ""), "xprop": xprop}

    def test_wmctrl_failing_falls_back_to_the_tree_walk(self):
        f = Fake(answers=self._wslg_answers())
        b = f.backend(comm=lambda pid: "xterm")
        self.assertEqual([{"name": "xterm", "bundleId": "xterm.XTerm", "active": False, "pid": 312}],
                         b.list_apps())
        w = b.windows_of("xterm")["windows"][0]
        self.assertEqual("AtlasXtermTest", w["title"])
        self.assertIn(["xwininfo", "-root", "-tree"], f.calls)

    def test_wmctrl_listing_nothing_while_clients_exist_falls_back(self):
        f = Fake(answers=self._wslg_answers(wm_rc=0, wm_out=""))
        self.assertEqual("xterm", f.backend(comm=lambda p: "xterm").list_apps()[0]["name"])

    def test_wmctrl_empty_and_tree_empty_is_an_honest_empty_list(self):
        answers = self._wslg_answers(wm_rc=0, wm_out="")
        answers["xwininfo"] = (0, "xwininfo: Window id: 0x390 (the root window)\n", "")
        self.assertEqual([], Fake(answers=answers).backend().list_apps())

    def test_both_routes_failing_reports_both_errors(self):
        answers = self._wslg_answers()
        answers["xwininfo"] = (1, "", "xwininfo: unable to open display")
        out = Fake(answers=answers).backend().list_apps()
        self.assertIn("wmctrl failed", out["error"])
        self.assertIn("xwininfo failed", out["error"])

    def test_wmctrl_failing_without_the_tree_tools_keeps_the_wmctrl_error(self):
        out = Fake(tools=("wmctrl", "xprop"), answers=self._wslg_answers()).backend().list_apps()
        self.assertIn("wmctrl failed", out["error"])

    def test_focus_falls_back_to_xdotool_when_wmctrl_cannot_list(self):
        state = {"focus": 0}

        def xdotool(argv):
            if argv[1] == "windowactivate":
                return (1, "", "XGetWindowProperty[_NET_ACTIVE_WINDOW] failed")
            if argv[1] == "windowfocus":
                state["focus"] = int(argv[2], 16)
                return (0, "", "")
            if argv[1] == "getwindowfocus":
                return (0, "%d\n" % state["focus"], "")
            return (0, "", "")
        answers = self._wslg_answers()
        answers["xdotool"] = xdotool
        f = Fake(answers=answers)
        out = f.backend(comm=lambda p: "xterm").focus_app("xterm")
        self.assertEqual({"ok": True, "app": "xterm"}, out)
        self.assertIn(["xdotool", "windowactivate", "0x40000c"], f.calls)
        self.assertIn(["xdotool", "windowfocus", "0x40000c"], f.calls)

    def test_focus_that_no_route_confirms_is_a_clear_error(self):
        answers = self._wslg_answers()
        answers["xdotool"] = (0, "", "")
        out = Fake(answers=answers).backend(comm=lambda p: "xterm").focus_app("xterm")
        self.assertIn("could not activate xterm", out["error"])
        self.assertIn("windowactivate", out["error"])
        self.assertIn("windowfocus", out["error"])

    def test_no_window_tool_is_an_error(self):
        out = Fake(tools=("xdotool",)).backend().list_apps()
        self.assertIn("wmctrl", out["error"])

    def test_not_running_is_an_error_and_launches_nothing(self):
        f = Fake(answers={"wmctrl": (0, WMCTRL, ""), "xprop": (0, "", "")})
        b = f.backend()
        for out in (b.windows_of("Nope"), b.focus_app("Nope")):
            self.assertEqual({"error": "process not found: Nope"}, out)
        launched = [c[0] for c in f.calls if c[0] not in ("wmctrl", "xprop", "xwininfo")]
        self.assertEqual([], launched)

    def test_focus_uses_the_window_id_and_verifies(self):
        state = {"active": "0x0"}

        def wmctrl(argv):
            if argv[1] == "-i":
                state["active"] = argv[3]
                return (0, "", "")
            return (0, WMCTRL, "")

        def xprop(argv):
            return (0, "_NET_ACTIVE_WINDOW(WINDOW): window id # %s\n" % state["active"], "")
        f = Fake(answers={"wmctrl": wmctrl, "xprop": xprop})
        out = f.backend().focus_app("xterm")
        self.assertEqual({"ok": True, "app": "xterm"}, out)
        self.assertIn(["wmctrl", "-i", "-a", "0x03a00003"], f.calls)

    def test_window_ids_that_are_not_hex_never_reach_argv(self):
        evil = ("-evil  0 4242 10 20 800 600 xterm.XTerm host Bad id one\n"
                "0xZZ  0 4242 10 20 800 600 xterm.XTerm host Bad id two\n"
                "0x1;ls  0 4242 10 20 800 600 xterm.XTerm host Bad id three\n"
                + WMCTRL.splitlines()[0] + "\n")
        f = Fake(answers={"wmctrl": (0, evil, ""),
                          "xprop": (0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3a00003\n", "")})
        wins = f.backend()._windows_wmctrl()
        self.assertEqual(["0x03a00003"], [w["id"] for w in wins])

    def test_focus_refuses_a_non_hex_id_before_running_anything(self):
        be = Fake().backend()
        for bad_id in ("-a evil", "0x123\n"):
            with mock.patch.object(be, "_x_ready", return_value=None), \
                    mock.patch.object(be, "_resolve", return_value=("xterm", [{"id": bad_id}])):
                out = be.focus_app("xterm")
            self.assertIn("not a hex X window id", out["error"])

    def test_focus_that_does_not_take_is_reported(self):
        f = Fake(answers={"wmctrl": (0, WMCTRL, ""), "xprop": (0, "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x0\n", "")})
        self.assertIn("could not activate", f.backend().focus_app("xterm")["error"])

    def test_focus_without_wmctrl_or_xdotool_names_them(self):
        f = Fake(tools=("xprop", "xwininfo"), answers={"xwininfo": (0, TREE, ""),
                                                      "xprop": (0, "_NET_WM_PID(CARDINAL) = 312\nWM_STATE(WM_STATE):\n\t\twindow state: Normal\n", "")})
        out = f.backend(comm=lambda p: "xterm").focus_app("xterm")
        self.assertIn("wmctrl", out["error"])
        self.assertIn("xdotool", out["error"])


if __name__ == "__main__":
    unittest.main()
