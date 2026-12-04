"""Tests for the browser-adapter layer (family detection, AppleScript forms,
setting-off errors, target pinning, Marionette client, per-browser calibration)."""

import importlib.machinery
import importlib.util
import json
import pathlib
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_loader(
    "atlas_desktop_browsers_test",
    importlib.machinery.SourceFileLoader("atlas_desktop_browsers_test", str(ROOT / "desktop")),
)
desktop = importlib.util.module_from_spec(_spec)
sys.modules["atlas_desktop_browsers_test"] = desktop
_spec.loader.exec_module(desktop)


def _proc(returncode=0, stdout="", stderr=""):
    return type("Result", (), {"returncode": returncode, "stdout": stdout, "stderr": stderr})()


class ResolveBrowserTests(unittest.TestCase):
    def test_families(self):
        for name, family in [
            ("Arc", "chromium"), ("Dia", "chromium"), ("Google Chrome", "chromium"),
            ("Brave Browser", "chromium"), ("Microsoft Edge", "chromium"),
            ("Vivaldi", "chromium"), ("Opera", "chromium"), ("Chromium", "chromium"),
            ("Safari", "safari"), ("Firefox", "firefox"), ("Zen", "firefox"),
        ]:
            self.assertEqual((name, family), desktop.resolve_browser(name))

    def test_aliases_and_bundle_ids_and_case(self):
        self.assertEqual(("Google Chrome", "chromium"), desktop.resolve_browser("chrome"))
        self.assertEqual(("Brave Browser", "chromium"), desktop.resolve_browser("BRAVE"))
        self.assertEqual(("Microsoft Edge", "chromium"), desktop.resolve_browser("edge"))
        self.assertEqual(("Safari", "safari"), desktop.resolve_browser("com.apple.Safari"))
        self.assertEqual(("Firefox", "firefox"), desktop.resolve_browser("org.mozilla.firefox"))
        self.assertEqual(("Firefox", "firefox"), desktop.resolve_browser("firefox"))

    def test_unknown_defaults_to_chromium_and_keeps_name(self):
        self.assertEqual(("Some Fork", "chromium"), desktop.resolve_browser("Some Fork"))
        with mock.patch.dict(desktop.os.environ, {}, clear=False):
            desktop.os.environ.pop("DESKTOP_BROWSER", None)
            self.assertEqual(("Arc", "chromium"), desktop.resolve_browser(None))

    def test_desktop_browser_env_overrides_default(self):
        with mock.patch.dict(desktop.os.environ, {"DESKTOP_BROWSER": "Dia"}):
            self.assertEqual(("Dia", "chromium"), desktop.resolve_browser(None))
            args = desktop.build_parser().parse_args(["dom"])
            self.assertEqual("Dia", args.app)


