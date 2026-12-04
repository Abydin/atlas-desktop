"""Windows backend. Uses only what ships with Windows.

  - mouse, keyboard, wheel, cursor, windows, focus, displays, DPI: ctypes on
    user32 (SendInput, SetCursorPos, GetCursorPos, EnumWindows,
    SetForegroundWindow, ...) in this Python process
  - native element tree, element press, screenshots: Windows PowerShell 5.1
    running _win.ps1 (System.Windows.Automation and System.Drawing)

Untrusted values (app names, element names, paths) never reach a PowerShell
command string: _win.ps1 is run with -File and receives its arguments as one
base64 blob of UTF-8 JSON, so the only text the shell ever sees is the script
path, a fixed command word and [A-Za-z0-9+/=].

Input injection and UI Automation only work in the logged-in user's
interactive desktop session. From an SSH session they fail, and this backend
says so instead of reporting success (see _guard).

The process is made per-monitor DPI aware before any coordinate is read, so
"points" on Windows are physical pixels and displays report their scale.
"""

import base64
import json
import ntpath
import os
import shutil
import subprocess
import time

from .base import Platform
from .. import session as _session

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WIN_PS1 = os.path.join(_PKG_DIR, "_win.ps1")

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
PS_TIMEOUT_SECONDS = 60

VK_SHIFT, VK_CONTROL, VK_MENU = 0x10, 0x11, 0x12

# name -> (virtual key, extended-key flag). The extended flag matters for the
# navigation block: without it the keys are read as the numpad twins.
# "delete" keeps the macOS meaning (backspace) so one macro runs on both OSes;
# "forwarddelete" and "del" are the Delete key.
NAMED_KEYS = {
    "return": (0x0D, False), "enter": (0x0D, False), "tab": (0x09, False),
    "space": (0x20, False), "delete": (0x08, False), "backspace": (0x08, False),
    "escape": (0x1B, False), "esc": (0x1B, False),
    "left": (0x25, True), "up": (0x26, True), "right": (0x27, True), "down": (0x28, True),
    "home": (0x24, True), "end": (0x23, True), "pageup": (0x21, True), "pagedown": (0x22, True),
    "forwarddelete": (0x2E, True), "del": (0x2E, True), "insert": (0x2D, True),
}
for _i in range(1, 25):
    NAMED_KEYS["f%d" % _i] = (0x6F + _i, False)

WHEEL_DELTA = 120
DEFAULT_TYPE_DELAY = 0.012
FRAME_HOST = "applicationframehost"

NOT_INTERACTIVE = ("no interactive desktop input is available: the screen is locked, a secure "
                   "desktop (UAC, Ctrl+Alt+Del) is showing, or this process is not running in "
                   "the logged-in user's interactive session (an SSH session is not one)")


def type_delay():
    """Seconds between typed characters. ATLAS_DESKTOP_TYPE_DELAY overrides."""
    try:
        return max(0.0, float(os.environ.get("ATLAS_DESKTOP_TYPE_DELAY", DEFAULT_TYPE_DELAY)))
    except ValueError:
        return DEFAULT_TYPE_DELAY


def _powershell_exe():
    # Always absolute: a bare "powershell.exe" is searched for in the current
    # directory first. A missing file then fails with a plain "not found".
    root = os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or "C:\\Windows"
    return ntpath.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def encode_args(args):
    """Arguments for _win.ps1: UTF-8 JSON as base64, nothing else."""
    return base64.b64encode(json.dumps(args).encode("utf-8")).decode("ascii")


