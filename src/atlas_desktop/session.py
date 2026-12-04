"""Up-front check that there is a desktop to drive.

A locked screen, a signed-out user, or a process in Windows Session 0 (a
service, or an SSH login) used to fail in confusing ways: SendInput injected
nothing, screenshots came back black, the accessibility tree read empty. This
module answers one question before any native command runs, and returns one
JSON-able error with a stable `reason`:

  session_locked          the screen is locked (Windows: the input desktop is
                          Winlogon or the screen saver; macOS: the console
                          session reports ScreenIsLocked)
  no_interactive_desktop  there is no desktop for this process to drive
                          (Windows: Session 0 or a non-WinSta0 window station;
                          macOS: no console session, or another user owns the
                          console; Linux: DISPLAY unset or nothing listening)

Every classifier takes its system calls as arguments, so tests run it with
fakes. A check that cannot get an answer (a call failed in an unexpected way)
returns None, which means "go ahead and run the command as before": the
check only ever blocks on a positive finding, never on a guess.

Set ATLAS_DESKTOP_SKIP_SESSION_CHECK=1 to bypass the check if it is wrong for
your setup (for example an RDP session that reports an odd desktop name).

Stdlib only.
"""

import os
import plistlib
import re
import socket
import subprocess
import sys

REASON_LOCKED = "session_locked"
REASON_NO_DESKTOP = "no_interactive_desktop"
REASON_UNVERIFIED = "session_unverified"
BYPASS_ENV = "ATLAS_DESKTOP_SKIP_SESSION_CHECK"

# What to do, per platform and reason. Plain sentences, no jargon.
_ADVICE = {
    ("windows", REASON_LOCKED): (
        "The screen is locked (or a secure prompt such as UAC or Ctrl+Alt+Del is showing), so "
        "input and screenshots cannot reach the desktop. Unlock the machine, or dismiss the "
        "prompt, and run the command again."),
    ("windows", REASON_NO_DESKTOP): (
        "This process is not running in a signed-in user's interactive desktop session (an SSH "
        "login and Windows services run in Session 0 and cannot see the desktop). Sign in to "
        "Windows, then run the command through the interactive-session launcher: a scheduled "
        "task created with /it, or `desktop serve` started that way and called with --via-agent."),
    ("macos", REASON_LOCKED): (
        "The screen is locked, so input and screenshots cannot reach the desktop. Unlock the "
        "Mac and run the command again."),
    ("macos", REASON_NO_DESKTOP): (
        "No desktop session of yours is on the console: nobody is signed in at the login "
        "window, or another user owns the console. Sign in at the Mac (or switch back to your "
        "user) and run the command again."),
    ("linux", REASON_NO_DESKTOP): (
        "DISPLAY is unset or no X server is listening on it, so there is no desktop to drive. "
        "Run this from inside a graphical session, or export DISPLAY for a running X server "
        "(for example Xvfb)."),
}
_UNVERIFIED_ADVICE = (
    "Could not confirm that an unlocked desktop of yours is in front, so this command, which "
    "would click or type, was not run. Try again; set ATLAS_DESKTOP_SKIP_SESSION_CHECK=1 only "
    "if you know the check is wrong for your setup.")


def make_error(reason, platform_name, detail=None):
    """The one error shape: {"error", "reason", "platform", "detail"?}."""
    text = (_UNVERIFIED_ADVICE if reason == REASON_UNVERIFIED else None) or _ADVICE.get((platform_name, reason)) or (
        "No interactive desktop is available (%s)." % reason)
    out = {"error": text, "reason": reason, "platform": platform_name}
    if detail:
        out["detail"] = detail
    return out


# -- Windows -----------------------------------------------------------------

NO_CONSOLE_SESSION = 0xFFFFFFFF
ERROR_ACCESS_DENIED = 5


def classify_windows(api, strict=False):
    """api provides session_id(), console_session_id(), window_station() and
    input_desktop() -> (name or None, win32 error code). Returns an error dict
    or None when the desktop is usable (or cannot be judged)."""
    sid = api.session_id()
    if sid is None:
        return make_error(REASON_UNVERIFIED, "windows", "could not read this process's session id") if strict else None
    if sid == 0:
        return make_error(REASON_NO_DESKTOP, "windows",
                          "process is in Session 0 (services and SSH logins live there)")
    station = api.window_station()
    if station is not None and station.lower() != "winsta0":
        return make_error(REASON_NO_DESKTOP, "windows",
                          "process is attached to window station %r, not WinSta0" % station)
    name, err = api.input_desktop()
    if name is not None:
        low = name.lower()
        if low == "default":
            return None
        if low in ("winlogon", "screen-saver"):
            return make_error(REASON_LOCKED, "windows", "input desktop is %r" % name)
        return make_error(REASON_NO_DESKTOP, "windows", "input desktop is %r, not Default" % name)
    if err == ERROR_ACCESS_DENIED:
        # A user-level process is refused the Winlogon desktop: that is what a
        # lock screen looks like from here.
        return make_error(REASON_LOCKED, "windows",
                          "OpenInputDesktop was refused (access denied), the signature of the "
                          "Winlogon desktop")
    if api.console_session_id() == NO_CONSOLE_SESSION:
        return make_error(REASON_NO_DESKTOP, "windows", "no session is attached to the console")
    return None