class AppleScriptFormTests(unittest.TestCase):
    def setUp(self):
        desktop.set_js_target(None, None)
        self.addCleanup(desktop.set_js_target, None, None)

    def test_arc_and_dia_use_tell_active_tab_form(self):
        for app in ("Arc", "Dia"):
            self.assertEqual(
                'tell application "%s" to tell front window\'s active tab to execute javascript "1+1"' % app,
                desktop._build_applescript_js(app, "chromium", "1+1"))

    def test_chrome_family_uses_execute_active_tab_form(self):
        for app in ("Google Chrome", "Brave Browser", "Microsoft Edge", "Vivaldi", "Opera", "Chromium"):
            self.assertEqual(
                'tell application "%s" to execute active tab of front window javascript "1+1"' % app,
                desktop._build_applescript_js(app, "chromium", "1+1"))

    def test_safari_do_javascript_form(self):
        self.assertEqual(
            'tell application "Safari" to do JavaScript "1+1" in current tab of front window',
            desktop._build_applescript_js("Safari", "safari", "1+1"))

    def test_js_quotes_are_escaped(self):
        script = desktop._build_applescript_js("Safari", "safari", 'a("x\\y")')
        self.assertIn('do JavaScript "a(\\"x\\\\y\\")"', script)

    def test_pinned_window_and_tab(self):
        desktop.set_js_target("W1", "T1")
        for app in ("Arc", "Google Chrome"):
            self.assertEqual(
                'tell application "%s" to execute (tab id "T1" of window id "W1") javascript "1"' % app,
                desktop._build_applescript_js(app, "chromium", "1"))

    def test_pinned_window_only(self):
        desktop.set_js_target("W1", None)
        self.assertEqual(
            'tell application "Dia" to execute (active tab of window id "W1") javascript "1"',
            desktop._build_applescript_js("Dia", "chromium", "1"))
        self.assertEqual(
            'tell application "Safari" to do JavaScript "1" in current tab of window id "W1"',
            desktop._build_applescript_js("Safari", "safari", "1"))

    def test_safari_numeric_window_id_is_unquoted(self):
        desktop.set_js_target("42", None)
        self.assertEqual(
            'tell application "Safari" to do JavaScript "1" in current tab of window id 42',
            desktop._build_applescript_js("Safari", "safari", "1"))

    def test_safari_rejects_tab_id(self):
        desktop.set_js_target(None, "T1")
        ok, _out, err = desktop.browser_execute_js("1", "Safari")
        self.assertFalse(ok)
        self.assertIn("--window-id", err)


class SettingOffTests(unittest.TestCase):
    def setUp(self):
        desktop.set_js_target(None, None)
        patcher = mock.patch.object(desktop, "_browser_running_for_applescript", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, browser, stderr):
        with mock.patch.object(desktop.subprocess, "run",
                               lambda *a, **k: _proc(1, "", stderr)):
            return desktop.browser_execute_js("1", browser)

    def test_chrome_setting_off_names_menu_item(self):
        ok, _o, err = self._run(
            "Google Chrome",
            "Google Chrome got an error: Executing JavaScript through AppleScript is turned off. "
            "To turn it on, from the menu bar, go to View > Developer > Allow JavaScript from Apple Events. (12)")
        self.assertFalse(ok)
        self.assertIn("View > Developer > Allow JavaScript from Apple Events", err)
        self.assertIn("Google Chrome", err)

    def test_safari_setting_off_names_setting(self):
        ok, _o, err = self._run(
            "Safari",
            "Safari got an error: You must enable 'Allow JavaScript from Apple Events' in the "
            "Developer section of Safari Settings to use 'do JavaScript'. (8)")
        self.assertFalse(ok)
        self.assertIn("Develop > Allow JavaScript from Apple Events", err)

    def test_dia_launch_flag_error_names_flag(self):
        ok, _o, err = self._run(
            "Dia",
            "Dia got an error: AppleScript JavaScript disabled; launch with --enable-applescript-javascript")
        self.assertFalse(ok)
        self.assertIn("--enable-applescript-javascript", err)
        self.assertIn("open -na", err)

    def test_close_calibration_tab_forms(self):
        calls = []
        with mock.patch.object(desktop.subprocess, "run",
                               lambda cmd, **k: calls.append(cmd) or _proc(0, "", "")):
            desktop._close_calibration_tab("Dia")
            desktop._close_calibration_tab("Google Chrome")
            desktop._close_calibration_tab("Safari")
        self.assertEqual('tell application "Dia" to tell active tab of front window to close', calls[0][2])
        self.assertEqual('tell application "Google Chrome" to tell front window to close active tab', calls[1][2])
        self.assertEqual('tell application "Safari" to tell front window to close current tab', calls[2][2])

    def test_other_errors_pass_through_unchanged(self):
        ok, _o, err = self._run("Arc", "some other failure")
        self.assertFalse(ok)
        self.assertEqual("some other failure", err)

    def test_alias_alone_routes_to_canonical_app(self):
        calls = []
        with mock.patch.object(desktop.subprocess, "run",
                               lambda cmd, **k: calls.append(cmd) or _proc(0, '"x"', "")):
            desktop.browser_execute_js("1", "chrome")
        self.assertIn('tell application "Google Chrome"', calls[0][2])

    def test_timeout_sends_escape_and_retries_once(self):
        calls = []

        def fake_run(cmd, **k):
            calls.append(cmd)
            if len(calls) == 1:
                raise desktop.subprocess.TimeoutExpired(cmd, 1)
            return _proc(0, "ok", "")

        with mock.patch.object(desktop.subprocess, "run", fake_run), \
                mock.patch.object(desktop, "run_jxa_key") as key, \
                mock.patch.object(desktop.time, "sleep"):
            ok, out, _ = desktop.browser_execute_js("1", "Safari")
        self.assertTrue(ok)
        self.assertEqual(2, len(calls))
        key.assert_called_once_with("escape", {})


