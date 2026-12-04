"""The up-front session check, run against fakes: no Windows, no lock screen,
no X server needed. What ran on real machines is in the README."""

import json
import pathlib
import plistlib
import subprocess
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from atlas_desktop import session  # noqa: E402


class FakeWin(object):
    def __init__(self, sid=1, console=1, station="WinSta0", desktop="Default", err=0):
        self.sid, self.console, self.station = sid, console, station
        self.desktop, self.err = desktop, err

    def session_id(self):
        return self.sid

    def console_session_id(self):
        return self.console

    def window_station(self):
        return self.station

    def input_desktop(self):
        return self.desktop, self.err


class WindowsClassifyTests(unittest.TestCase):
    def test_unlocked_default_desktop_passes(self):
        self.assertIsNone(session.classify_windows(FakeWin()))

    def test_winlogon_is_locked(self):
        out = session.classify_windows(FakeWin(desktop="Winlogon"))
        self.assertEqual(out["reason"], "session_locked")
        self.assertIn("Unlock", out["error"])
        self.assertIn("Winlogon", out["detail"])

    def test_winlogon_name_is_case_insensitive(self):
        self.assertEqual(session.classify_windows(FakeWin(desktop="WINLOGON"))["reason"],
                         "session_locked")

    def test_screen_saver_desktop_is_locked(self):
        self.assertEqual(session.classify_windows(FakeWin(desktop="Screen-saver"))["reason"],
                         "session_locked")

    def test_access_denied_opening_the_input_desktop_is_locked(self):
        out = session.classify_windows(FakeWin(desktop=None, err=5))
        self.assertEqual(out["reason"], "session_locked")

    def test_session_zero_is_no_interactive_desktop(self):
        out = session.classify_windows(FakeWin(sid=0))
        self.assertEqual(out["reason"], "no_interactive_desktop")
        self.assertIn("Session 0", out["detail"])
        self.assertIn("/it", out["error"])

    def test_session_zero_wins_over_a_default_desktop_name(self):
        # An SSH login can report a Default-looking desktop; Session 0 still decides.
        out = session.classify_windows(FakeWin(sid=0, desktop="Default"))
        self.assertEqual(out["reason"], "no_interactive_desktop")

    def test_foreign_window_station_is_no_interactive_desktop(self):
        out = session.classify_windows(FakeWin(station="Service-0x0-3e7$"))
        self.assertEqual(out["reason"], "no_interactive_desktop")

    def test_unknown_input_desktop_name_is_no_interactive_desktop(self):
        out = session.classify_windows(FakeWin(desktop="Disconnect"))
        self.assertEqual(out["reason"], "no_interactive_desktop")

    def test_no_console_session_when_open_fails_otherwise(self):
        out = session.classify_windows(FakeWin(desktop=None, err=6, console=0xFFFFFFFF))
        self.assertEqual(out["reason"], "no_interactive_desktop")

    def test_unreadable_state_does_not_block(self):
        self.assertIsNone(session.classify_windows(FakeWin(sid=None)))
        self.assertIsNone(session.classify_windows(FakeWin(desktop=None, err=6)))

    def test_error_shape(self):
        out = session.classify_windows(FakeWin(desktop="Winlogon"))
        self.assertEqual(sorted(out), ["detail", "error", "platform", "reason"])
        self.assertEqual(out["platform"], "windows")
        json.dumps(out)


def ioreg_proc(users, returncode=0):
    payload = plistlib.dumps({"IOConsoleUsers": users} if users is not None else {})
    return subprocess.CompletedProcess([], returncode, stdout=payload, stderr=b"")


def console_user(uid=501, on_console=True, locked=None):
    d = {"kCGSSessionUserIDKey": uid, "kCGSSessionOnConsoleKey": on_console}
    if locked is not None:
        d["CGSSessionScreenIsLocked"] = locked
    return d


class MacClassifyTests(unittest.TestCase):
    def run_with(self, users, uid=501, returncode=0):
        return session.classify_macos(run=lambda *a, **k: ioreg_proc(users, returncode), uid=uid)

    def test_unlocked_console_passes(self):
        self.assertIsNone(self.run_with([console_user()]))

    def test_explicit_false_lock_flag_passes(self):
        self.assertIsNone(self.run_with([console_user(locked=False)]))

    def test_locked_screen(self):
        out = self.run_with([console_user(locked=True)])
        self.assertEqual(out["reason"], "session_locked")
        self.assertIn("Unlock", out["error"])

    def test_nobody_on_the_console_is_no_interactive_desktop(self):
        for users in ([], None):
            out = self.run_with(users)
            self.assertEqual(out["reason"], "no_interactive_desktop")
            self.assertIn("no console session belongs to uid 501", out["detail"])

    def test_another_users_console_is_no_interactive_desktop(self):
        out = self.run_with([console_user(uid=502)], uid=501)
        self.assertEqual(out["reason"], "no_interactive_desktop")

    def test_my_session_switched_away_from_console(self):
        out = self.run_with([console_user(on_console=False), console_user(uid=502)])
        self.assertEqual(out["reason"], "no_interactive_desktop")

    def test_a_lock_on_another_users_session_does_not_block_me(self):
        users = [console_user(uid=501), console_user(uid=502, on_console=False, locked=True)]
        self.assertIsNone(self.run_with(users, uid=501))

    def test_unreadable_answers_do_not_block(self):
        self.assertIsNone(self.run_with([console_user(locked=True)], returncode=1))
        self.assertIsNone(session.classify_macos(run=lambda *a, **k: subprocess.CompletedProcess(
            [], 0, stdout=b"not a plist", stderr=b""), uid=501))

        def boom(*a, **k):
            raise OSError("no ioreg")
        self.assertIsNone(session.classify_macos(run=boom, uid=501))