def build_ps_argv(script, command, args):
    return [_powershell_exe(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", script, command, encode_args(args)]


def run_powershell(command, args, timeout=PS_TIMEOUT_SECONDS):
    argv = build_ps_argv(WIN_PS1, command, args)
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=timeout,
                              creationflags=CREATE_NO_WINDOW, shell=False)
    except subprocess.TimeoutExpired:
        return {"error": "powershell timed out after %ds running %s" % (timeout, command)}
    except OSError as e:
        return {"error": "could not start powershell: %s" % e}
    if proc.returncode != 0:
        stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
        return {"error": "powershell failed: " + stderr}
    text = (proc.stdout or b"").decode("utf-8", "replace").lstrip("\ufeff").strip()
    try:
        return json.loads(text)
    except ValueError:
        return {"error": "could not parse UIA output: " + text[:300]}


def _stem(name):
    n = name or ""
    return n[:-4] if n.lower().endswith(".exe") else n


class Win32Native(object):
    """The ctypes layer. Only constructed on Windows, first time it is needed."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ct = ctypes
        self.wt = wintypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        try:
            self.shcore = ctypes.WinDLL("shcore", use_last_error=True)
        except OSError:
            self.shcore = None
        self.dpi_mode = self._set_dpi_aware()
        self._declare()

    # -- setup -----------------------------------------------------------

    def _set_dpi_aware(self):
        ct = self.ct
        try:
            f = self.user32.SetProcessDpiAwarenessContext
            f.argtypes = [ct.c_void_p]
            f.restype = self.wt.BOOL
            if f(ct.c_void_p(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
                return "per-monitor-v2"
        except (AttributeError, OSError):
            pass
        try:
            if self.shcore is not None and self.shcore.SetProcessDpiAwareness(2) == 0:
                return "per-monitor"
        except (AttributeError, OSError):
            pass
        try:
            if self.user32.SetProcessDPIAware():
                return "system"
        except (AttributeError, OSError):
            pass
        return "unaware"

    def _declare(self):
        ct, wt = self.ct, self.wt
        u, k = self.user32, self.kernel32
        HWND = wt.HWND

        class MOUSEINPUT(ct.Structure):
            _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                        ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ct.c_size_t)]

        class KEYBDINPUT(ct.Structure):
            _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                        ("time", wt.DWORD), ("dwExtraInfo", ct.c_size_t)]

        class HARDWAREINPUT(ct.Structure):
            _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]

        class _U(ct.Union):
            _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

        class INPUT(ct.Structure):
            _anonymous_ = ("u",)
            _fields_ = [("type", wt.DWORD), ("u", _U)]

        class MONITORINFO(ct.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT),
                        ("dwFlags", wt.DWORD)]

        self.INPUT, self.MONITORINFO = INPUT, MONITORINFO

        u.SendInput.argtypes = [wt.UINT, ct.POINTER(INPUT), ct.c_int]
        u.SendInput.restype = wt.UINT
        u.SetCursorPos.argtypes = [ct.c_int, ct.c_int]
        u.SetCursorPos.restype = wt.BOOL
        u.GetCursorPos.argtypes = [ct.POINTER(wt.POINT)]
        u.GetCursorPos.restype = wt.BOOL
        u.IsWindowVisible.argtypes = [HWND]
        u.IsIconic.argtypes = [HWND]
        u.GetWindowTextLengthW.argtypes = [HWND]
        u.GetWindowTextW.argtypes = [HWND, wt.LPWSTR, ct.c_int]
        u.GetWindowThreadProcessId.argtypes = [HWND, ct.POINTER(wt.DWORD)]
        u.GetWindowThreadProcessId.restype = wt.DWORD
        u.GetWindowLongW.argtypes = [HWND, ct.c_int]
        u.GetWindowLongW.restype = wt.LONG
        u.GetWindowRect.argtypes = [HWND, ct.POINTER(wt.RECT)]
        u.GetClassNameW.argtypes = [HWND, wt.LPWSTR, ct.c_int]
        u.GetForegroundWindow.restype = HWND
        u.SetForegroundWindow.argtypes = [HWND]
        u.BringWindowToTop.argtypes = [HWND]
        u.ShowWindow.argtypes = [HWND, ct.c_int]
        u.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
        u.MapVirtualKeyW.argtypes = [wt.UINT, wt.UINT]
        u.VkKeyScanW.argtypes = [wt.WCHAR]
        u.VkKeyScanW.restype = ct.c_short
        u.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        u.OpenInputDesktop.restype = wt.HANDLE
        u.CloseDesktop.argtypes = [wt.HANDLE]
        u.GetUserObjectInformationW.argtypes = [wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD,
                                                ct.POINTER(wt.DWORD)]
        u.GetMonitorInfoW.argtypes = [wt.HANDLE, ct.POINTER(MONITORINFO)]
        k.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k.OpenProcess.restype = wt.HANDLE
        k.CloseHandle.argtypes = [wt.HANDLE]
        k.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD)]
        k.GetCurrentThreadId.restype = wt.DWORD
        self.advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ct.POINTER(wt.HANDLE)]
        self.advapi32.GetTokenInformation.argtypes = [wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD,
                                                      ct.POINTER(wt.DWORD)]

        self._enum_proc = ct.WINFUNCTYPE(wt.BOOL, HWND, wt.LPARAM)
        self._mon_proc = ct.WINFUNCTYPE(wt.BOOL, wt.HANDLE, wt.HDC, ct.POINTER(wt.RECT), wt.LPARAM)
        u.EnumWindows.argtypes = [self._enum_proc, wt.LPARAM]
        u.EnumChildWindows.argtypes = [HWND, self._enum_proc, wt.LPARAM]
        u.EnumDisplayMonitors.argtypes = [wt.HDC, ct.c_void_p, self._mon_proc, wt.LPARAM]

    # -- input -----------------------------------------------------------

    def last_error(self):
        return self.ct.get_last_error()

    def send(self, events):
        """events: ("key", vk, extended, up) | ("char", utf16_unit, up) |
        ("mouse", name, data). Returns how many the OS accepted."""
        ct = self.ct
        flags = {"left_down": 0x0002, "left_up": 0x0004, "right_down": 0x0008,
                 "right_up": 0x0010, "wheel": 0x0800}
        arr = (self.INPUT * len(events))()
        for i, e in enumerate(events):
            inp = arr[i]
            if e[0] == "mouse":
                inp.type = 0
                inp.mi.dwFlags = flags[e[1]]
                inp.mi.mouseData = (e[2] or 0) & 0xFFFFFFFF
            elif e[0] == "key":
                inp.type = 1
                inp.ki.wVk = e[1]
                inp.ki.wScan = self.user32.MapVirtualKeyW(e[1], 0)
                inp.ki.dwFlags = (0x0001 if e[2] else 0) | (0x0002 if e[3] else 0)
            else:
                inp.type = 1
                inp.ki.wVk = 0
                inp.ki.wScan = e[1]
                inp.ki.dwFlags = 0x0004 | (0x0002 if e[2] else 0)
        ct.set_last_error(0)
        return int(self.user32.SendInput(len(events), arr, ct.sizeof(self.INPUT)))

    def set_cursor(self, x, y):
        return bool(self.user32.SetCursorPos(int(x), int(y)))

    def get_cursor(self):
        pt = self.wt.POINT()
        if not self.user32.GetCursorPos(self.ct.byref(pt)):
            return None
        return (pt.x, pt.y)

    def vk_scan(self, ch):
        r = self.user32.VkKeyScanW(ch) & 0xFFFF
        if r == 0xFFFF:
            return None
        vk, state = r & 0xFF, r >> 8
        if state & 0x06:  # needs Ctrl or Alt (AltGr): not a plain key
            return None
        return (vk, bool(state & 0x01))

    def input_desktop_ok(self):
        h = self.user32.OpenInputDesktop(0, False, 0x0001)
        if not h:
            return False
        try:
            buf = self.ct.create_unicode_buffer(256)
            n = self.wt.DWORD()
            if not self.user32.GetUserObjectInformationW(h, 2, buf, 512, self.ct.byref(n)):
                return False
            return buf.value == "Default"
        finally:
            self.user32.CloseDesktop(h)

    def session_state(self):
        """session.classify_windows on the real calls: an error dict with a
        reason, or None."""
        return _session.classify_windows(_session.WinApi())

    # -- displays --------------------------------------------------------

    def monitors(self):
        ct, wt = self.ct, self.wt
        found = []

        def cb(hmon, hdc, rect, lparam):
            mi = self.MONITORINFO()
            mi.cbSize = ct.sizeof(self.MONITORINFO)
            if self.user32.GetMonitorInfoW(hmon, ct.byref(mi)):
                r = mi.rcMonitor
                scale = None
                if self.shcore is not None:
                    dx, dy = wt.UINT(), wt.UINT()
                    if self.shcore.GetDpiForMonitor(hmon, 0, ct.byref(dx), ct.byref(dy)) == 0 and dx.value:
                        scale = round(dx.value / 96.0, 4)
                found.append({"x": r.left, "y": r.top, "w": r.right - r.left, "h": r.bottom - r.top,
                              "primary": bool(mi.dwFlags & 1), "scale": scale})
            return True

        self.user32.EnumDisplayMonitors(None, None, self._mon_proc(cb), 0)
        found.sort(key=lambda m: (not m["primary"], m["x"], m["y"]))
        return found

    # -- windows and processes ------------------------------------------

    def _class(self, hwnd):
        buf = self.ct.create_unicode_buffer(256)
        self.user32.GetClassNameW(hwnd, buf, 256)
        return buf.value

    def _pid(self, hwnd):
        pid = self.wt.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, self.ct.byref(pid))
        return pid.value

    def _frame_rect(self, hwnd):
        r = self.wt.RECT()
        # DWMWA_EXTENDED_FRAME_BOUNDS: the visible frame, without the invisible resize border
        if self.dwm.DwmGetWindowAttribute(hwnd, 9, self.ct.byref(r), self.ct.sizeof(r)) != 0:
            if not self.user32.GetWindowRect(hwnd, self.ct.byref(r)):
                return (0, 0, 0, 0)
        return (r.left, r.top, r.right, r.bottom)

    def _hosted_pid(self, hwnd, pid):
        """Packaged apps live inside an ApplicationFrameWindow owned by
        ApplicationFrameHost; the real app is a CoreWindow child."""
        if self._class(hwnd) != "ApplicationFrameWindow":
            return None
        hit = []

        def cb(child, lparam):
            if self._class(child) == "Windows.UI.Core.CoreWindow":
                cpid = self._pid(child)
                if cpid != pid:
                    hit.append(cpid)
                    return False
            return True

        self.user32.EnumChildWindows(hwnd, self._enum_proc(cb), 0)
        return hit[0] if hit else None

    def enum_windows(self):
        ct, wt = self.ct, self.wt
        out = []

        def cb(hwnd, lparam):
            visible = bool(self.user32.IsWindowVisible(hwnd))
            if not visible:
                return True
            n = self.user32.GetWindowTextLengthW(hwnd)
            buf = ct.create_unicode_buffer(n + 1)
            self.user32.GetWindowTextW(hwnd, buf, n + 1)
            cloaked = wt.DWORD()
            self.dwm.DwmGetWindowAttribute(hwnd, 14, ct.byref(cloaked), ct.sizeof(cloaked))
            pid = self._pid(hwnd)
            out.append({
                "hwnd": int(hwnd or 0), "pid": pid, "title": buf.value, "rect": self._frame_rect(hwnd),
                "visible": True, "cloaked": bool(cloaked.value),
                "toolwindow": bool(self.user32.GetWindowLongW(hwnd, -20) & 0x80),
                "noactivate": bool(self.user32.GetWindowLongW(hwnd, -20) & 0x08000000),
                "minimized": bool(self.user32.IsIconic(hwnd)),
                "hosted_pid": self._hosted_pid(hwnd, pid),
            })
            return True

        self.user32.EnumWindows(self._enum_proc(cb), 0)
        return out

    def process_name(self, pid):
        h = self.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            buf = self.ct.create_unicode_buffer(1024)
            size = self.wt.DWORD(1024)
            if not self.kernel32.QueryFullProcessImageNameW(h, 0, buf, self.ct.byref(size)):
                return None
            return os.path.basename(buf.value)
        finally:
            self.kernel32.CloseHandle(h)

    def foreground_hwnd(self):
        return int(self.user32.GetForegroundWindow() or 0)

    def activate(self, hwnd):
        """Raise a window without synthetic keystrokes: attach to the
        foreground thread's input queue so SetForegroundWindow is allowed."""
        u = self.user32
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)  # SW_RESTORE
        fg = u.GetForegroundWindow()
        me = self.kernel32.GetCurrentThreadId()
        fg_thread = u.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = bool(fg_thread and fg_thread != me and u.AttachThreadInput(me, fg_thread, True))
        try:
            u.BringWindowToTop(hwnd)
            ok = bool(u.SetForegroundWindow(hwnd))
        finally:
            if attached:
                u.AttachThreadInput(me, fg_thread, False)
        time.sleep(0.15)
        return ok

    def is_elevated(self, pid):
        """True/False from the process token, None when it cannot be read."""
        h = self.kernel32.OpenProcess(0x1000, False, pid)
        if not h:
            return None
        try:
            tok = self.wt.HANDLE()
            if not self.advapi32.OpenProcessToken(h, 0x0008, self.ct.byref(tok)):
                return None
            try:
                val, n = self.wt.DWORD(), self.wt.DWORD()
                if not self.advapi32.GetTokenInformation(tok, 20, self.ct.byref(val), 4, self.ct.byref(n)):
                    return None
                return bool(val.value)
            finally:
                self.kernel32.CloseHandle(tok)
        finally:
            self.kernel32.CloseHandle(h)

    def self_is_elevated(self):
        return bool(self.is_elevated(os.getpid()))


