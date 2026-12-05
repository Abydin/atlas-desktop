"""macOS backend: the original cliclick, osascript (JXA), System Events and
screencapture behaviour, moved here unchanged.

  - mouse and typing: cliclick
  - key combos, app list, focus, windows, native element tree: _ax.js and
    _key.js under `osascript -l JavaScript` (System Events, Accessibility)
  - screenshots: /usr/sbin/screencapture then /usr/bin/sips
"""

import json
import os
import shutil
import subprocess
import tempfile
import time

from .base import Platform

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AX_JS = os.path.join(_PKG_DIR, "_ax.js")
KEY_JS = os.path.join(_PKG_DIR, "_key.js")

# A helper that hangs (a wedged Accessibility call, a stuck permission prompt)
# must not hang the whole command, or the single runner of the local agent.
OSASCRIPT_TIMEOUT = 120      # seconds; walking a big AX tree is slow, a wedge is slower
CLICLICK_TIMEOUT = 60        # base; typing adds a little per character
SCREENCAPTURE_TIMEOUT = 30
SIPS_TIMEOUT = 30


def _timed_out(what, seconds):
    return {"error": "%s timed out after %d seconds" % (what, seconds), "timeout": True}


def resolve_cliclick():
    """PATH first (covers both Homebrew prefixes and anything else on
    PATH), then the two well-known Homebrew install locations directly
    (Apple Silicon /opt/homebrew, Intel /usr/local) in case cliclick was
    installed but this shell's PATH doesn't include brew's bin dir yet.
    Falls back to the Apple Silicon path so the resulting error message
    ("cliclick not found at ...") still names a real, useful location.
    """
    found = shutil.which("cliclick")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/cliclick", "/usr/local/bin/cliclick"):
        if os.access(candidate, os.X_OK):
            return candidate
    return "/opt/homebrew/bin/cliclick"


# Substrings macOS's Accessibility-permission-denied errors are known to
# contain, from `osascript`/System Events. Checked case-insensitively
# against stderr so the helpers can tell "AX permission missing"
# apart from any other osascript failure and say so in plain language
# instead of surfacing a bare AppleEvent error number.
AX_DENIED_MARKERS = (
    "not authorized to send apple events",
    "not allowed assistive access",
    "is not allowed to send keystrokes",
    "-1743",
    "(1002)",
)

AX_PERMISSION_HELP = (
    "Accessibility permission is not granted to this terminal app. Every "
    "native-layer command (windows/find/click/type/key/scroll/...) needs "
    "it, and without it the AX tree reads empty and clicks silently do "
    "nothing. Fix: System Settings > Privacy & Security > Accessibility, "
    "enable the terminal app you're running this from (Terminal, iTerm2, "
    "VS Code, etc.). If it's already listed and checked, remove it and "
    "re-add it, macOS sometimes needs that after an app or OS update. "
    "Then re-run this command."
)


def is_ax_permission_denied(stderr_text):
    lowered = (stderr_text or "").lower()
    return any(marker in lowered for marker in AX_DENIED_MARKERS)


