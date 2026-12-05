"""Linux backend (X11, including XWayland): external tools, detected, never installed.

  - mouse, keyboard, wheel, cursor: xdotool
  - window list and focus: wmctrl, falling back to xwininfo and xprop for the
    read-only listing; focus also accepts xdotool
  - display geometry: xrandr
  - screenshots: ImageMagick import, or maim or scrot piped into convert
  - clipboard (not part of the interface, detected for callers): xclip

The native element tree (find, snapshot, press) needs AT-SPI and is NOT
implemented: it returns an error that says so. A Wayland-only session (no
DISPLAY) is refused, xdotool cannot drive it.

Every external value (text, key names, window ids) is passed as its own argv
element, never through a shell. The tool never installs anything: a missing
tool is an error that names it.
"""

import os
import re
import subprocess

from .base import Platform

TOOLS = ("xdotool", "wmctrl", "xclip", "xprop", "xwininfo", "xrandr",
         "import", "maim", "scrot", "convert", "magick")

TYPE_DELAY_MS = "12"

NAMED_KEYS = {
    "return": "Return", "enter": "KP_Enter", "tab": "Tab", "space": "space",
    "delete": "BackSpace", "backspace": "BackSpace", "forwarddelete": "Delete", "del": "Delete",
    "escape": "Escape", "esc": "Escape", "left": "Left", "right": "Right", "up": "Up",
    "down": "Down", "home": "Home", "end": "End", "pageup": "Prior", "pagedown": "Next",
    "insert": "Insert",
}
for _i in range(1, 25):
    NAMED_KEYS["f%d" % _i] = "F%d" % _i

PUNCT_KEYS = {
    ".": "period", ",": "comma", "-": "minus", "=": "equal", "/": "slash", "\\": "backslash",
    ";": "semicolon", "'": "apostrophe", "`": "grave", "[": "bracketleft", "]": "bracketright",
    "+": "plus", "_": "underscore", "!": "exclam", "@": "at", "#": "numbersign", "$": "dollar",
    "%": "percent", "^": "asciicircum", "&": "ampersand", "*": "asterisk", "(": "parenleft",
    ")": "parenright", ":": "colon", '"': "quotedbl", "<": "less", ">": "greater",
    "?": "question", "{": "braceleft", "}": "braceright", "|": "bar", "~": "asciitilde",
}

_XRANDR_RE = re.compile(r"^(\S+) connected( primary)? (\d+)x(\d+)\+(-?\d+)\+(-?\d+)")
_TREE_RE = re.compile(r'^\s+(0x[0-9a-fA-F]+) "(.*)": \("([^"]*)" "([^"]*)"\)\s+(\d+)x(\d+)\+(-?\d+)\+(-?\d+)\s+\+(-?\d+)\+(-?\d+)')
_WID_RE = re.compile(r"0x[0-9a-fA-F]+")  # a window id that is safe to put in argv
_ACTIVE_RE = re.compile(r"window id # (0x[0-9a-fA-F]+)")
# xwininfo coordinates beyond this are placeholders, not screen positions.
_GEOMETRY_LIMIT = 30000
_PID_RE = re.compile(r"_NET_WM_PID\(CARDINAL\) = (\d+)")


def _run(argv, timeout=30):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ds" % timeout
    except OSError as e:
        return 127, "", str(e)
    return p.returncode, p.stdout, p.stderr


def _read_comm(pid):
    try:
        with open("/proc/%s/comm" % pid) as f:
            return f.read().strip() or None
    except OSError:
        return None


def _same_id(a, b):
    try:
        return int(a, 16) == int(b, 16)
    except (TypeError, ValueError):
        return False