class FakeMarionette:
    """Tiny Marionette server: handshake, NewSession, ExecuteScript."""

    def __init__(self, result_value, error=None):
        self.result_value = result_value
        self.error = error
        self.commands = []
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    @staticmethod
    def _frame(obj):
        body = json.dumps(obj).encode()
        return str(len(body)).encode() + b":" + body

    def _read(self, conn):
        head = b""
        while not head.endswith(b":"):
            ch = conn.recv(1)
            if not ch:
                raise OSError("client closed")
            head += ch
        n = int(head[:-1])
        body = b""
        while len(body) < n:
            body += conn.recv(n - len(body))
        return json.loads(body)

    def _serve(self):
        try:
            conn, _ = self.srv.accept()
        except OSError:
            return
        with conn:
            conn.sendall(self._frame({"applicationType": "gecko", "marionetteProtocol": 3}))
            while True:
                try:
                    _t, mid, cmd, params = self._read(conn)
                except (ValueError, OSError):
                    break
                self.commands.append((cmd, params))
                if cmd == "WebDriver:ExecuteScript" and self.error:
                    conn.sendall(self._frame([1, mid, self.error, None]))
                elif cmd == "WebDriver:ExecuteScript":
                    conn.sendall(self._frame([1, mid, None, {"value": self.result_value}]))
                else:
                    conn.sendall(self._frame([1, mid, None, {"sessionId": "s"}]))
        self.srv.close()