class MacOSPlatform(Platform):
    name = "macos"
    implemented = True
    phase2_plan = ""

    def __init__(self):
        self.cliclick_path = resolve_cliclick()

    # -- osascript JXA helpers (were run_jxa_ax / run_jxa_key) -----------

    def _run_jxa(self, script, argv, what):
        try:
            proc = subprocess.run(
                ["osascript", "-l", "JavaScript", script] + argv,
                capture_output=True, text=True, timeout=OSASCRIPT_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return _timed_out("osascript (%s)" % what, OSASCRIPT_TIMEOUT)
        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip()
            if is_ax_permission_denied(stderr):
                return {"error": AX_PERMISSION_HELP, "detail": stderr}
            return {"error": "osascript failed: " + stderr}
        try:
            out = json.loads(proc.stdout.strip())
        except ValueError:
            return {"error": "could not parse %s output: " % what + proc.stdout[:300]}
        if isinstance(out, dict) and is_ax_permission_denied(out.get("error", "")):
            return {"error": AX_PERMISSION_HELP, "detail": out.get("error")}
        return out

    def native_query(self, command, args):
        """Call _ax.js: -> parsed result.

        AX-permission denial can surface two ways: osascript itself exits
        non-zero (rare, top-level uncaught exception), or _ax.js's own
        try/catch swallows it and returns a normal-looking {"error": "..."}
        on stdout (the common case, since most _ax.js calls wrap the actual
        AX access). Both are checked and rewritten to AX_PERMISSION_HELP so
        the caller gets an actionable fix instead of a bare AppleEvent error
        number (an empty AX tree with no explanation is the worst first-run
        experience there is).
        """
        return self._run_jxa(AX_JS, [command, json.dumps(args)], "AX")

    def key(self, key, mods):
        args = {"key": key}
        args.update(mods)
        return self._run_jxa(KEY_JS, [json.dumps(args)], "key")

    # -- cliclick --------------------------------------------------------

    def cliclick(self, *cmds):
        if not os.access(self.cliclick_path, os.X_OK):
            return {"error": "cliclick not found at " + self.cliclick_path + " (brew install cliclick)"}
        limit = CLICLICK_TIMEOUT + int(sum(len(c) for c in cmds) * 0.1)
        try:
            proc = subprocess.run([self.cliclick_path] + list(cmds), capture_output=True, text=True,
                                  timeout=limit)
        except subprocess.TimeoutExpired:
            return _timed_out("cliclick", limit)
        if proc.returncode != 0:
            return {"error": "cliclick failed: " + (proc.stderr or "").strip()}
        return {"ok": True}

    def click_xy(self, x, y, double=False, right=False):
        cmd = "dc" if double else ("rc" if right else "c")
        # Dia (Chromium) drops mouse-up when the cursor jumps and clicks in one
        # step (page sees pointerdown/mousedown, never mouseup/click). Move first,
        # let the pointer settle, then click. Harmless on other macOS apps.
        return self.cliclick("m:%d,%d" % (x, y), "w:120", "%s:%d,%d" % (cmd, x, y))

    def type_text(self, text):
        return self.cliclick("t:%s" % text)

    def cursor_position(self):
        """Live cursor point (screen points, quartz/AX space), via cliclick's
        own `p:.` (print-position, no move). None on any failure -- never
        guess a stale/zero point."""
        if not os.access(self.cliclick_path, os.X_OK):
            return None
        try:
            proc = subprocess.run([self.cliclick_path, "p:."], capture_output=True, text=True,
                                  timeout=CLICLICK_TIMEOUT)
        except subprocess.TimeoutExpired:
            return None
        if proc.returncode != 0:
            return None
        parts = proc.stdout.strip().split(",")
        if len(parts) != 2:
            return None
        try:
            return {"x": int(parts[0]), "y": int(parts[1])}
        except ValueError:
            return None

    def scroll(self, direction, amount):
        # cliclick 5.1 has no scroll-wheel command (checked: no "s:"/scroll
        # command exists in its help output). Approximate with repeated
        # arrow-key presses via System Events -- scrolls most content views
        # but is not a true wheel-delta event. amount = number of key
        # presses, not lines.
        key = "down" if direction == "down" else "up"
        results = []
        for _ in range(amount):
            results.append(self.key(key, {}))
            time.sleep(0.02)
        errored = [r for r in results if "error" in r]
        out = {"ok": len(errored) == 0, "presses": len(results), "direction": direction}
        if errored:
            out["error"] = errored[0]["error"]
        return out

    # -- screen ----------------------------------------------------------

    def screenshot(self, out_path, display):
        # The raw capture goes in a private 0700 directory, not a guessable
        # name in /tmp that another local user could pre-create as a symlink.
        workdir = tempfile.mkdtemp(prefix="atlas-desktop-")
        try:
            raw_png = os.path.join(workdir, "raw.png")
            # Pin the capture to ONE display (-D, 1-based). Without -D,
            # screencapture on a multi-display setup stitches ALL displays into
            # a single image, which silently breaks --from-view scaling. -C
            # composites the live cursor into the capture.
            try:
                cap = subprocess.run(["/usr/sbin/screencapture", "-x", "-C", "-D", str(display), raw_png],
                                     capture_output=True, text=True, timeout=SCREENCAPTURE_TIMEOUT)
            except subprocess.TimeoutExpired:
                return _timed_out("screencapture", SCREENCAPTURE_TIMEOUT)
            if cap.returncode != 0:
                return {"error": "screencapture failed: " + cap.stderr.strip()}
            try:
                sip = subprocess.run(
                    ["/usr/bin/sips", "-Z", "1600", "-s", "format", "jpeg", "-s", "formatOptions", "60",
                     raw_png, "--out", out_path],
                    capture_output=True, text=True, timeout=SIPS_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                return _timed_out("sips", SIPS_TIMEOUT)
            if sip.returncode != 0:
                return {"error": "sips downsample failed: " + sip.stderr.strip()}
            return {"ok": True}
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def screen_width_points(self, display_index=None):
        ax_args = {}
        if display_index:
            ax_args["index"] = display_index - 1  # screencapture -D is 1-based
        info = self.native_query("screen", ax_args)
        if "error" in info or "widthPoints" not in info:
            return {"error": str(info.get("error", info))}
        return {"widthPoints": info["widthPoints"]}

    # -- apps and windows ------------------------------------------------

    def list_apps(self):
        return self.native_query("list-apps", {})

    def focus_app(self, app):
        return self.native_query("activate", {"app": app})

    def windows_of(self, app):
        return self.native_query("windows", {"app": app})

    def find_elements(self, app, role, name, limit, window_index):
        return self.native_query("find", {
            "app": app, "role": role, "name": name,
            "limit": limit, "windowIndex": window_index,
        })

    def press_element(self, app, role, name, index):
        return self.native_query("press", {"app": app, "role": role, "name": name, "index": index})

    def capabilities(self):
        return {"platform": self.name, "implemented": True,
                "cliclick": os.access(self.cliclick_path, os.X_OK),
                "cliclickPath": self.cliclick_path}