class LinuxPlatform(Platform):
    name = "linux"
    implemented = True
    phase2_plan = ""

    def __init__(self, run=None, which=None, environ=None, comm=None):
        import shutil
        self._run = run or _run
        self._which = which or shutil.which
        self._env = os.environ if environ is None else environ
        self._comm = comm or _read_comm

    # -- detection -------------------------------------------------------

    def _session(self):
        if self._env.get("DISPLAY"):
            return "x11"
        if self._env.get("WAYLAND_DISPLAY"):
            return "wayland"
        return None

    def detect(self):
        paths = {t: self._which(t) for t in TOOLS}
        return {"session": self._session(), "tools": {t: bool(p) for t, p in paths.items()},
                "paths": {t: p for t, p in paths.items() if p}}

    def _need(self, tool, what):
        if not self._which(tool):
            return {"error": "%s not found on PATH (needed for %s). Install it with your package "
                             "manager; this tool never installs it." % (tool, what)}
        return None

    def _x_ready(self):
        s = self._session()
        if s == "x11":
            return None
        if s == "wayland":
            return {"error": "Wayland session without an X display (no DISPLAY): xdotool cannot drive "
                             "it, and ydotool or grim are not supported yet. Under XWayland DISPLAY is set.",
                    "reason": "no_interactive_desktop"}
        return {"error": "no DISPLAY: not inside a graphical session, nothing to drive",
                "reason": "no_interactive_desktop"}

    def _xdotool(self, args, what):
        bad = self._need("xdotool", what) or self._x_ready()
        if bad:
            return bad
        rc, out, err = self._run(["xdotool"] + [str(a) for a in args])
        if rc != 0:
            return {"error": "xdotool failed: " + (err or out or "").strip()}
        return {"ok": True, "_out": out}

    # -- input -----------------------------------------------------------

    def click_xy(self, x, y, double=False, right=False):
        click = ["click"] + (["--repeat", "2", "--delay", "60"] if double else []) + ["3" if right else "1"]
        r = self._xdotool(["mousemove", "--sync", int(x), int(y)] + click, "click_xy")
        return r if "error" in r else {"ok": True}

    def type_text(self, text):
        if text == "":
            return {"ok": True}
        r = self._xdotool(["type", "--delay", TYPE_DELAY_MS, "--", text], "type_text")
        return r if "error" in r else {"ok": True}

    def _keysym(self, key):
        lower = str(key).lower()
        if lower in NAMED_KEYS:
            return NAMED_KEYS[lower]
        if len(str(key)) == 1:
            if key.isascii() and key.isalnum():
                return key
            if key in PUNCT_KEYS:
                return PUNCT_KEYS[key]
        return None

    def key(self, key, mods):
        if not key:
            return {"error": "no key given"}
        sym = self._keysym(key)
        if sym is None:
            return {"error": "unknown key %r. Use a single ASCII character or one of: %s"
                             % (key, ", ".join(sorted(NAMED_KEYS)))}
        names = []
        if mods.get("cmd") or mods.get("control"):
            names.append("ctrl")
        if mods.get("shift"):
            names.append("shift")
        if mods.get("option"):
            names.append("alt")
        r = self._xdotool(["key", "+".join(names + [sym])], "key")
        if "error" in r:
            return r
        return {"ok": True, "key": key, "mods": names}

    def scroll(self, direction, amount):
        out = {"ok": False, "presses": amount, "direction": direction}
        r = self._xdotool(["click", "--repeat", amount, "--delay", "10", "4" if direction == "up" else "5"],
                          "scroll")
        if "error" in r:
            out["error"] = r["error"]
            return out
        out["ok"] = True
        return out

    def cursor_position(self):
        r = self._xdotool(["getmouselocation", "--shell"], "cursor_position")
        if "error" in r:
            return None
        vals = dict(line.split("=", 1) for line in r["_out"].splitlines() if "=" in line)
        try:
            return {"x": int(vals["X"]), "y": int(vals["Y"])}
        except (KeyError, ValueError):
            return None

    # -- displays and screenshots ----------------------------------------

    def _monitors(self):
        bad = self._need("xrandr", "display geometry")
        if bad:
            return bad
        rc, out, err = self._run(["xrandr", "--query"])
        if rc != 0:
            return {"error": "xrandr failed: " + (err or "").strip()}
        mons = []
        for line in out.splitlines():
            m = _XRANDR_RE.match(line)
            if m:
                mons.append({"name": m.group(1), "primary": bool(m.group(2)), "w": int(m.group(3)),
                             "h": int(m.group(4)), "x": int(m.group(5)), "y": int(m.group(6))})
        if not mons:
            return {"error": "xrandr reported no connected display"}
        mons.sort(key=lambda m: (not m["primary"], m["x"], m["y"]))
        return mons

    def _monitor(self, display_index):
        mons = self._monitors()
        if isinstance(mons, dict):
            return None, mons
        if not display_index:
            return mons[0], None
        if display_index < 1 or display_index > len(mons):
            return None, {"error": "no display at index %d (%d display(s) reported)" % (display_index, len(mons))}
        return mons[display_index - 1], None

    def screen_width_points(self, display_index=None):
        mon, err = self._monitor(display_index)
        return err or {"widthPoints": mon["w"]}

    def _screen_info(self, opts):
        mons = self._monitors()
        if isinstance(mons, dict):
            return mons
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
        if trust is not None:
            out["trustworthy"] = trust
        if idx is not None:
            out["screenIndex"] = idx
        return out

    def screenshot(self, out_path, display):
        bad = self._x_ready()
        if bad:
            return bad
        mon, err = self._monitor(display)
        if err:
            return err
        import shutil
        import tempfile
        multi = len(self._monitors()) > 1
        geom = "%dx%d+%d+%d" % (mon["w"], mon["h"], mon["x"], mon["y"])
        resize = ["-resize", "1600x1600>", "-quality", "60"]
        grab = "maim" if self._which("maim") else ("scrot" if self._which("scrot") else None)
        conv = "convert" if self._which("convert") else ("magick" if self._which("magick") else None)
        has_import = bool(self._which("import"))
        if not has_import and (not grab or not conv):
            return {"error": "no screenshot route: need ImageMagick `import`, or maim or scrot together "
                             "with ImageMagick convert. Install them with your package manager; this "
                             "tool never installs them."}
        ext = os.path.splitext(os.path.basename(str(out_path)))[1] or ".jpg"
        # A private 0700 directory holds every capture, and the paths inside it
        # do not exist yet: no name in a shared tmp dir for anyone else to
        # pre-create, no stale file from an earlier run to be mistaken for this
        # capture, and an argv path that can never start with a dash. The result
        # is moved to out_path only after it is proven to exist and be non-empty.
        workdir = tempfile.mkdtemp(prefix="atlas-desktop-")
        tried = []
        try:
            def produced(path):
                try:
                    return os.path.getsize(path) > 0
                except OSError:
                    return False

            def attempt(label, steps):
                """Run argv steps in order. A route counts only if the last one left a real file."""
                final = steps[-1][-1]
                for argv in steps:
                    rc, out, e = self._run(argv)
                    if rc != 0:
                        tried.append("%s: %s failed (rc %s) %s" % (label, argv[0], rc, (e or out or "").strip()))
                        return False
                    if not produced(argv[-1]):
                        tried.append("%s: %s exited 0 but wrote no image (%s)"
                                     % (label, argv[0], (e or out or "no output").strip()))
                        return False
                shutil.move(final, out_path)
                return True

            if has_import:
                crop = ["-crop", geom, "+repage"] if multi else []
                final = os.path.join(workdir, "import" + ext)
                if attempt("import", [["import", "-window", "root"] + crop + resize + [final]]):
                    return {"ok": True}
            for tool in ("maim", "scrot"):
                if not self._which(tool):
                    continue
                if not conv:
                    tried.append("%s: no ImageMagick convert or magick to scale it" % tool)
                    continue
                if multi and tool == "scrot":
                    tried.append("scrot: cannot capture one display of several")
                    continue
                raw = os.path.join(workdir, tool + ".png")
                final = os.path.join(workdir, tool + "-out" + ext)
                cap = ["maim"] + (["-g", geom] if multi else []) + [raw] if tool == "maim" else ["scrot", raw]
                if attempt(tool, [cap, [conv, raw] + resize + [final]]):
                    return {"ok": True}
            return {"error": "screenshot failed on every route tried: " + "; ".join(tried)}
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    # -- windows ---------------------------------------------------------

    def _active_id(self):
        if not self._which("xprop"):
            return None
        rc, out, _ = self._run(["xprop", "-root", "_NET_ACTIVE_WINDOW"])
        m = _ACTIVE_RE.search(out or "") if rc == 0 else None
        return m.group(1) if m and int(m.group(1), 16) else None

    def _app_name(self, pid, cls):
        return (self._comm(pid) if pid else None) or (cls.split(".")[-1] if cls else "unknown")

    def _windows_wmctrl(self):
        rc, out, err = self._run(["wmctrl", "-l", "-p", "-G", "-x"])
        if rc != 0:
            return {"error": "wmctrl failed: " + (err or "").strip()}
        wins = []
        for line in out.splitlines():
            f = line.split(None, 9)
            if len(f) < 9 or not _WID_RE.fullmatch(f[0]):
                continue  # not a window id we will hand to another command
            title = f[9] if len(f) > 9 else ""
            pid = int(f[2]) if f[2].isdigit() and int(f[2]) > 0 else None
            wins.append({"id": f[0], "pid": pid, "class": f[7], "title": title,
                         "x": int(f[3]), "y": int(f[4]), "w": int(f[5]), "h": int(f[6]),
                         "fullScreen": None, "geometryTrusted": True})
        return wins

    def _windows_xwininfo(self):
        rc, out, err = self._run(["xwininfo", "-root", "-tree"])
        if rc != 0:
            return {"error": "xwininfo failed: " + (err or "").strip()}
        wins = []
        for line in out.splitlines():
            m = _TREE_RE.match(line)
            if not m or not m.group(2):
                continue
            wid = m.group(1)
            rc2, props, _ = self._run(["xprop", "-id", wid, "_NET_WM_PID", "WM_STATE", "_NET_WM_STATE"])
            if rc2 != 0 or "window state: Normal" not in props:
                continue  # not a mapped client window
            pm = _PID_RE.search(props)
            fs = None
            for pl in props.splitlines():
                if pl.startswith("_NET_WM_STATE(ATOM)"):
                    fs = "_NET_WM_STATE_FULLSCREEN" in pl
            x, y = int(m.group(9)), int(m.group(10))
            # Rootless servers (WSLg) park clients near +-32768: not a position.
            trusted = abs(x) < _GEOMETRY_LIMIT and abs(y) < _GEOMETRY_LIMIT
            wins.append({"id": wid, "pid": int(pm.group(1)) if pm else None,
                         "class": "%s.%s" % (m.group(3), m.group(4)), "title": m.group(2),
                         "x": x if trusted else None, "y": y if trusted else None,
                         "w": int(m.group(5)), "h": int(m.group(6)), "fullScreen": fs,
                         "geometryTrusted": trusted})
        return wins

    def _windows(self):
        have_wmctrl = bool(self._which("wmctrl"))
        have_tree = bool(self._which("xwininfo") and self._which("xprop"))
        if not have_wmctrl and not have_tree:
            return {"error": "no window tool found: need wmctrl, or xwininfo and xprop. Install them "
                             "with your package manager; this tool never installs them."}
        wins = self._windows_wmctrl() if have_wmctrl else self._windows_xwininfo()
        # wmctrl needs the window manager's _NET_CLIENT_LIST. Under WSLg and some
        # bare managers it is missing: wmctrl fails, or lists nothing while real
        # clients exist. Then the read-only tree walk answers.
        if have_wmctrl and have_tree and (isinstance(wins, dict) or not wins):
            tree = self._windows_xwininfo()
            if isinstance(wins, dict):
                if isinstance(tree, dict):
                    return {"error": "%s; fallback: %s" % (wins["error"], tree["error"])}
                wins = tree
            elif not isinstance(tree, dict) and tree:
                wins = tree
        if isinstance(wins, dict):
            return wins
        for w in wins:
            w["app"] = self._app_name(w["pid"], w["class"])
        return wins

    def list_apps(self):
        bad = self._x_ready()
        if bad:
            return bad
        wins = self._windows()
        if isinstance(wins, dict):
            return wins
        active = self._active_id()
        out, seen = [], set()
        for w in wins:
            key = w["pid"] or w["id"]
            if key in seen:
                continue
            seen.add(key)
            out.append({"name": w["app"], "bundleId": w["class"], "pid": w["pid"],
                        "active": bool(active and any(_same_id(active, x["id"]) for x in wins
                                                      if (x["pid"] or x["id"]) == key))})
        # key order matches the macOS shape
        return [{"name": a["name"], "bundleId": a["bundleId"], "active": a["active"], "pid": a["pid"]}
                for a in out]

    def _resolve(self, app):
        wins = self._windows()
        if isinstance(wins, dict):
            return wins
        if not app:
            active = self._active_id()
            hit = next((w for w in wins if active and _same_id(active, w["id"])), None)
            if not hit:
                return {"error": "no frontmost app detected"}
            app = hit["app"]
        mine = [w for w in wins if w["app"].lower() == str(app).lower()]
        if not mine:
            return {"error": "process not found: " + str(app)}
        return mine[0]["app"], mine

    def windows_of(self, app):
        bad = self._x_ready()
        if bad:
            return bad
        res = self._resolve(app)
        if isinstance(res, dict):
            return res
        name, mine = res
        out = []
        for i, w in enumerate(mine):
            d = {"title": w["title"], "x": w["x"], "y": w["y"], "w": w["w"], "h": w["h"],
                 "fullScreen": w["fullScreen"], "index": i}
            if not w.get("geometryTrusted", True):
                d["positionTrusted"] = False  # x and y are null: the server gave no real position
            out.append(d)
        return {"app": name, "windows": out}

    def focus_app(self, app):
        bad = self._x_ready()
        if bad:
            return bad
        res = self._resolve(app)
        if isinstance(res, dict):
            return res
        name, mine = res
        wid = mine[0]["id"]
        if not isinstance(wid, str) or not _WID_RE.fullmatch(wid):
            return {"error": "refusing: window id %r is not a hex X window id" % (wid,)}
        routes = []
        if self._which("wmctrl"):
            routes.append(("wmctrl", ["wmctrl", "-i", "-a", wid]))
        if self._which("xdotool"):
            routes.append(("xdotool windowactivate", ["xdotool", "windowactivate", wid]))
            routes.append(("xdotool windowfocus", ["xdotool", "windowfocus", wid]))
        if not routes:
            return {"error": "focus needs wmctrl or xdotool (neither found). Install one with your "
                             "package manager; this tool never installs it."}
        tried = []
        for label, argv in routes:
            rc, out, err = self._run(argv)
            if rc != 0:
                tried.append("%s failed: %s" % (label, (err or out or "").strip()))
            elif self._is_active(wid):
                return {"ok": True, "app": name}
            else:
                tried.append("%s ran but the window is not reported active" % label)
        return {"error": "could not activate %s: %s" % (name, "; ".join(tried))}

    def _is_active(self, wid):
        """Active per the window manager, else holding X input focus per xdotool."""
        active = self._active_id()
        if active and _same_id(active, wid):
            return True
        if self._which("xdotool"):
            rc, out, _ = self._run(["xdotool", "getwindowfocus"])
            try:
                return rc == 0 and int(out.strip()) == int(wid, 16)  # xdotool prints decimal
            except ValueError:
                return False
        return False

    # -- native element tree (AT-SPI): not implemented ---------------------

    def _no_atspi(self, what):
        return {"error": "%s needs the AT-SPI accessibility tree, which this Linux backend does not "
                         "implement (it was not available to build and test against). Use coordinates "
                         "from a screenshot, or the web layer for browsers." % what}

    def find_elements(self, app, role, name, limit, window_index):
        return self._no_atspi("find")

    def press_element(self, app, role, name, index):
        return self._no_atspi("press")

    def native_query(self, command, args):
        if command == "list-apps":
            return self.list_apps()
        if command == "windows":
            return self.windows_of(args.get("app"))
        if command == "activate":
            return self.focus_app(args.get("app"))
        if command == "screen":
            return self._screen_info(args)
        if command in ("find", "press"):
            return self._no_atspi(command)
        return {"error": "unknown native query: %s" % command}

    def capabilities(self):
        d = self.detect()
        t = d["tools"]
        return {"platform": self.name, "implemented": True, "session": d["session"], "tools": t,
                "input": bool(t["xdotool"]) and d["session"] == "x11",
                "windows": bool(t["wmctrl"] or (t["xwininfo"] and t["xprop"])),
                "focus": bool(t["wmctrl"] or t["xdotool"]),
                "screenshot": bool(t["import"] or ((t["maim"] or t["scrot"]) and (t["convert"] or t["magick"]))),
                "clipboard": bool(t["xclip"]),
                "elementTree": False,
                "elementTreeNote": "AT-SPI is not implemented"}