class MarionetteTests(unittest.TestCase):
    def setUp(self):
        desktop._marionette_close()
        self.addCleanup(desktop._marionette_close)
        # these tests talk to a fake server owned by this python process;
        # the listener check has its own tests below
        def fake_verify(port):
            # the fake server lives in this process, so it IS the verified pid;
            # the post-connect peer check then runs for real against lsof
            desktop._MARIONETTE_VERIFIED["pid"] = str(desktop.os.getpid())
            return None
        patcher = mock.patch.object(desktop, "_marionette_verify_listener", fake_verify)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_string_result_is_json_literal(self):
        srv = FakeMarionette('{"a":1}')
        ok, out, err = desktop._marionette_execute("JSON.stringify({a:1})", port=srv.port)
        desktop._marionette_close()
        srv.thread.join(5)
        self.assertTrue(ok, err)
        self.assertEqual(json.dumps('{"a":1}'), out)
        # same double-decode every caller uses
        self.assertEqual({"a": 1}, desktop._parse_js_json(out))
        self.assertEqual(["WebDriver:NewSession", "WebDriver:ExecuteScript", "WebDriver:DeleteSession"],
                         [c for c, _ in srv.commands])
        self.assertIn("JSON.stringify({a:1})", srv.commands[1][1]["script"])
        self.assertTrue(srv.commands[1][1]["script"].startswith("return eval("))

    def test_null_result_is_missing_value(self):
        srv = FakeMarionette(None)
        ok, out, _ = desktop._marionette_execute("undefined", port=srv.port)
        desktop._marionette_close()
        srv.thread.join(5)
        self.assertTrue(ok)
        self.assertEqual("missing value", out)

    def test_one_session_is_reused_across_calls(self):
        srv = FakeMarionette("v")
        desktop._marionette_execute("1", port=srv.port)
        desktop._marionette_execute("2", port=srv.port)
        desktop._marionette_close()
        srv.thread.join(5)
        self.assertEqual(["WebDriver:NewSession", "WebDriver:ExecuteScript",
                          "WebDriver:ExecuteScript", "WebDriver:DeleteSession"],
                         [c for c, _ in srv.commands])

    def test_script_error_surfaces(self):
        srv = FakeMarionette(None, error={"error": "javascript error", "message": "boom"})
        ok, _out, err = desktop._marionette_execute("throw SECRET-fill-value", port=srv.port)
        srv.thread.join(5)
        self.assertFalse(ok)
        self.assertIn("javascript error", err)
        self.assertNotIn("SECRET", err)
        self.assertNotIn("boom", err)
        # DeleteSession is sent on the error path and the session is dropped
        self.assertEqual("WebDriver:DeleteSession", srv.commands[-1][0])
        self.assertIsNone(desktop._MARIONETTE_CONN["sock"])

    def test_closed_port_tells_user_how_to_start_firefox(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        with mock.patch.object(desktop.subprocess, "run", lambda *a, **k: _proc(1, "", "")):
            ok, _out, err = desktop._marionette_execute("1", port=port)
        self.assertFalse(ok)
        self.assertIn("firefox -marionette", err)
        self.assertIn(str(port), err)

    def test_firefox_family_routes_to_marionette(self):
        with mock.patch.object(desktop, "_marionette_execute", lambda js: (True, "7", "")) as m:
            self.assertEqual((True, "7", ""), desktop.browser_execute_js("7", "Firefox"))

    def test_port_env_override(self):
        with mock.patch.dict(desktop.os.environ, {"ATLAS_MARIONETTE_PORT": "2999"}):
            self.assertEqual(2999, desktop._marionette_port())
        with mock.patch.dict(desktop.os.environ, {"ATLAS_MARIONETTE_PORT": "nope"}):
            self.assertEqual(2828, desktop._marionette_port())


FF = "/Applications/Firefox.app/Contents/MacOS/firefox"


def _fake_listener_run(lsof_out, exe=FF):
    def run(cmd, **k):
        if cmd[0] == "lsof":
            return _proc(0, lsof_out, "")
        if cmd[0] == "ps":
            return _proc(0, exe + "\n", "")
        raise AssertionError(cmd)
    return run


class MarionetteListenerCheckTests(unittest.TestCase):
    """The Marionette port is unauthenticated: the listener is verified first."""

    def setUp(self):
        desktop._marionette_close()
        self.uid = str(desktop.os.getuid())

    def _lsof(self, uid=None, names=("127.0.0.1:2828",), pid="123"):
        out = "p%s\ncfirefox\nu%s\n" % (pid, uid or self.uid)
        out += "".join("n%s\n" % n for n in names)
        return out

    def check(self, lsof_out, exe=FF):
        with mock.patch.object(desktop.subprocess, "run", _fake_listener_run(lsof_out, exe)):
            return desktop._marionette_verify_listener(2828)

    def test_good_firefox_listener_accepted(self):
        self.assertIsNone(self.check(self._lsof()))
        self.assertIsNone(self.check(self._lsof(), "/Applications/Zen.app/Contents/MacOS/zen"))

    def test_wrong_owner_refused(self):
        self.assertIn("another user", self.check(self._lsof(uid="0")))

    def test_non_firefox_binary_refused(self):
        err = self.check(self._lsof(), "/usr/bin/python3")
        self.assertIn("not the Firefox/Zen app binary", err)
        err = self.check(self._lsof(), "/tmp/evil/firefox")  # right name, not in an .app bundle
        self.assertIn("not the Firefox/Zen app binary", err)

    def test_app_bundle_outside_the_application_folders_refused(self):
        for exe in ("/tmp/evil.app/Contents/MacOS/firefox",
                    "/Applications/../tmp/evil.app/Contents/MacOS/firefox"):
            self.assertIn("not the Firefox/Zen app binary", self.check(self._lsof(), exe), exe)
        home = desktop.os.path.expanduser("~")
        self.assertIsNone(self.check(self._lsof(), home + "/Applications/Firefox.app/Contents/MacOS/firefox"))

    def test_linux_firefox_paths_are_refused_for_now(self):
        # Marionette is macOS-only: the check wants an .app bundle under an
        # Applications folder. Documented in the README, not silently open.
        for exe in ("/usr/lib/firefox/firefox", "/usr/bin/firefox", "/snap/firefox/1/usr/lib/firefox/firefox"):
            self.assertIn("not the Firefox/Zen app binary", self.check(self._lsof(), exe), exe)

    def test_non_loopback_bind_refused(self):
        # includes [::1]: we dial 127.0.0.1, so a ::1 listener is a different socket
        for names in (("*:2828",), ("192.0.2.6:2828",), ("127.0.0.1:2828", "*:2828"),
                      ("[::1]:2828",), ("127.0.0.1:2828", "[::1]:2828")):
            self.assertIn("not bound to loopback", self.check(self._lsof(names=names)))

    def test_multiple_listener_processes_refused(self):
        two = self._lsof(pid="1") + self._lsof(pid="2")
        self.assertIn("2 different processes", self.check(two))

    def test_no_listener_says_how_to_start_firefox(self):
        self.assertIn("firefox -marionette", self.check(""))

    def test_peer_owned_by_another_pid_refused_and_nothing_sent(self):
        srv = FakeMarionette("x")
        self.addCleanup(srv.srv.close)

        def other_pid(port):
            desktop._MARIONETTE_VERIFIED["pid"] = str(desktop.os.getpid() + 1)
            return None
        with mock.patch.object(desktop, "_marionette_verify_listener", other_pid):
            ok, _o, err = desktop._marionette_execute("fill-secret", port=srv.port)
        self.assertFalse(ok)
        self.assertIn("not owned by the verified process", err)
        self.assertEqual([], srv.commands)
        self.assertNotIn("fill-secret", err)

    def test_refusal_sends_nothing(self):
        # A real server is listening, but the listener check fails: no
        # connection may be made, so the server never sees a client.
        srv = FakeMarionette("x")
        self.addCleanup(srv.srv.close)
        with mock.patch.object(desktop.subprocess, "run",
                               _fake_listener_run(self._lsof(), "/usr/bin/python3")):
            ok, _o, err = desktop._marionette_execute("fill-secret", port=srv.port)
        self.assertFalse(ok)
        self.assertIn("refusing", err)
        self.assertEqual([], srv.commands)
        self.assertNotIn("fill-secret", err)


class MarionetteFrameCapTests(unittest.TestCase):
    def _recv(self, wire):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        b.sendall(wire)
        a.settimeout(2)
        return desktop._marionette_recv(a)

    def test_a_normal_frame_is_read(self):
        self.assertEqual({"x": 1}, self._recv(b'8:{"x": 1}'))

    def test_an_oversized_length_is_refused_before_any_read(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        b.sendall(b"%d:" % (16 * 1024 * 1024 + 1))
        a.settimeout(2)
        with self.assertRaises(ValueError) as cm:
            desktop._marionette_recv(a)
        self.assertIn("too large", str(cm.exception))


class CalibrationPerBrowserTests(unittest.TestCase):
    def test_each_family_gets_its_own_key(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(pathlib.Path(d) / "cal.json")
            ax = {"w": 1000, "h": 800, "fullScreen": False}
            wm = {"innerW": 900, "innerH": 700}
            with mock.patch.object(desktop, "CALIBRATION_FILE", path):
                for i, b in enumerate(["Arc", "Google Chrome", "Safari", "Firefox"]):
                    desktop.save_calibration(b, 50 + i, 10 + i, ax, wm)
                data = desktop.load_calibration()
        self.assertEqual({"arc", "google chrome", "safari", "firefox"}, set(data))
        self.assertEqual(51, data["google chrome"]["topChrome"])
        self.assertEqual(53, data["firefox"]["topChrome"])


class TargetReportTests(unittest.TestCase):
    def setUp(self):
        desktop.set_js_target(None, None)
        self.addCleanup(desktop.set_js_target, None, None)

    def test_chromium_target_info_parses_ids(self):
        with mock.patch.object(desktop.subprocess, "run",
                               lambda *a, **k: _proc(0, "W9|T9|http://x/|Title | with bar\n", "")):
            info = desktop.browser_target_info("Dia")
        self.assertEqual("W9", info["windowId"])
        self.assertEqual("T9", info["tabId"])
        self.assertEqual("Title | with bar", info["title"])
        self.assertFalse(info["explicit"])

    def test_attach_target_never_raises(self):
        with mock.patch.object(desktop, "browser_target_info", side_effect=RuntimeError("x")):
            out = desktop.attach_target({"ok": True}, "Dia")
        self.assertEqual({"error": "x"}, out["browserTarget"])

    def test_cli_exposes_window_and_tab_flags(self):
        args = desktop.build_parser().parse_args(
            ["fill", "#i", "v", "--browser", "chrome", "--window-id", "W", "--tab-id", "T"])
        self.assertEqual(("chrome", "W", "T"), (args.app, args.window_id, args.tab_id))


class NotRunningGuardTests(unittest.TestCase):
    """AppleScript starts an app it is told to talk to. A browser that is not
    running must never receive an AppleScript, or it would be launched with the
    default profile as a side effect."""

    def setUp(self):
        desktop.set_js_target(None, None)
        self.osascript_calls = []

        def fake_run(command, **kwargs):
            if command and command[0] == "osascript":
                self.osascript_calls.append(command)
            return _proc(0, "ok", "")

        patchers = [
            mock.patch.object(desktop.subprocess, "run", fake_run),
            mock.patch.object(desktop, "_browser_running_for_applescript", return_value=False),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

    def test_execute_js_sends_nothing_and_says_not_running(self):
        for browser in ("Google Chrome", "Safari", "Arc"):
            ok, out, err = desktop.browser_execute_js("1 + 1", browser)
            self.assertFalse(ok)
            self.assertIn("is not running", err)
            self.assertIn("will not start it", err)
        self.assertEqual([], self.osascript_calls)

    def test_target_info_sends_nothing(self):
        for browser in ("Google Chrome", "Safari"):
            info = desktop.browser_target_info(browser)
            self.assertIn("is not running", info.get("error", ""))
        self.assertEqual([], self.osascript_calls)

    def test_find_window_of_tab_sends_nothing(self):
        self.assertIsNone(desktop._find_window_of_tab("Google Chrome", "T1"))
        self.assertEqual([], self.osascript_calls)

    def test_running_browser_still_gets_its_script(self):
        with mock.patch.object(desktop, "_browser_running_for_applescript", return_value=True):
            ok, out, err = desktop.browser_execute_js("1 + 1", "Google Chrome")
        self.assertTrue(ok)
        self.assertEqual(1, len(self.osascript_calls))



class RunningCheckTests(unittest.TestCase):
    def test_pgrep_hit_is_running_without_the_app_list(self):
        with mock.patch.object(desktop.subprocess, "run", lambda *a, **k: _proc(0, "123\n", "")), \
                mock.patch.object(desktop, "_is_app_running",
                                  side_effect=AssertionError("slow check must not run")):
            self.assertTrue(desktop._browser_running_for_applescript("Google Chrome"))

    def test_pgrep_miss_falls_back_to_the_app_list(self):
        with mock.patch.object(desktop.subprocess, "run", lambda *a, **k: _proc(1, "", "")), \
                mock.patch.object(desktop, "_is_app_running", return_value=True):
            self.assertTrue(desktop._browser_running_for_applescript("Dia"))
        with mock.patch.object(desktop.subprocess, "run", lambda *a, **k: _proc(1, "", "")), \
                mock.patch.object(desktop, "_is_app_running", return_value=False):
            self.assertFalse(desktop._browser_running_for_applescript("Dia"))


if __name__ == "__main__":
    unittest.main()
