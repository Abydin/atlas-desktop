"""Tests for `desktop setup`. Nothing here touches a real browser, plist or
process: Preferences are temp copies and every command goes through a fake."""

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from atlas_desktop import cdp, setup_cmd  # noqa: E402
from atlas_desktop.platform import get_platform  # noqa: E402


def _proc(rc=0, out=""):
    return type("R", (), {"returncode": rc, "stdout": out, "stderr": ""})()


class FakeMac(object):
    name = "macos"
    implemented = True

    def __init__(self, apps=(), find=None, shot=None):
        self.apps, self._find, self._shot = list(apps), find, shot

    def list_apps(self):
        return [{"name": a} for a in self.apps]

    def find_elements(self, *a):
        return self._find if self._find is not None else {"matches": [{"role": "AXRow"}]}

    def screenshot(self, path, display):
        return self._shot if self._shot is not None else {"ok": True}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.prefs_dir = os.path.join(self.home, "Library", "Application Support", "Google", "Chrome", "Default")
        os.makedirs(self.prefs_dir)
        self.prefs = os.path.join(self.prefs_dir, "Preferences")
        self.write_prefs({"browser": {"window_placement": {"left": 1}}, "zz": [1, "é"]})
        self.apps_dir = os.path.join(self.home, "Applications")
        for b in ("Google Chrome.app", "Safari.app"):
            os.makedirs(os.path.join(self.apps_dir, b))
        self.runs = []
        self.safari_value = None

    def write_prefs(self, data):
        with open(self.prefs, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

    def read_prefs(self):
        with open(self.prefs, encoding="utf-8") as f:
            return json.load(f)

    def fake_run(self, cmd, **kw):
        self.runs.append(cmd)
        if cmd[0] == "defaults" and cmd[1] == "read":
            return _proc(1) if self.safari_value is None else _proc(0, "1\n" if self.safari_value else "0\n")
        if cmd[0] == "defaults" and cmd[1] == "write":
            self.safari_value = True
            return _proc(0)
        if cmd[0] == "osascript":
            return _proc(0)
        if cmd[0] == "lsof":
            return _proc(0, "")  # nothing listening
        raise AssertionError(cmd)

    def env(self, apps=(), **kw):
        return setup_cmd.Env(FakeMac(apps), home=self.home, run=self.fake_run,
                             isdir=lambda p: os.path.isdir(p) and p.startswith(self.apps_dir),
                             now=lambda: "2026-01-02", sleep=lambda s: None, **kw)

    def report(self, env=None, **kw):
        return setup_cmd.build_report(env or self.env(), probe=False, **kw)

    @staticmethod
    def item(report, name):
        return next(b for b in report["browsers"] if b["browser"] == name)


class DryRunTests(Base):
    def test_dry_run_changes_nothing_and_describes_the_fix(self):
        before = open(self.prefs, "rb").read()
        r = self.report()
        self.assertTrue(r["dryRun"])
        chrome = self.item(r, "Google Chrome")
        self.assertTrue(chrome["installed"])
        self.assertIsNone(chrome["fix"]["currentValue"])
        self.assertTrue(chrome["fix"]["appliable"])
        self.assertIn("browser.allow_javascript_apple_events", chrome["fix"]["change"])
        self.assertEqual(self.prefs + ".atlas-backup-2026-01-02", chrome["fix"]["backup"])
        self.assertEqual(before, open(self.prefs, "rb").read())
        self.assertFalse(any(c[:2] == ["defaults", "write"] for c in self.runs))
        self.assertFalse(os.path.exists(chrome["fix"]["backup"]))

    def test_already_on_is_reported_not_appliable(self):
        self.write_prefs({"browser": {"allow_javascript_apple_events": True}})
        fix = self.item(self.report(), "Google Chrome")["fix"]
        self.assertTrue(fix["alreadySet"])
        self.assertFalse(fix["appliable"])

    def test_not_installed_browsers_are_listed_as_such(self):
        r = self.report()
        self.assertFalse(self.item(r, "Brave Browser")["installed"])

    def test_family_fixes_name_the_right_launch_flag(self):
        env = self.env()
        self.assertIn("--enable-applescript-javascript", setup_cmd.build_fix(env, "Dia", "chromium")["change"])
        self.assertIn("-marionette", setup_cmd.build_fix(env, "Firefox", "firefox")["change"])
        self.assertIn("-marionette", setup_cmd.build_fix(env, "Zen", "firefox")["change"])
        brave = setup_cmd.build_fix(env, "Brave Browser", "chromium")
        self.assertIn("--user-data-dir", brave["change"])
        self.assertIn("only verified on Google Chrome", brave["note"])
        self.assertFalse(brave["appliable"])

    def test_running_and_probe(self):
        calls = []

        def probe(name, family):
            calls.append((name, family))
            return True, "2", ""
        env = self.env(apps=["Safari"], applescript_probe=probe)
        r = setup_cmd.build_report(env, probe=True)
        self.assertEqual([("Safari", "safari")], calls)  # only running browsers are probed
        self.assertTrue(self.item(r, "Safari")["webLayer"]["ready"])
        self.assertFalse(self.item(r, "Google Chrome")["running"])
        self.assertFalse(self.item(r, "Google Chrome")["webLayer"]["checked"])

    def test_probe_failure_carries_the_reason(self):
        env = self.env(apps=["Google Chrome"],
                       applescript_probe=lambda n, f: (False, "", "Chrome has Apple-Events JavaScript switched off"))
        item = self.item(setup_cmd.build_report(env, probe=True), "Google Chrome")
        self.assertFalse(item["webLayer"]["ready"])
        self.assertIn("switched off", item["webLayer"]["reason"])

    def test_only_filter(self):
        r = setup_cmd.build_report(self.env(), only={"safari"}, probe=False)
        self.assertEqual(["Safari"], [b["browser"] for b in r["browsers"]])


class ApplyTests(Base):
    def apply(self, yes=(), confirm=None, apps=(), only=None):
        env = self.env(apps=apps)
        return setup_cmd.run_setup(env, only=only or {"google chrome"}, probe=False, apply=True,
                                   yes=yes, confirm=confirm)

    def test_no_consent_means_no_change(self):
        before = open(self.prefs, "rb").read()
        r = self.apply()  # confirm defaults to "no" (what a non-terminal run gets)
        self.assertEqual("declined", r["applied"][0]["status"])
        self.assertEqual(before, open(self.prefs, "rb").read())
        self.assertEqual([], [f for f in os.listdir(self.prefs_dir) if "backup" in f])

    def test_yes_applies_with_backup_and_keeps_other_keys(self):
        before = open(self.prefs, "rb").read()
        r = self.apply(yes=["Google Chrome"])
        a = r["applied"][0]
        self.assertEqual("applied", a["status"])
        self.assertEqual(self.prefs + ".atlas-backup-2026-01-02", a["backup"])
        self.assertEqual(before, open(a["backup"], "rb").read())
        data = self.read_prefs()
        self.assertIs(True, data["browser"]["allow_javascript_apple_events"])
        self.assertEqual({"left": 1}, data["browser"]["window_placement"])
        self.assertEqual([1, "é"], data["zz"])
        self.assertIn("shown", a)
        self.assertTrue(a["retest"]["value"])

    def test_existing_backup_is_never_overwritten(self):
        old = self.prefs + ".atlas-backup-2026-01-02"
        with open(old, "w") as f:
            f.write("first backup")
        r = self.apply(yes=["Google Chrome"])
        self.assertEqual("first backup", open(old).read())
        self.assertTrue(r["applied"][0]["backup"].endswith("-2"))

    def test_interactive_yes_is_asked_with_what_will_change(self):
        asked = []
        r = self.apply(confirm=lambda q: asked.append(q) or True)
        self.assertEqual("applied", r["applied"][0]["status"])
        self.assertIn("allow_javascript_apple_events", asked[0])
        self.assertIn(".atlas-backup-2026-01-02", asked[0])

    def test_running_browser_is_not_quit_without_an_explicit_yes(self):
        before = open(self.prefs, "rb").read()
        r = self.apply(yes=["Google Chrome"], apps=["Google Chrome"])
        self.assertEqual("refused", r["applied"][0]["status"])
        self.assertEqual(before, open(self.prefs, "rb").read())
        self.assertFalse(any(c[0] == "osascript" for c in self.runs))

    def test_running_browser_quit_needs_a_live_confirmation(self):
        env = self.env(apps=["Google Chrome"])
        quits, asked = [], []
        with mock.patch.object(setup_cmd, "quit_browser", lambda e, n: quits.append(n) or True):
            r = setup_cmd.run_setup(env, only={"google chrome"}, probe=False, apply=True,
                                    yes=["Google Chrome"], confirm=lambda q: asked.append(q) or True)
        self.assertEqual(["Google Chrome"], quits)
        self.assertTrue(any("Quit it now" in q for q in asked))
        self.assertEqual("applied", r["applied"][0]["status"])
        self.assertTrue(r["applied"][0]["quit"])

    def test_yes_never_answers_the_quit_question(self):
        # --yes pre-approves the settings edit; with a "no" confirm (no
        # terminal) the running browser must NOT be quit.
        env = self.env(apps=["Google Chrome"])
        quits = []
        with mock.patch.object(setup_cmd, "quit_browser", lambda e, n: quits.append(n) or True):
            r = setup_cmd.run_setup(env, only={"google chrome"}, probe=False, apply=True,
                                    yes=["Google Chrome"], confirm=lambda q: False)
        self.assertEqual([], quits)
        self.assertEqual("refused", r["applied"][0]["status"])

    def test_quit_that_does_not_finish_changes_nothing(self):
        before = open(self.prefs, "rb").read()
        env = self.env(apps=["Google Chrome"])
        with mock.patch.object(setup_cmd, "quit_browser", lambda e, n: False):
            r = setup_cmd.run_setup(env, only={"google chrome"}, probe=False, apply=True,
                                    yes=["Google Chrome"], confirm=lambda q: True)
        self.assertEqual("failed", r["applied"][0]["status"])
        self.assertEqual(before, open(self.prefs, "rb").read())

    def test_unreadable_running_state_counts_as_running(self):
        env = self.env()
        env.running_names = lambda: None
        r = setup_cmd.run_setup(env, only={"google chrome"}, probe=False, apply=True, yes=["Google Chrome"])
        self.assertEqual("refused", r["applied"][0]["status"])

    def test_already_set_and_manual_fixes_apply_nothing(self):
        self.write_prefs({"browser": {"allow_javascript_apple_events": True}})
        r = self.apply(yes=["Google Chrome"])
        self.assertEqual("nothing-to-apply", r["applied"][0]["status"])
        env = self.env()
        dia = {"browser": "Dia", "fix": setup_cmd.build_fix(env, "Dia", "chromium")}
        self.assertEqual("manual", setup_cmd.apply_fix(env, dia, {"dia"}, lambda q: True)["status"])

    def test_safari_apply_uses_defaults_and_rereads(self):
        env = self.env()
        r = setup_cmd.run_setup(env, only={"safari"}, probe=False, apply=True, yes=["Safari"])
        a = r["applied"][0]
        self.assertEqual("applied", a["status"])
        self.assertTrue(a["retest"]["value"])
        write = next(c for c in self.runs if c[:2] == ["defaults", "write"])
        self.assertEqual(["AllowJavaScriptFromAppleEvents", "-bool", "true"], write[3:])

    def test_dry_run_flag_off_means_apply_never_called(self):
        r = setup_cmd.run_setup(self.env(), only={"google chrome"}, probe=False, apply=False, yes=["Google Chrome"])
        self.assertNotIn("applied", r)
        self.assertIsNone(self.read_prefs()["browser"].get("allow_javascript_apple_events"))


class MachineTests(unittest.TestCase):
    def mac(self, **kw):
        return setup_cmd.Env(FakeMac(**kw))

    def test_macos_accessibility_denied_names_the_fix_and_changes_nothing(self):
        m = setup_cmd.machine_readiness(self.mac(find={"error": "Accessibility permission is not granted"}), "/tmp")
        self.assertFalse(m["accessibility"]["granted"])
        self.assertIn("Privacy & Security > Accessibility", m["accessibility"]["fix"])
        self.assertTrue(m["readOnly"])

    def test_macos_empty_tree_is_inconclusive_not_granted(self):
        m = setup_cmd.machine_readiness(self.mac(find={"matches": []}), "/tmp")
        self.assertIsNone(m["accessibility"]["granted"])

    def test_screen_recording_uses_the_preflight_and_never_requests(self):
        with mock.patch.object(setup_cmd, "screen_recording_preflight", return_value=False):
            m = setup_cmd.machine_readiness(self.mac(), "/tmp")
        self.assertFalse(m["screenRecording"]["granted"])
        self.assertIn("Screen & System Audio Recording", m["screenRecording"]["fix"])
        with mock.patch.object(setup_cmd, "screen_recording_preflight", return_value=None):
            m = setup_cmd.machine_readiness(self.mac(), "/tmp")
        self.assertIsNone(m["screenRecording"]["granted"])
        with mock.patch.object(setup_cmd, "screen_recording_preflight", return_value=True):
            m = setup_cmd.machine_readiness(self.mac(shot={"error": "screencapture failed"}), "/tmp")
        self.assertFalse(m["screenRecording"]["granted"])

    def win(self, **caps):
        base = {"platform": "windows", "implemented": True, "powershell": True, "scriptPresent": True,
                "dpiMode": "per-monitor-v2", "interactiveSession": True}
        base.update(caps)
        plat = type("WinStub", (), {"name": "windows", "capabilities": lambda self_: base})()
        return setup_cmd.Env(plat)

    def test_windows_reports_the_real_backend_and_its_limits(self):
        m = setup_cmd.machine_readiness(self.win(), "/tmp")
        self.assertTrue(m["implemented"])
        self.assertTrue(m["backendAvailable"])
        self.assertEqual("per-monitor-v2", m["capabilities"]["dpiMode"])
        text = json.dumps(m)
        self.assertIn("integrity level", text)
        self.assertIn("UAC", text)
        self.assertEqual([], m["needs"])
        self.assertIn("CDP", m["message"])  # the web layer is still refused on Windows

    def test_windows_names_what_is_missing(self):
        m = setup_cmd.machine_readiness(self.win(interactiveSession=False, powershell=False), "/tmp")
        self.assertFalse(m["backendAvailable"])
        text = json.dumps(m["needs"])
        self.assertIn("interactive session", text)
        self.assertIn("PowerShell", text)
        m = setup_cmd.machine_readiness(self.win(interactiveSession=None), "/tmp")
        self.assertIsNone(m["backendAvailable"])

    def test_linux_reports_what_is_detected_and_what_is_missing(self):
        env = setup_cmd.Env(get_platform("linux"), which=lambda t: "/usr/bin/" + t if t in ("xdotool", "xclip") else None,
                            environ={"DISPLAY": ":0"})
        m = setup_cmd.machine_readiness(env, "/tmp")
        self.assertTrue(m["implemented"])
        self.assertTrue(m["backendAvailable"])
        self.assertEqual("x11", m["detected"]["sessionType"])
        self.assertTrue(m["detected"]["tools"]["xdotool"])
        self.assertFalse(m["detected"]["tools"]["wmctrl"])
        text = json.dumps(m["needs"])
        self.assertIn("wmctrl", text)
        self.assertIn("screenshot", text)
        self.assertIn("AT-SPI", m["elementTree"])

    def test_linux_xwayland_counts_as_x11(self):
        env = setup_cmd.Env(get_platform("linux"), which=lambda t: None,
                            environ={"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"})
        self.assertEqual("x11", setup_cmd.machine_readiness(env, "/tmp")["detected"]["sessionType"])

    def test_linux_without_xdotool_or_x_is_not_available(self):
        env = setup_cmd.Env(get_platform("linux"), which=lambda t: None, environ={"WAYLAND_DISPLAY": "w"})
        m = setup_cmd.machine_readiness(env, "/tmp")
        self.assertFalse(m["backendAvailable"])
        self.assertEqual("wayland", m["detected"]["sessionType"])
        self.assertIn("xdotool", json.dumps(m["needs"]))

    def test_non_macos_report_has_no_fake_running_state(self):
        env = setup_cmd.Env(get_platform("linux"), which=lambda t: None, environ={})
        r = setup_cmd.build_report(env, probe=True)
        self.assertEqual("linux", r["platform"])
        self.assertTrue(all(not b["installed"] for b in r["browsers"]))


class CdpStatusTests(unittest.TestCase):
    def env(self, **kw):
        return setup_cmd.Env(FakeMac(), **kw)

    def test_not_listening_gives_the_command(self):
        with mock.patch.object(cdp, "inspect_listener", return_value=(cdp.NOT_LISTENING % (9222, 9222), None)):
            s = setup_cmd.cdp_status(self.env())
        self.assertFalse(s["listening"])
        self.assertIn("--remote-debugging-port=9222", s["command"])
        self.assertIn("--user-data-dir", s["command"])

    def test_refused_listener_is_reported_unverified_and_not_probed(self):
        probed = []
        with mock.patch.object(cdp, "inspect_listener", return_value=("refusing: x", None)):
            s = setup_cmd.cdp_status(self.env(cdp_probe=lambda: probed.append(1) or (True, "2", "")))
        self.assertEqual((True, False, False), (s["listening"], s["verified"], s["ready"]))
        self.assertEqual([], probed)

    def test_verified_listener_is_probed(self):
        with mock.patch.object(cdp, "inspect_listener", return_value=(None, "1")):
            s = setup_cmd.cdp_status(self.env(cdp_probe=lambda: (True, "2", "")))
        self.assertTrue(s["ready"])


def _load_cli():
    import importlib.machinery
    import importlib.util
    spec = importlib.util.spec_from_loader("atlas_setup_cli_test",
                                           importlib.machinery.SourceFileLoader("atlas_setup_cli_test", str(ROOT / "desktop")))
    d = importlib.util.module_from_spec(spec)
    sys.modules["atlas_setup_cli_test"] = d
    spec.loader.exec_module(d)
    return d


class WebLayerNotMacTests(unittest.TestCase):
    def test_firefox_fix_says_marionette_is_macos_only_off_macos(self):
        for plat in ("linux", "windows"):
            env = setup_cmd.Env(get_platform(plat), which=lambda t: None, environ={})
            note = setup_cmd.build_fix(env, "Firefox", "firefox")["note"]
            self.assertIn("macOS-only", note)
            self.assertIn("never run on Linux", note)

    def test_chromium_fix_does_not_claim_a_working_web_layer_off_macos(self):
        env = setup_cmd.Env(get_platform("linux"), which=lambda t: None, environ={})
        note = setup_cmd.build_fix(env, "Chromium", "chromium")["note"]
        self.assertIn("only been run on macOS", note)

    def test_macos_firefox_fix_has_no_such_note(self):
        env = setup_cmd.Env(FakeMac(), home="/nonexistent")
        self.assertNotIn("note", setup_cmd.build_fix(env, "Firefox", "firefox"))


class PrefsRewriteTests(Base):
    def test_mode_is_kept(self):
        os.chmod(self.prefs, 0o600)
        setup_cmd.set_chrome_setting(self.prefs, "2026-01-02")
        self.assertEqual(0o600, os.stat(self.prefs).st_mode & 0o777)
        os.chmod(self.prefs, 0o640)
        setup_cmd.set_chrome_setting(self.prefs, "2026-01-03")
        self.assertEqual(0o640, os.stat(self.prefs).st_mode & 0o777)

    def test_no_fixed_temp_name_and_no_leftovers(self):
        planted = self.prefs + ".atlas-tmp"
        with open(planted, "w") as f:
            f.write("do not touch")
        setup_cmd.set_chrome_setting(self.prefs, "2026-01-02")
        self.assertEqual("do not touch", open(planted).read())  # the old fixed name is never used
        left = [f for f in os.listdir(self.prefs_dir) if f.endswith(".tmp")]
        self.assertEqual([], left)

    def test_symlink_inside_the_profile_is_followed_and_stays_a_symlink(self):
        real = os.path.join(self.prefs_dir, "Real")
        os.rename(self.prefs, real)
        os.symlink("Real", self.prefs)
        setup_cmd.set_chrome_setting(self.prefs, "2026-01-02")
        self.assertTrue(os.path.islink(self.prefs))
        self.assertIs(True, json.load(open(real))["browser"]["allow_javascript_apple_events"])

    def test_symlink_pointing_outside_the_profile_is_refused(self):
        outside = os.path.join(self.home, "outside.json")
        with open(outside, "w") as f:
            f.write('{"keep":1}')
        os.remove(self.prefs)
        os.symlink(outside, self.prefs)
        with self.assertRaises(PermissionError):
            setup_cmd.set_chrome_setting(self.prefs, "2026-01-02")
        self.assertEqual('{"keep":1}', open(outside).read())
        self.assertEqual([], [f for f in os.listdir(self.prefs_dir) if "backup" in f])

    def test_apply_reports_failed_for_an_outside_symlink(self):
        outside = os.path.join(self.home, "outside.json")
        with open(outside, "w") as f:
            f.write('{"keep":1}')
        os.remove(self.prefs)
        os.symlink(outside, self.prefs)
        r = setup_cmd.run_setup(self.env(), only={"google chrome"}, probe=False, apply=True,
                                yes=["Google Chrome"])
        self.assertEqual("failed", r["applied"][0]["status"])
        self.assertEqual('{"keep":1}', open(outside).read())


class ProfileTests(Base):
    def test_accepted_names(self):
        for ok in ("Default", "Profile 1", "Profile 12", "Work_2-b", "a" * 64):
            self.assertEqual(ok, setup_cmd.validate_profile(ok))

    def test_rejected_names(self):
        for bad in ("../x", "..", "a/b", "/etc", "Default/../../x", "", " ", "a" * 65, "x.y",
                    "a\x00b", "~", "..\\x", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                setup_cmd.validate_profile(bad)

    def test_a_trailing_newline_is_refused(self):
        # `$` matches before a final newline; the whole string must match.
        for bad in ("Default\n", "Profile 1\n", "a\n"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                setup_cmd.validate_profile(bad)
        self.assertEqual("Profile 1", setup_cmd.validate_profile("Profile 1"))

    def test_run_setup_refuses_a_traversal_profile(self):
        with self.assertRaises(ValueError):
            setup_cmd.run_setup(self.env(), probe=False, profile="../../../tmp/x")

    def test_cli_prints_an_error_and_exits_nonzero(self):
        d = _load_cli()
        a = d.build_parser().parse_args(["setup", "--profile", "../x", "--no-probe"])
        with mock.patch("sys.stdout") as out, self.assertRaises(SystemExit) as cm:
            d.cmd_setup(a)
        self.assertEqual(2, cm.exception.code)
        self.assertIn("invalid --profile", "".join(c.args[0] for c in out.write.call_args_list))


class QuitBrowserTests(Base):
    def test_a_stopped_browser_is_never_sent_the_quit_script(self):
        env = self.env(apps=[])
        self.assertTrue(setup_cmd.quit_browser(env, "Google Chrome"))
        self.assertFalse(any(c[0] == "osascript" for c in self.runs))

    def test_unreadable_state_does_not_send_the_script(self):
        env = self.env()
        env.running_names = lambda: None
        self.assertFalse(setup_cmd.quit_browser(env, "Google Chrome"))
        self.assertFalse(any(c[0] == "osascript" for c in self.runs))

    def test_injected_check_is_used(self):
        env = self.env(apps=["Google Chrome"], is_running=lambda n: False)
        self.assertTrue(setup_cmd.quit_browser(env, "Google Chrome"))
        self.assertFalse(any(c[0] == "osascript" for c in self.runs))

    def test_a_running_browser_is_asked_to_quit(self):
        state = {"apps": ["Google Chrome"]}
        env = self.env()
        env.running_names = lambda: set(state["apps"])

        def run(cmd, **kw):
            if cmd[0] == "osascript":
                state["apps"] = []
            return _proc(0)
        env.run = run
        self.assertTrue(setup_cmd.quit_browser(env, "Google Chrome"))


class CliTests(unittest.TestCase):
    def test_setup_is_a_subcommand_with_the_consent_flags(self):
        d = _load_cli()
        a = d.build_parser().parse_args(["setup"])
        self.assertFalse(a.apply)  # dry run is the default
        a = d.build_parser().parse_args(["setup", "--apply", "--yes", "chrome", "--no-probe"])
        self.assertEqual((True, ["chrome"], True), (a.apply, a.yes, a.no_probe))

    def test_there_is_no_yes_quit_bypass(self):
        d = _load_cli()
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            d.build_parser().parse_args(["setup", "--apply", "--yes-quit", "chrome"])


class _FakeStream(object):
    def __init__(self, tty, line=""):
        self.tty, self.line, self.read = tty, line, False

    def isatty(self):
        return self.tty

    def readline(self):
        self.read = True
        return self.line

    def write(self, s):
        pass

    def flush(self):
        pass


class TtyConfirmTests(unittest.TestCase):
    """The real confirm used by `desktop setup --apply` (not a lambda)."""

    def ask(self, in_tty, out_tty, line="y\n"):
        d = _load_cli()
        sin, sout = _FakeStream(in_tty, line), _FakeStream(out_tty)
        with mock.patch.object(sys, "stdin", sin), mock.patch.object(sys, "stdout", sout), \
                mock.patch.object(sys, "stderr", _FakeStream(True)):
            return d._tty_confirm("Quit it?"), sin

    def test_no_terminal_is_a_no_and_nothing_is_read(self):
        ok, sin = self.ask(False, False)
        self.assertFalse(ok)
        self.assertFalse(sin.read)

    def test_piped_stdin_with_a_tty_stdout_is_a_no(self):
        self.assertFalse(self.ask(False, True)[0])

    def test_tty_stdin_with_piped_stdout_is_a_no(self):
        self.assertFalse(self.ask(True, False)[0])

    def test_two_terminals_and_a_typed_yes_is_a_yes(self):
        self.assertTrue(self.ask(True, True, "y\n")[0])
        self.assertFalse(self.ask(True, True, "\n")[0])


if __name__ == "__main__":
    unittest.main()
