"""Focused regression tests for safety and argument-handling helpers."""

import contextlib
import json
import os
import tempfile
import importlib.machinery
import importlib.util
import pathlib
import sys
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
# spec_from_loader + module_from_spec is the forward-safe replacement for
# SourceFileLoader(...).load_module(), which still works on 3.12/3.13 but
# emits a DeprecationWarning.
_spec = importlib.util.spec_from_loader(
    "atlas_desktop_test",
    importlib.machinery.SourceFileLoader("atlas_desktop_test", str(ROOT / "desktop")),
)
desktop = importlib.util.module_from_spec(_spec)
sys.modules["atlas_desktop_test"] = desktop
_spec.loader.exec_module(desktop)


class DesktopSafetyTests(unittest.TestCase):
    def test_real_click_refuses_point_outside_target_window(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                desktop, "_arc_window_geometry",
                lambda browser: {"x": 100, "y": 100, "w": 400, "h": 300}))
            stack.enter_context(mock.patch.object(
                desktop, "_dom_window_metrics",
                lambda browser: {"dpr": 1, "innerW": 400, "innerH": 300}))
            stack.enter_context(mock.patch.object(
                desktop, "_check_js_geometry_against_ax",
                lambda metrics, frame: (True, {})))
            stack.enter_context(mock.patch.object(
                desktop, "resolve_window_display",
                lambda browser: {
                    "originXQuartz": 0, "originYQuartz": 0,
                    "widthPoints": 1920, "heightPoints": 1080, "screenIndex": 0,
                }))
            stack.enter_context(mock.patch.object(
                desktop, "get_top_chrome", lambda *args: (0, True, "test", False)))
            stack.enter_context(mock.patch.object(
                desktop, "get_left_chrome", lambda *args: (0, True, "test", False)))
            stack.enter_context(mock.patch.object(
                desktop, "_screen_backing_scale_factor", lambda frame: (1, True, 0)))
            stack.enter_context(mock.patch.object(
                desktop, "_viewport_to_screen", lambda *args: (600, 200)))
            stack.enter_context(mock.patch.object(
                desktop, "run_jxa_ax", lambda *args, **kwargs: {"ok": True}))
            clicks = []
            stack.enter_context(mock.patch.object(
                desktop.PLATFORM, "click_xy",
                lambda x, y, **kw: clicks.append((x, y)) or {"ok": True}))

            result = desktop.real_click_verified(
                "Arc", {"vx": 0, "vy": 0, "vw": 1, "vh": 1},
                lambda: (False, None, None),
            )

        self.assertEqual("point-out-of-bounds", result["reason"])
        self.assertEqual([], clicks)

    def test_real_click_allows_point_in_window_despite_display_mismatch(self):
        # Regression for the too-strict bounds check: a point inside the
        # target window must still be clicked even when resolve_window_display
        # picked the wrong display (e.g. a hardware-mirrored display), with
        # the mismatch surfaced only as a warning, not a refusal.
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                desktop, "_arc_window_geometry",
                lambda browser: {"x": 100, "y": 100, "w": 400, "h": 300}))
            stack.enter_context(mock.patch.object(
                desktop, "_dom_window_metrics",
                lambda browser: {"dpr": 1, "innerW": 400, "innerH": 300}))
            stack.enter_context(mock.patch.object(
                desktop, "_check_js_geometry_against_ax",
                lambda metrics, frame: (True, {})))
            # Resolved display is nowhere near the target window (100,100)-
            # (500,400), so a click inside the window falls outside this
            # display frame -- the mismatch case.
            stack.enter_context(mock.patch.object(
                desktop, "resolve_window_display",
                lambda browser: {
                    "originXQuartz": 5000, "originYQuartz": 5000,
                    "widthPoints": 1920, "heightPoints": 1080, "screenIndex": 1,
                }))
            stack.enter_context(mock.patch.object(
                desktop, "get_top_chrome", lambda *args: (0, True, "test", False)))
            stack.enter_context(mock.patch.object(
                desktop, "get_left_chrome", lambda *args: (0, True, "test", False)))
            stack.enter_context(mock.patch.object(
                desktop, "_screen_backing_scale_factor", lambda frame: (1, True, 0)))
            # Center of the window, well inside (100,100)-(500,400).
            stack.enter_context(mock.patch.object(
                desktop, "_viewport_to_screen", lambda *args: (300, 250)))
            stack.enter_context(mock.patch.object(
                desktop, "run_jxa_ax", lambda *args, **kwargs: {"ok": True}))
            clicks = []
            stack.enter_context(mock.patch.object(
                desktop.PLATFORM, "click_xy",
                lambda x, y, **kw: clicks.append((x, y)) or {"ok": True}))

            result = desktop.real_click_verified(
                "Arc", {"vx": 0, "vy": 0, "vw": 1, "vh": 1},
                lambda: (True, "test", None),
            )

        self.assertNotEqual("point-out-of-bounds", result["reason"])
        self.assertEqual([(300, 250)], clicks)
        self.assertIn("displayMismatchWarning", result["jsGeometryCheck"])

    def test_find_one_rejects_negative_index(self):
        with mock.patch.object(
                desktop, "run_jxa_ax",
                lambda *args, **kwargs: {"matches": ["first", "last"]}):
            element, error = desktop.find_one("button", None, -1, None)

        self.assertIsNone(element)
        self.assertIn("no match at index -1", error["error"])

    def test_osascript_browser_name_is_escaped(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        with mock.patch.object(desktop.subprocess, "run", fake_run), \
                mock.patch.object(desktop, "_browser_running_for_applescript", return_value=True):
            desktop._arc_execute_js("1 + 1", 'Arc" malicious')

        self.assertIn('tell application "Arc\\" malicious"', calls[0][2])

    def test_subprocess_run_is_not_contaminated_after_escaping_test(self):
        # Proves the patch above was scoped and torn down: desktop.subprocess
        # is the shared subprocess module object, so an unscoped assignment
        # in the prior test would leak a stub into every later test (and
        # into real callers) instead of being restored.
        result = desktop.subprocess.run(
            ["echo", "hello"], capture_output=True, text=True
        )
        self.assertEqual("hello\n", result.stdout)



class SessionGateTests(unittest.TestCase):
    """The up-front session check in main(): which commands it covers, what a
    positive finding looks like, and that an unlocked desktop changes nothing."""

    LOCKED = {"error": "locked", "reason": "session_locked", "platform": "macos"}

    def parse(self, *argv):
        return desktop.build_parser().parse_args(list(argv))

    def gate(self, *argv, found=None):
        """-> (error, read_check_mock, input_check_mock)"""
        with mock.patch.object(desktop._session, "check", return_value=found) as chk, \
                mock.patch.object(desktop._session, "check_for_input", return_value=found) as inp:
            out = desktop.session_error_for(self.parse(*argv))
        return out, chk, inp

    READ = (["list-apps"], ["windows"], ["find"], ["screenshot"], ["focus", "--app", "x"],
            ["wait", "--role", "button", "--name", "x"])
    INPUT = (["click", "--role", "button", "--name", "x"], ["click-xy", "1", "2"], ["type", "--text", "a"],
             ["key", "--key", "a"], ["scroll", "--direction", "up"], ["macro", "[]"],
             # the web-layer forms that can still reach click_xy or type
             ["click", "--selector", "#a"], ["wait", "--role", "a", "--name", "b", "--dom", "--click"],
             ["wait", "--role", "a", "--name", "b", "--click"], ["fill", "input", "v"],
             ["select", "--value", "v"], ["set-select", "--selector", "#s", "--value", "v"],
             ["calibrate"])

    def test_read_only_native_commands_use_the_fail_open_check(self):
        for argv in self.READ:
            out, chk, inp = self.gate(*argv, found=self.LOCKED)
            self.assertEqual(out, self.LOCKED, argv)
            self.assertTrue(chk.called and not inp.called, argv)

    def test_every_command_that_can_click_or_type_uses_the_strict_check(self):
        for argv in self.INPUT:
            out, chk, inp = self.gate(*argv, found=self.LOCKED)
            self.assertEqual(out, self.LOCKED, argv)
            self.assertTrue(inp.called and not chk.called, argv)

    def test_dom_reads_wait_dom_and_setup_are_not_gated(self):
        for argv in (["dom"], ["setup"], ["wait", "--role", "a", "--name", "b", "--dom"]):
            out, chk, inp = self.gate(*argv, found=self.LOCKED)
            self.assertIsNone(out, argv)
            self.assertFalse(chk.called or inp.called, argv)

    def test_unlocked_desktop_passes_through(self):
        out, chk, inp = self.gate("list-apps", found=None)
        self.assertIsNone(out)
        self.assertTrue(chk.called)

    def test_main_prints_one_json_error_and_exits_1_without_running_the_command(self):
        import io
        buf = io.StringIO()
        with mock.patch.object(desktop._session, "check", return_value=self.LOCKED), \
                mock.patch.object(desktop.PLATFORM, "list_apps",
                                  side_effect=AssertionError("must not run")), \
                contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                desktop.main(["list-apps"])
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(json.loads(buf.getvalue()), self.LOCKED)


class WaitLimitTests(unittest.TestCase):
    """No timeout reachable through the agent can be unbounded or odd."""

    def setUp(self):
        self.addCleanup(desktop._IN_AGENT.update, {"active": False})

    def test_non_finite_negative_and_non_numbers_are_refused(self):
        for bad in (float("inf"), float("-inf"), float("nan"), -1, -0.5, "5", None, True, [1]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                desktop.wait_seconds(bad)

    def test_a_normal_wait_is_unchanged_outside_the_agent(self):
        self.assertEqual(600.0, desktop.wait_seconds(600))
        self.assertEqual(0.0, desktop.wait_seconds(0))

    def test_under_the_agent_a_wait_is_capped(self):
        desktop._IN_AGENT["active"] = True
        self.assertEqual(desktop._agent.AGENT_MAX_WAIT, desktop.wait_seconds(10 ** 9))
        self.assertEqual(7.0, desktop.wait_seconds(7))
        self.assertEqual(300.0, desktop._agent.AGENT_MAX_WAIT)

    def test_timeout_flag_rejects_inf_nan_and_negative(self):
        for bad in ("inf", "nan", "-3", "-inf", "x"):
            with mock.patch("sys.stderr"), self.assertRaises(SystemExit, msg=bad):
                desktop.build_parser().parse_args(["wait", "--role", "r", "--name", "n", "--timeout", bad])
        a = desktop.build_parser().parse_args(["wait", "--role", "r", "--name", "n", "--timeout", "2.5"])
        self.assertEqual(2.5, a.timeout)

    def test_macro_wait_with_an_infinite_timeout_is_refused_not_spun(self):
        for t in (float("inf"), float("nan"), -1):
            for extra in ({}, {"dom": True}):
                action = dict({"action": "wait", "role": "AXButton", "name": "x", "timeout": t}, **extra)
                with mock.patch.object(desktop, "find_one", return_value=(None, "none")) as fo, \
                        mock.patch.object(desktop, "dom_query", return_value={"elements": []}) as dq, \
                        mock.patch.object(desktop.time, "sleep", side_effect=KeyboardInterrupt):
                    out = desktop.run_macro_action(action)
                self.assertIn("malformed action", out["error"])
                self.assertEqual(0, fo.call_count + dq.call_count)

    def test_an_agent_wait_ends_at_the_cap_even_when_asked_for_more(self):
        desktop._IN_AGENT["active"] = True
        clock = {"t": 0.0}

        def fake_time():
            return clock["t"]

        def fake_sleep(s):
            clock["t"] += s + 1.0  # every poll costs a second of fake time
            if clock["t"] > 5000:
                raise AssertionError("polled far past the agent cap")
        with mock.patch.object(desktop.time, "time", fake_time), \
                mock.patch.object(desktop.time, "sleep", fake_sleep), \
                mock.patch.object(desktop, "find_one", return_value=(None, "none")):
            out = desktop.run_macro_action({"action": "wait", "role": "r", "name": "n", "timeout": 10 ** 9})
        self.assertIn("timed out", out["error"])
        self.assertLess(clock["t"], desktop._agent.AGENT_MAX_WAIT + 5)

    def test_run_captured_turns_an_interrupt_into_a_clean_error(self):
        with mock.patch.object(desktop, "DISPATCH", {"list-apps": lambda a: (_ for _ in ()).throw(KeyboardInterrupt())}), \
                mock.patch.object(desktop._session, "check", return_value=None):
            code, out, err = desktop.run_captured(["list-apps"])
        self.assertEqual(130, code)
        self.assertEqual("interrupted", json.loads(out)["reason"])
        self.assertFalse(desktop._IN_AGENT["active"])


class MacroSessionGuardTests(unittest.TestCase):
    UNVERIFIED = {"error": "x", "reason": "session_unverified", "platform": "macos"}

    def run_action(self, action, found):
        with mock.patch.object(desktop.PLATFORM, "name", "macos"), \
                mock.patch.object(desktop._session, "check_for_input", return_value=found) as inp, \
                mock.patch.object(desktop, "click_xy", return_value={"ok": True}) as clk, \
                mock.patch.object(desktop.PLATFORM, "type_text", return_value={"ok": True}) as typ, \
                mock.patch.object(desktop, "run_jxa_key", return_value={"ok": True}) as key:
            out = desktop.run_macro_action(action)
        return out, inp, clk.call_count + typ.call_count + key.call_count

    def test_each_input_step_is_rechecked_and_refused_when_the_screen_is_gone(self):
        for action in ({"action": "click-xy", "x": 1, "y": 2}, {"action": "type", "text": "a"},
                       {"action": "key", "key": "a"}):
            out, inp, acted = self.run_action(action, self.UNVERIFIED)
            self.assertEqual(self.UNVERIFIED, out, action)
            self.assertEqual(0, acted, action)

    def test_a_clear_desktop_lets_the_step_run(self):
        out, inp, acted = self.run_action({"action": "click-xy", "x": 1, "y": 2}, None)
        self.assertTrue(inp.called)
        self.assertEqual(1, acted)

    def test_steps_that_do_not_input_are_not_rechecked(self):
        with mock.patch.object(desktop._session, "check_for_input") as inp, \
                mock.patch.object(desktop.PLATFORM, "run_ax", create=True):
            desktop.run_macro_action({"action": "bogus"})
        self.assertFalse(inp.called)


class AgentScreenshotPathTests(unittest.TestCase):
    """Through the agent the caller must not choose where the image is written."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(desktop._IN_AGENT.update, {"active": False})
        self.root = os.path.realpath(os.path.join(self.tmp.name, "scratch"))
        os.makedirs(self.root, mode=0o700)
        self.written = []

        def fake_shot(path, display):
            self.written.append(path)
            return {"ok": True}
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(desktop, "_private_default_scratchpad", lambda: self.root))
        self.stack.enter_context(mock.patch.object(desktop.PLATFORM, "screenshot", fake_shot))
        self.stack.enter_context(mock.patch.object(desktop, "_cliclick_cursor_position", lambda: None))
        self.stack.enter_context(mock.patch.dict(os.environ, {}, clear=False))
        os.environ.pop("ATLAS_SCRATCHPAD", None)

    def shot(self, outpath):
        args = desktop.build_parser().parse_args(["screenshot"] + ([outpath] if outpath else []) + ["--display", "1"])
        with contextlib.redirect_stdout(open(os.devnull, "w")):
            desktop.cmd_screenshot(args)

    def test_default_path_and_a_path_inside_the_scratchpad_are_allowed(self):
        desktop._IN_AGENT["active"] = True
        self.shot(None)
        self.shot(os.path.join(self.root, "a", "b.jpg"))
        self.assertEqual(2, len(self.written))

    def test_a_bare_screenshot_ignores_atlas_scratchpad_in_the_agent_environment(self):
        desktop._IN_AGENT["active"] = True
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        with mock.patch.dict(os.environ, {"ATLAS_SCRATCHPAD": elsewhere}):
            self.shot(None)
        self.assertEqual(1, len(self.written))
        self.assertEqual(self.root, os.path.dirname(self.written[0]))

    def test_outside_the_agent_atlas_scratchpad_still_picks_the_default_directory(self):
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        with mock.patch.dict(os.environ, {"ATLAS_SCRATCHPAD": elsewhere}):
            self.shot(None)
        self.assertEqual(elsewhere, os.path.dirname(self.written[0]))

    def test_a_path_outside_it_is_refused_before_anything_is_written(self):
        desktop._IN_AGENT["active"] = True
        for bad in ("/tmp/elsewhere.jpg", "relative.jpg", os.path.join(self.root, "..", "x.jpg"),
                    self.root, os.path.join(self.tmp.name, "scratch-evil", "x.jpg")):
            with self.assertRaises(SystemExit, msg=bad), contextlib.redirect_stdout(open(os.devnull, "w")):
                self.shot(bad)
        self.assertEqual([], self.written)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "scratch-evil")))

    def test_a_symlink_inside_the_scratchpad_cannot_point_outside(self):
        desktop._IN_AGENT["active"] = True
        outside = os.path.join(self.tmp.name, "outside")
        os.mkdir(outside)
        os.symlink(outside, os.path.join(self.root, "link"))
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(open(os.devnull, "w")):
            self.shot(os.path.join(self.root, "link", "x.jpg"))
        self.assertEqual([], self.written)

    def test_outside_the_agent_any_path_still_works(self):
        target = os.path.join(self.tmp.name, "free.jpg")
        self.shot(target)
        self.assertEqual([target], self.written)


class AgentCliTests(unittest.TestCase):
    """run_captured and the --via-agent / --agent-auto front end."""

    def test_run_captured_returns_stdout_and_exit_code(self):
        with mock.patch.object(desktop.PLATFORM, "list_apps", return_value=[{"name": "X"}]), \
                mock.patch.object(desktop._session, "check", return_value=None):
            code, out, err = desktop.run_captured(["list-apps"])
        self.assertEqual((code, json.loads(out), err), (0, [{"name": "X"}], ""))

    def test_run_captured_keeps_a_failing_exit_code_and_stderr(self):
        code, out, err = desktop.run_captured(["no-such-command"])
        self.assertEqual(code, 2)
        self.assertIn("invalid choice", err)

    def test_run_captured_turns_a_crash_into_json(self):
        with mock.patch.object(desktop, "DISPATCH", {"list-apps": lambda a: 1 / 0}), \
                mock.patch.object(desktop._session, "check", return_value=None):
            code, out, err = desktop.run_captured(["list-apps"])
        self.assertEqual(code, 1)
        self.assertIn("ZeroDivisionError", json.loads(out)["error"])

    def test_via_agent_prints_the_agents_output_and_exits_with_its_code(self):
        import io
        buf = io.StringIO()
        with mock.patch.object(desktop._agent, "call", return_value=(4, '{"a": 1}\n', "")) as call, \
                contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                desktop.main(["--via-agent", "windows", "--app", "Finder"])
        self.assertEqual(cm.exception.code, 4)
        self.assertEqual(buf.getvalue(), '{"a": 1}\n')
        call.assert_called_once_with(["windows", "--app", "Finder"])

    def test_via_agent_without_an_agent_is_an_error_never_a_silent_fallback(self):
        import io
        buf = io.StringIO()
        err = desktop._agent.AgentError("agent_unavailable", "none")
        with mock.patch.object(desktop._agent, "call", side_effect=err), \
                mock.patch.object(desktop.PLATFORM, "list_apps",
                                  side_effect=AssertionError("must not run directly")), \
                contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                desktop.main(["--via-agent", "list-apps"])
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(json.loads(buf.getvalue())["reason"], "agent_unavailable")

    def test_agent_auto_falls_back_loudly(self):
        import io
        buf, ebuf = io.StringIO(), io.StringIO()
        err = desktop._agent.AgentError("agent_unavailable", "none")
        with mock.patch.object(desktop._agent, "call", side_effect=err), \
                mock.patch.object(desktop._session, "check", return_value=None), \
                mock.patch.object(desktop.PLATFORM, "list_apps", return_value=[]), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(ebuf):
            desktop.main(["--agent-auto", "list-apps"])
        self.assertEqual(json.loads(buf.getvalue()), [])
        self.assertIn("no agent running", ebuf.getvalue())

    def test_agent_auto_does_not_hide_a_refusal(self):
        import io
        buf = io.StringIO()
        err = desktop._agent.AgentError("bad_token", "wrong")
        with mock.patch.object(desktop._agent, "call", side_effect=err), \
                contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit):
                desktop.main(["--agent-auto", "list-apps"])
        self.assertEqual(json.loads(buf.getvalue())["reason"], "bad_token")

    def test_serve_is_not_runnable_through_run_captured_by_the_agent_allowlist(self):
        self.assertNotIn("serve", desktop._agent.ALLOWED)
        self.assertNotIn("setup", desktop._agent.ALLOWED)

    def test_every_allowed_name_is_a_real_subcommand(self):
        choices = desktop.build_parser()._subparsers._group_actions[0].choices
        self.assertEqual(set(desktop._agent.ALLOWED) - set(choices), set())

class OsascriptTimeoutTests(unittest.TestCase):
    """The small osascript helpers in the CLI must not wait forever."""

    def hang(self, argv, **kw):
        self.assertIsNotNone(kw.get("timeout"), argv)
        raise desktop.subprocess.TimeoutExpired(argv, kw["timeout"])

    def test_opening_the_calibration_tab_reports_a_timeout(self):
        with mock.patch.object(desktop.subprocess, "run", side_effect=self.hang), \
                mock.patch.object(desktop, "resolve_browser", lambda b: ("Google Chrome", "chromium")):
            ok, msg = desktop._open_calibration_tab_http("chrome", "http://127.0.0.1/x")
        self.assertFalse(ok)
        self.assertIn("timed out", msg)

    def test_closing_the_calibration_tab_and_the_clipboard_helpers_give_up_quietly(self):
        with mock.patch.object(desktop.subprocess, "run", side_effect=self.hang), \
                mock.patch.object(desktop, "resolve_browser", lambda b: ("Google Chrome", "chromium")):
            desktop._close_calibration_tab("chrome")
            desktop._clipboard_write_text("x")
            self.assertIsNone(desktop._clipboard_read_text())


class ClipboardRestoreTests(unittest.TestCase):
    def run_write(self, **kw):
        with mock.patch.object(desktop.subprocess, "run", **kw):
            return desktop._clipboard_write_text("x")

    def test_write_reports_whether_the_clipboard_was_set(self):
        ok = type("R", (), {"returncode": 0})()
        bad = type("R", (), {"returncode": 1})()
        self.assertIs(True, self.run_write(return_value=ok))
        self.assertIs(False, self.run_write(return_value=bad))
        self.assertIs(False, self.run_write(side_effect=desktop.subprocess.TimeoutExpired("osascript", 15)))

    def relay(self, write_result):
        with mock.patch.object(desktop, "_clipboard_read_text",
                               side_effect=["previous text", desktop.CLIPBOARD_RELAY_SENTINEL + "[]"]), \
                mock.patch.object(desktop, "_dom_element_extract_js", return_value="[]"), \
                mock.patch.object(desktop, "_arc_execute_js", return_value=(True, "", "")), \
                mock.patch.object(desktop, "_clipboard_write_text", return_value=write_result):
            return desktop._dom_via_clipboard_relay("a", 5, "Arc")

    def test_the_relay_says_when_the_previous_clipboard_could_not_be_put_back(self):
        text, err, restored = self.relay(False)
        self.assertEqual(("[]", None, False), (text, err, restored))
        self.assertIs(True, self.relay(True)[2])

    def test_dom_query_surfaces_clipboard_restored_false(self):
        with mock.patch.object(desktop, "_is_app_running", return_value=True), \
                mock.patch.object(desktop, "_arc_execute_js", return_value=(True, "", "")), \
                mock.patch.object(desktop, "_dom_via_clipboard_relay",
                                  return_value=(None, {"error": "relay failed"}, False)):
            out = desktop.dom_query("Arc", "a", 5)
        self.assertIs(False, out["clipboardRestored"])


if __name__ == "__main__":
    unittest.main()


class PrivateScratchpadTests(unittest.TestCase):
    def test_default_is_per_user_0700(self):
        import stat
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(desktop.tempfile, "gettempdir", lambda: tmp):
            path = desktop._private_default_scratchpad()
            self.assertIn(str(os.getuid()), os.path.basename(path))
            self.assertEqual(0o700, stat.S_IMODE(os.stat(path).st_mode))

    def test_refuses_a_symlink(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(desktop.tempfile, "gettempdir", lambda: tmp):
            target = os.path.join(tmp, "elsewhere")
            os.mkdir(target)
            os.symlink(target, os.path.join(tmp, "desktop-cli-scratchpad-%d" % os.getuid()))
            with self.assertRaises(SystemExit):
                desktop._private_default_scratchpad()


class WaitClickSessionGateTests(unittest.TestCase):
    def test_wait_click_rechecks_session_right_before_clicking(self):
        args = desktop.build_parser().parse_args(["wait", "--role", "AXButton", "--name", "Go", "--click"])
        locked = {"error": "locked", "reason": "session_locked", "platform": "macos"}
        with mock.patch.object(desktop, "find_one", return_value=({"cx": 10, "cy": 20}, None)), \
                mock.patch.object(desktop._session, "check_for_input", return_value=locked) as chk, \
                mock.patch.object(desktop, "click_xy") as clk:
            with self.assertRaises(SystemExit) as ex:
                desktop.cmd_wait(args)
        self.assertEqual(1, ex.exception.code)
        chk.assert_called_once()
        clk.assert_not_called()