class WinApi(object):
    """The real ctypes calls behind classify_windows. Windows only."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ct, self.wt = ctypes, wintypes
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.u32 = ctypes.WinDLL("user32", use_last_error=True)
        self.k32.GetCurrentProcessId.restype = wintypes.DWORD
        self.k32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
        self.k32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        self.k32.ProcessIdToSessionId.restype = wintypes.BOOL
        self.u32.GetProcessWindowStation.restype = wintypes.HANDLE
        self.u32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.u32.OpenInputDesktop.restype = wintypes.HANDLE
        self.u32.CloseDesktop.argtypes = [wintypes.HANDLE]
        self.u32.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD)]
        self.u32.GetUserObjectInformationW.restype = wintypes.BOOL

    def session_id(self):
        out = self.wt.DWORD()
        if not self.k32.ProcessIdToSessionId(self.k32.GetCurrentProcessId(), self.ct.byref(out)):
            return None
        return out.value

    def console_session_id(self):
        return self.k32.WTSGetActiveConsoleSessionId()

    def _object_name(self, handle):
        buf = self.ct.create_unicode_buffer(256)
        n = self.wt.DWORD()
        if not self.u32.GetUserObjectInformationW(handle, 2, buf, 512, self.ct.byref(n)):  # UOI_NAME
            return None
        return buf.value

    def window_station(self):
        h = self.u32.GetProcessWindowStation()
        return self._object_name(h) if h else None

    def input_desktop(self):
        h = self.u32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not h:
            return None, self.ct.get_last_error()
        try:
            return self._object_name(h), 0
        finally:
            self.u32.CloseDesktop(h)


# -- macOS -------------------------------------------------------------------

def classify_macos(run=None, uid=None, strict=False):
    """Read the console sessions from `ioreg -n Root -d1 -a` (IOConsoleUsers,
    the same data CGSessionCopyCurrentDictionary returns for the console).
    Returns an error dict, or None when this user owns an unlocked console
    session or the answer could not be read."""
    run = run or subprocess.run
    uid = os.getuid() if uid is None else uid
    unverified = make_error(REASON_UNVERIFIED, "macos", "could not read the console session state") if strict else None
    try:
        proc = run(["/usr/sbin/ioreg", "-n", "Root", "-d1", "-a"], capture_output=True, timeout=10)
        if proc.returncode != 0:
            return unverified
        data = plistlib.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError, plistlib.InvalidFileException):
        return unverified
    if not isinstance(data, dict):
        return unverified
    users = data.get("IOConsoleUsers")
    if users is None:
        users = []
    if not isinstance(users, list):
        return unverified
    mine = [u for u in users if isinstance(u, dict) and u.get("kCGSSessionUserIDKey") == uid]
    if not mine:
        return make_error(REASON_NO_DESKTOP, "macos",
                          "no console session belongs to uid %d (%d console session(s) present)"
                          % (uid, len(users)))
    on_console = [u for u in mine if u.get("kCGSSessionOnConsoleKey")]
    if not on_console:
        return make_error(REASON_NO_DESKTOP, "macos",
                          "your session is not the one on the console (fast user switching)")
    if any(u.get("CGSSessionScreenIsLocked") for u in on_console):
        return make_error(REASON_LOCKED, "macos", "console session reports CGSSessionScreenIsLocked")
    return None


# -- Linux -------------------------------------------------------------------

_DISPLAY_RE = re.compile(r"^(?:unix)?:(\d+)(?:\.\d+)?$")


def _x_connect(path):
    """True when something accepts connections on this AF_UNIX path (a path
    starting with NUL is a Linux abstract socket)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2.0)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


def classify_linux(environ=None, connect=None, strict=False):
    """DISPLAY unset, or a local display number nobody is listening on, is no
    desktop. Remote displays (host:N) are not probed and count as usable."""
    env = os.environ if environ is None else environ
    connect = connect or _x_connect
    display = env.get("DISPLAY")
    if not display:
        why = "DISPLAY is unset"
        if env.get("WAYLAND_DISPLAY"):
            why += " (a Wayland-only session: xdotool cannot drive it)"
        return make_error(REASON_NO_DESKTOP, "linux", why)
    m = _DISPLAY_RE.match(display)
    if not m:
        return None
    path = "/tmp/.X11-unix/X" + m.group(1)
    if connect(path) or connect("\0" + path):
        return None
    return make_error(REASON_NO_DESKTOP, "linux",
                      "DISPLAY=%s but nothing is listening on %s" % (display, path))


# -- entry point -------------------------------------------------------------

def _classify(platform_name, env, strict):
    if platform_name == "windows":
        if sys.platform not in ("win32", "cygwin"):
            return None
        return classify_windows(WinApi(), strict=strict) if strict else classify_windows(WinApi())
    if platform_name == "macos":
        return classify_macos(strict=strict) if strict else classify_macos()
    if platform_name == "linux":
        return classify_linux(env, strict=strict) if strict else classify_linux(env)
    return None


def check(platform_name, environ=None):
    """Error dict for this machine's current state, or None if the desktop is
    usable. Never raises. For commands that only READ: a check that cannot get
    an answer lets the command run."""
    env = os.environ if environ is None else environ
    if env.get(BYPASS_ENV):
        return None
    try:
        return _classify(platform_name, env, False)
    except Exception:  # a failing check must never take the command down
        return None


def check_for_input(platform_name, environ=None, attempts=2):
    """Like check(), for commands that can click or type. A check that cannot
    get an answer is NOT taken as "go ahead": it is retried, and if it still
    cannot tell, the command is refused with reason session_unverified. A
    positive finding (locked, no desktop) is returned at once. Never raises."""
    env = os.environ if environ is None else environ
    if env.get(BYPASS_ENV):
        return None
    last = None
    for _ in range(max(1, attempts)):
        try:
            err = _classify(platform_name, env, True)
        except Exception as e:
            last = make_error(REASON_UNVERIFIED, platform_name,
                              "the session check failed (%s)" % type(e).__name__)
            continue
        if err is None or err.get("reason") != REASON_UNVERIFIED:
            return err
        last = err
    return last