class LinuxClassifyTests(unittest.TestCase):
    def test_display_unset(self):
        out = session.classify_linux({}, connect=lambda p: True)
        self.assertEqual(out["reason"], "no_interactive_desktop")
        self.assertIn("DISPLAY is unset", out["detail"])

    def test_wayland_only_says_so(self):
        out = session.classify_linux({"WAYLAND_DISPLAY": "wayland-0"}, connect=lambda p: True)
        self.assertIn("Wayland", out["detail"])

    def test_display_with_a_listening_socket_passes(self):
        seen = []

        def connect(p):
            seen.append(p)
            return True
        self.assertIsNone(session.classify_linux({"DISPLAY": ":1"}, connect=connect))
        self.assertEqual(seen[0], "/tmp/.X11-unix/X1")

    def test_display_nobody_listens_on(self):
        out = session.classify_linux({"DISPLAY": ":7.0"}, connect=lambda p: False)
        self.assertEqual(out["reason"], "no_interactive_desktop")
        self.assertIn("X7", out["detail"])

    def test_abstract_socket_counts(self):
        self.assertIsNone(session.classify_linux(
            {"DISPLAY": ":0"}, connect=lambda p: p.startswith("\0")))

    def test_remote_display_is_not_probed(self):
        def never(p):
            raise AssertionError("must not probe a remote display")
        self.assertIsNone(session.classify_linux({"DISPLAY": "host:0"}, connect=never))


class CheckEntryTests(unittest.TestCase):
    def test_bypass_env_skips_everything(self):
        with mock.patch.object(session, "classify_linux", return_value={"reason": "x"}):
            self.assertIsNone(session.check("linux", {session.BYPASS_ENV: "1"}))
            self.assertEqual(session.check("linux", {}), {"reason": "x"})

    def test_an_exception_in_a_classifier_never_blocks(self):
        with mock.patch.object(session, "classify_macos", side_effect=RuntimeError("x")):
            self.assertIsNone(session.check("macos", {}))

    def test_unknown_platform_passes(self):
        self.assertIsNone(session.check("unknown", {}))

    def test_windows_check_off_windows_passes(self):
        with mock.patch.object(session.sys, "platform", "darwin"):
            self.assertIsNone(session.check("windows", {}))

    def test_dispatches_by_platform(self):
        sentinel = {"reason": "session_locked"}
        with mock.patch.object(session, "classify_macos", return_value=sentinel):
            self.assertIs(session.check("macos", {}), sentinel)
        with mock.patch.object(session, "classify_linux", return_value=sentinel):
            self.assertIs(session.check("linux", {}), sentinel)


class StrictInputCheckTests(unittest.TestCase):
    """Commands that can click or type must not fail open on an unreadable check."""

    def test_unreadable_macos_state_is_unverified_only_when_strict(self):
        boom = lambda *a, **k: (_ for _ in ()).throw(OSError("no ioreg"))
        self.assertIsNone(session.classify_macos(run=boom, uid=501))
        self.assertEqual("session_unverified", session.classify_macos(run=boom, uid=501, strict=True)["reason"])
        bad = lambda *a, **k: subprocess.CompletedProcess(a, 1, stdout=b"", stderr=b"")
        self.assertEqual("session_unverified", session.classify_macos(run=bad, uid=501, strict=True)["reason"])

    def test_unreadable_windows_session_id_is_unverified_only_when_strict(self):
        self.assertIsNone(session.classify_windows(FakeWin(sid=None)))
        self.assertEqual("session_unverified", session.classify_windows(FakeWin(sid=None), strict=True)["reason"])

    def test_a_check_that_keeps_failing_refuses_input_after_one_retry(self):
        calls = []

        def classify(platform, env, strict):
            calls.append(strict)
            raise RuntimeError("x")
        with mock.patch.object(session, "_classify", classify):
            out = session.check_for_input("macos", {})
            read_only = session.check("macos", {})
        self.assertEqual("session_unverified", out["reason"])
        self.assertEqual([True, True, False], calls)  # strict twice for input, then the read-only one
        self.assertIsNone(read_only)  # read-only commands still proceed

    def test_a_check_that_recovers_on_the_retry_runs_the_command(self):
        answers = iter([session.make_error(session.REASON_UNVERIFIED, "macos"), None])
        with mock.patch.object(session, "_classify", lambda p, e, s: next(answers)):
            self.assertIsNone(session.check_for_input("macos", {}))

    def test_a_positive_finding_is_returned_at_once_without_a_retry(self):
        locked = session.make_error(session.REASON_LOCKED, "macos")
        seen = []
        with mock.patch.object(session, "_classify", lambda p, e, s: seen.append(1) or locked):
            self.assertIs(session.check_for_input("macos", {}), locked)
        self.assertEqual([1], seen)

    def test_the_bypass_variable_still_applies(self):
        with mock.patch.object(session, "_classify", side_effect=AssertionError("must not run")):
            self.assertIsNone(session.check_for_input("macos", {session.BYPASS_ENV: "1"}))


if __name__ == "__main__":
    unittest.main()