class WindowsPlatform(Platform):
    name = "windows"
    implemented = True
    phase2_plan = ""

    def __init__(self, native=None, runner=None):
        self._native = native
        self._runner = runner or run_powershell

    @property
    def native(self):
        if self._native is None:
            self._native = Win32Native()
        return self._native

    # -- guards ----------------------------------------------------------

    def _guard(self):
        """Refuse input and screenshots when there is no usable desktop, with
        the specific reason (session_locked or no_interactive_desktop) when the
        session check can tell, and the generic message when it cannot."""
        if not self.native.input_desktop_ok():
            state = getattr(self.native, "session_state", None)
            found = state() if state else None
            return found or {"error": NOT_INTERACTIVE, "reason": _session.REASON_NO_DESKTOP}
        return None

    def _inject(self, events, what):
        sent = self.native.send(events)
        if sent < len(events):
            return {"error": "SendInput injected %d of %d events for %s (Win32 error %d). Input is "
                             "refused when the target window is elevated (UIPI), the desktop is "
                             "locked, or this is not the interactive session."
                             % (sent, len(events), what, self.native.last_error())}
        return None

    # -- input -----------------------------------------------------------

    def click_xy(self, x, y, double=False, right=False):
        bad = self._guard()
        if bad:
            return bad
        if not self.native.set_cursor(x, y):
            return {"error": "SetCursorPos failed for (%d,%d)" % (x, y)}
        time.sleep(0.02)
        d, u = ("right_down", "right_up") if right else ("left_down", "left_up")
        pair = [("mouse", d, None), ("mouse", u, None)]
        bad = self._inject(pair * (2 if double else 1), "click")
        return bad or {"ok": True}

    def type_text(self, text):
        bad = self._guard()
        if bad:
            return bad
        delay = type_delay()
        for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
            if ch == "\n":
                events = [("key", 0x0D, False, False), ("key", 0x0D, False, True)]
            elif ch == "\t":
                events = [("key", 0x09, False, False), ("key", 0x09, False, True)]
            else:
                events = []
                data = ch.encode("utf-16-le", "surrogatepass")
                for i in range(0, len(data), 2):
                    unit = data[i] | (data[i + 1] << 8)
                    events += [("char", unit, False), ("char", unit, True)]
            bad = self._inject(events, "type")
            if bad:
                return bad
            if ch in "\n\t":
                time.sleep(delay * 4)  # Notepad dropped the character right after a Tab at 1x
            # Measured on Windows 11 Notepad: characters sent faster than about
            # 10 ms apart are dropped or repeated by the app (a plain WinForms
            # TextBox took the same burst without a single error).
            time.sleep(delay)
        return {"ok": True}

    def _resolve_key(self, key, mods):
        """-> (modifier names, modifier vks, vk, extended) or an error dict."""
        names, vks = [], []

        def add(n, vk):
            if vk not in vks:
                names.append(n)
                vks.append(vk)
        if mods.get("cmd") or mods.get("control"):
            add("ctrl", VK_CONTROL)
        if mods.get("shift"):
            add("shift", VK_SHIFT)
        if mods.get("option"):
            add("alt", VK_MENU)
        lower = str(key).lower()
        if lower in NAMED_KEYS:
            vk, ext = NAMED_KEYS[lower]
        elif len(str(key)) == 1:
            scan = self.native.vk_scan(key)
            if scan is None:
                return {"error": "no virtual key for %r on the current keyboard layout" % key}
            vk, shift = scan
            ext = False
            if shift:
                add("shift", VK_SHIFT)
        else:
            return {"error": "unknown key %r. Use a single character or one of: %s"
                             % (key, ", ".join(sorted(NAMED_KEYS)))}
        return names, vks, vk, ext

    def key(self, key, mods):
        if not key:
            return {"error": "no key given"}
        bad = self._guard()
        if bad:
            return bad
        res = self._resolve_key(key, mods)
        if isinstance(res, dict):
            return res
        names, vks, vk, ext = res
        events = [("key", m, False, False) for m in vks]
        events += [("key", vk, ext, False), ("key", vk, ext, True)]
        events += [("key", m, False, True) for m in reversed(vks)]
        err = self._inject(events, "key " + str(key))
        if err:
            self.native.send([("key", m, False, True) for m in reversed(vks)])  # never leave Ctrl held
            return err
        return {"ok": True, "key": key, "mods": names}

    def scroll(self, direction, amount):
        # A real wheel event, delivered to the window under the cursor. amount
        # is wheel notches (the macOS backend sends that many arrow presses).
        out = {"ok": False, "presses": amount, "direction": direction}
        bad = self._guard()
        if bad:
            out.update(bad)
            return out
        delta = -WHEEL_DELTA if direction == "down" else WHEEL_DELTA
        bad = self._inject([("mouse", "wheel", delta)] * amount, "scroll")
        if bad:
            out.update(bad)
            return out
        out["ok"] = True
        return out

    def cursor_position(self):
        pos = self.native.get_cursor()
        if not pos:
            return None
        return {"x": pos[0], "y": pos[1]}

    # -- screen ----------------------------------------------------------

    def _monitor(self, display_index):
        mons = self.native.monitors()
        if not mons:
            return None, {"error": "no displays reported"}
        if not display_index:
            return mons[0], None
        if display_index < 1 or display_index > len(mons):
            return None, {"error": "no display at index %d (%d display(s) reported)"
                                   % (display_index, len(mons))}
        return mons[display_index - 1], None

    def screenshot(self, out_path, display):
        bad = self._guard()
        if bad:
            return bad
        mon, err = self._monitor(display)
        if err:
            return err
        fmt = "png" if out_path.lower().endswith(".png") else "jpeg"
        return self._runner("screenshot", {
            "out": out_path, "left": mon["x"], "top": mon["y"], "width": mon["w"],
            "height": mon["h"], "maxSide": 1600, "format": fmt, "quality": 60})

    def screen_width_points(self, display_index=None):
        mon, err = self._monitor(display_index)
        if err:
            return err
        return {"widthPoints": mon["w"]}

    def _screen_info(self, opts):
        mons = self.native.monitors()
        if not mons:
            return {"error": "no displays reported"}
        idx, trust = None, None
        if isinstance(opts.get("atX"), (int, float)) and isinstance(opts.get("atY"), (int, float)):
            trust = False
            for i, m in enumerate(mons):
                if m["x"] <= opts["atX"] < m["x"] + m["w"] and m["y"] <= opts["atY"] < m["y"] + m["h"]:
                    idx, trust = i, True
                    break
            mon = mons[idx] if idx is not None else mons[0]
        elif opts.get("index") is None:
            mon = mons[0]
        else:
            i = opts["index"]
            if i < 0 or i >= len(mons):
                return {"error": "no display at index %s (%d display(s) reported)" % (i, len(mons))}
            idx, mon = i, mons[i]
        out = {"widthPoints": mon["w"], "heightPoints": mon["h"],
               "originXQuartz": mon["x"], "originYQuartz": mon["y"]}
        if mon.get("scale"):
            out["backingScaleFactor"] = mon["scale"]
        if trust is not None:
            out["trustworthy"] = trust
        if idx is not None:
            out["screenIndex"] = idx
        return out

    # -- apps and windows ------------------------------------------------

    def _app_windows(self):
        """Top-level user-visible windows with their effective pid and app name."""
        raw = self.native.enum_windows()
        out = []
        for w in raw:
            if not w["visible"] or w["cloaked"] or w["toolwindow"] or not w["title"]:
                continue
            pid = w["hosted_pid"] or w["pid"]
            exe = self.native.process_name(pid) or ("pid-%d" % pid)
            if _stem(exe).lower() == FRAME_HOST and not w["hosted_pid"]:
                # A packaged app's frame with no CoreWindow child. The app's own
                # window is a separate (often cloaked) top-level window with the
                # same title; its pid is the real owner.
                twin = next((o for o in raw if o["title"] == w["title"] and o["pid"] != w["pid"]), None)
                if twin:
                    pid = twin["pid"]
                    exe = self.native.process_name(pid) or ("pid-%d" % pid)
            d = dict(w)
            d.update({"epid": pid, "exe": exe, "app": _stem(exe)})
            out.append(d)
        # tooltips and pop-up hosts (WS_EX_NOACTIVATE) are topmost in z-order but
        # are never what a caller means by "the window": keep them, but last
        out.sort(key=lambda d: d.get("noactivate", False))
        return out

    def _foreground(self, wins):
        fg = self.native.foreground_hwnd()
        for w in wins:
            if w["hwnd"] == fg:
                return w
        return None

    def _resolve(self, app):
        """-> (app name, [windows]) or an error dict. Never launches anything."""
        wins = self._app_windows()
        if not app:
            fg = self._foreground(wins)
            if not fg:
                return {"error": "no frontmost app detected"}
            app = fg["app"]
        want = _stem(app).lower()
        mine = [w for w in wins if w["app"].lower() == want]
        if not mine:
            return {"error": "process not found: " + app}
        return mine[0]["app"], mine

    def list_apps(self):
        wins = self._app_windows()
        fg = self._foreground(wins)
        seen, out = set(), []
        for w in wins:
            if w["epid"] in seen:
                continue
            seen.add(w["epid"])
            out.append({"name": w["app"], "bundleId": w["exe"],
                        "active": bool(fg and fg["epid"] == w["epid"]), "pid": w["epid"]})
        return out

    def _fullscreen(self, rect):
        l, t, r, b = rect
        return any(l <= m["x"] and t <= m["y"] and r >= m["x"] + m["w"] and b >= m["y"] + m["h"]
                   for m in self.native.monitors())

    def windows_of(self, app):
        res = self._resolve(app)
        if isinstance(res, dict):
            return res
        name, mine = res
        wins = []
        for i, w in enumerate(mine):
            l, t, r, b = w["rect"]
            d = {"title": w["title"], "x": l, "y": t, "w": r - l, "h": b - t,
                 "fullScreen": self._fullscreen(w["rect"]), "index": i,
                 "elevated": self.native.is_elevated(w["epid"])}
            if w["minimized"]:
                d["minimized"] = True
            wins.append(d)
        return {"app": name, "windows": wins}

    def focus_app(self, app):
        res = self._resolve(app)
        if isinstance(res, dict):
            return res
        name, mine = res
        target = next((w for w in mine if not w["minimized"]), mine[0])
        self.native.activate(target["hwnd"])
        fg = self._foreground(self._app_windows())
        if not fg or fg["epid"] != target["epid"]:
            return {"error": "could not activate %s: the foreground window did not change" % name}
        out = {"ok": True, "app": name}
        if self.native.is_elevated(target["epid"]) and not self.native.self_is_elevated():
            out["warning"] = ("%s is elevated; input and UI Automation from this non-elevated "
                              "process cannot drive it (UIPI)" % name)
        return out

    def find_elements(self, app, role, name, limit, window_index):
        res = self._resolve(app)
        if isinstance(res, dict):
            return res
        appname, mine = res
        return self._runner("find", {"app": appname, "hwnds": [w["hwnd"] for w in mine],
                                     "role": role, "name": name, "limit": limit,
                                     "windowIndex": window_index})

    def press_element(self, app, role, name, index):
        res = self._resolve(app)
        if isinstance(res, dict):
            return res
        appname, mine = res
        return self._runner("press", {"app": appname, "hwnds": [w["hwnd"] for w in mine],
                                      "role": role, "name": name, "index": index})

    def native_query(self, command, args):
        """The command set the CLI sends to macOS's _ax.js, answered here."""
        if command == "list-apps":
            return self.list_apps()
        if command == "windows":
            return self.windows_of(args.get("app"))
        if command == "find":
            return self.find_elements(args.get("app"), args.get("role"), args.get("name"),
                                      args.get("limit") or 50, args.get("windowIndex") or 0)
        if command == "press":
            return self.press_element(args.get("app"), args.get("role"), args.get("name"),
                                      args.get("index") or 0)
        if command == "activate":
            return self.focus_app(args.get("app"))
        if command == "screen":
            return self._screen_info(args)
        return {"error": "unknown native query: %s" % command}

    def capabilities(self):
        try:
            dpi, interactive = self.native.dpi_mode, bool(self.native.input_desktop_ok())
        except Exception:  # not on Windows, or ctypes unavailable: report unknown, never guess
            dpi, interactive = None, None
        return {"platform": self.name, "implemented": True,
                "powershell": os.path.exists(_powershell_exe()) or shutil.which("powershell.exe") is not None,
                "script": WIN_PS1, "scriptPresent": os.path.exists(WIN_PS1),
                "dpiMode": dpi, "interactiveSession": interactive}
