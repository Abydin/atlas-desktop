"""`desktop setup`: read-only readiness report for the whole machine, plus
per-browser one-time fixes that run only with explicit consent.

Default is a dry run that changes nothing. A fix is applied only when the
caller passes --apply and says yes for that one browser (--yes <browser> or an
interactive prompt), after being shown exactly what will change. A file is
backed up first (<file>.atlas-backup-<date>). A running browser is never quit
without a separate explicit yes (--yes-quit <browser> or a prompt). macOS
privacy permissions (TCC) are only ever read, never changed.

Everything here that is not macOS is detection and instructions only. The
Windows and Linux paths were not run on those systems.
"""

import datetime
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

from . import cdp as _cdp

# (name, family, macOS bundle dir name, Linux executables, Windows exe paths)
# Windows and Linux columns are UNVERIFIED expectations, never run.
BROWSERS = [
    ("Google Chrome", "chromium", "Google Chrome.app", ("google-chrome", "google-chrome-stable", "chrome"),
     (r"Google\Chrome\Application\chrome.exe",)),
    ("Arc", "chromium", "Arc.app", (), ()),
    ("Dia", "chromium", "Dia.app", (), ()),
    ("Brave Browser", "chromium", "Brave Browser.app", ("brave", "brave-browser"),
     (r"BraveSoftware\Brave-Browser\Application\brave.exe",)),
    ("Microsoft Edge", "chromium", "Microsoft Edge.app", ("microsoft-edge", "msedge"),
     (r"Microsoft\Edge\Application\msedge.exe",)),
    ("Vivaldi", "chromium", "Vivaldi.app", ("vivaldi",), (r"Vivaldi\Application\vivaldi.exe",)),
    ("Opera", "chromium", "Opera.app", ("opera",), ()),
    ("Chromium", "chromium", "Chromium.app", ("chromium", "chromium-browser"), ()),
    ("Safari", "safari", "Safari.app", (), ()),
    ("Firefox", "firefox", "Firefox.app", ("firefox",), (r"Mozilla Firefox\firefox.exe",)),
    ("Zen", "firefox", "Zen.app", ("zen", "zen-browser"), ()),
]

CHROME_PREFS_KEY = ("browser", "allow_javascript_apple_events")
SAFARI_DOMAIN = os.path.join("Library", "Containers", "com.apple.Safari", "Data", "Library",
                             "Preferences", "com.apple.Safari")


WEB_LAYER_NOT_MAC = ("The browser web layer (CDP, Marionette) has only been run on macOS. CDP is refused "
                     "on Windows and was never run on Linux; Marionette is refused on both. "
                     "The native-layer commands are separate and have their own backends")


def today():
    return datetime.date.today().isoformat()


class Env(object):
    """Everything setup touches, injectable so tests never hit a real
    browser, plist or process."""

    def __init__(self, platform, home=None, run=subprocess.run, which=shutil.which,
                 isdir=os.path.isdir, environ=None, listener_probe=None,
                 applescript_probe=None, marionette_probe=None, cdp_probe=None,
                 running_names=None, sleep=time.sleep, now=today, is_running=None):
        self.platform = platform
        self.home = home or os.path.expanduser("~")
        self.run, self.which, self.isdir = run, which, isdir
        self.environ = os.environ if environ is None else environ
        self.applescript_probe, self.marionette_probe, self.cdp_probe = (
            applescript_probe, marionette_probe, cdp_probe)
        self.running_names = running_names  # callable -> set of names, or None
        self.is_running = is_running  # callable name -> bool (the CLI's AppleScript-safe check)
        self.sleep, self.now = sleep, now


# ---------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------

def _mac_app_path(env, bundle):
    for base in ("/Applications", os.path.join(env.home, "Applications")):
        p = os.path.join(base, bundle)
        if env.isdir(p):
            return p
    return None


def detect_installed(env, entry):
    name, _family, bundle, linux_bins, win_paths = entry
    if env.platform.name == "macos":
        return _mac_app_path(env, bundle)
    if env.platform.name == "linux":
        for b in linux_bins:
            p = env.which(b)
            if p:
                return p
        return None
    if env.platform.name == "windows":
        for root in (env.environ.get("ProgramFiles"), env.environ.get("ProgramFiles(x86)"),
                     env.environ.get("LOCALAPPDATA")):
            for rel in win_paths:
                if root and os.path.exists(os.path.join(root, rel)):
                    return os.path.join(root, rel)
        return None
    return None


def running_set(env):
    """Set of running GUI app names, or None when it cannot be read."""
    if env.running_names is not None:
        return env.running_names()
    try:
        apps = env.platform.list_apps()
    except Exception:
        return None
    if not isinstance(apps, list):
        return None
    return set(a.get("name") for a in apps)


# ---------------------------------------------------------------------------
# state readers
# ---------------------------------------------------------------------------

_PROFILE_RE = re.compile(r"[A-Za-z0-9 _-]{1,64}")  # covers Default and "Profile <n>"


def validate_profile(profile):
    """The profile argument is joined into a path, so only a plain directory
    name is accepted: `Default`, `Profile <n>`, or letters, digits, space,
    underscore and hyphen (1 to 64). No separators, dots or absolute paths."""
    if not isinstance(profile, str) or not _PROFILE_RE.fullmatch(profile) or not profile.strip():
        raise ValueError("invalid --profile %r: use Default, Profile <n>, or 1 to 64 of letters, "
                         "digits, space, underscore, hyphen" % (profile,))
    return profile


def chrome_prefs_path(env, profile="Default"):
    validate_profile(profile)
    return os.path.join(env.home, "Library", "Application Support", "Google", "Chrome",
                        profile, "Preferences")


def read_chrome_setting(path):
    """True/False/None (key absent) or the string 'unreadable'."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return "unreadable"
    cur = data
    for k in CHROME_PREFS_KEY:
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


def safari_domain(env):
    return os.path.join(env.home, SAFARI_DOMAIN)


def read_safari_setting(env):
    try:
        p = env.run(["defaults", "read", safari_domain(env), "AllowJavaScriptFromAppleEvents"],
                    capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "unreadable"
    if p.returncode != 0:
        return None
    return p.stdout.strip() in ("1", "true", "YES")


# ---------------------------------------------------------------------------
# per-browser fix descriptions (what would change, exactly)
# ---------------------------------------------------------------------------

def cdp_command(env, name="Google Chrome"):
    prof = os.path.join(env.environ.get("TMPDIR", "/tmp").rstrip("/") or "/tmp", "atlas-cdp-profile")
    if env.platform.name == "macos":
        return 'open -na "%s" --args --remote-debugging-port=%d --user-data-dir=%s' % (
            name, _cdp.DEFAULT_PORT, prof)
    return ("<browser executable> --remote-debugging-port=%d --user-data-dir=<a new empty directory>"
            % _cdp.DEFAULT_PORT)


def build_fix(env, name, family, profile="Default"):
    """The one-time fix for a browser, as data. `appliable` fixes can be
    applied by `--apply`; others are launch flags or menu steps the user runs."""
    mac = env.platform.name == "macos"
    if name == "Google Chrome" and mac:
        path = chrome_prefs_path(env, profile)
        cur = read_chrome_setting(path)
        fix = {"id": "chrome-apple-events", "appliable": cur is not True and cur != "unreadable",
               "needsQuit": True, "file": path, "currentValue": cur,
               "change": "set browser.allow_javascript_apple_events to true in %s (Chrome must be quit; "
                         "it rewrites this file on exit)" % path,
               "backup": "%s.atlas-backup-%s" % (path, env.now())}
        if cur is True:
            fix["alreadySet"] = True
        if cur == "unreadable":
            fix["note"] = "Preferences not found or not JSON; start Chrome once so the profile exists"
        return fix
    if name == "Safari" and mac:
        cur = read_safari_setting(env)
        return {"id": "safari-apple-events", "appliable": cur is not True and cur != "unreadable",
                "needsQuit": True, "currentValue": cur, "alreadySet": cur is True,
                "change": "defaults write %s AllowJavaScriptFromAppleEvents -bool true (Safari must be quit)"
                          % safari_domain(env),
                "backup": "%s.plist.atlas-backup-%s" % (safari_domain(env), env.now())}
    if name == "Dia" and mac:
        return {"id": "dia-launch-flag", "appliable": False,
                "change": "start Dia with --enable-applescript-javascript (no file is edited)",
                "command": 'open -na "Dia" --args --enable-applescript-javascript'}
    if family == "chromium":
        if mac:
            return {"id": "chromium-menu-or-cdp", "appliable": False,
                    "change": "View > Developer > Allow JavaScript from Apple Events (menu), or use CDP: "
                              + cdp_command(env, name),
                    "note": "the Preferences-file fix was only verified on Google Chrome"}
        return {"id": "cdp-launch", "appliable": False,
                "change": "start the browser for the session with CDP: " + cdp_command(env, name),
                "note": WEB_LAYER_NOT_MAC}
    if family == "firefox":
        fix = {"id": "marionette-launch", "appliable": False,
               "change": "start the browser with -marionette (quit any running instance first)",
               "command": {"macos": "/Applications/%s.app/Contents/MacOS/%s -marionette"
                                    % (name, name.lower())}.get(env.platform.name, "<browser> -marionette")}
        if not mac:
            fix["note"] = ("Marionette is macOS-only for now: the listener check only accepts a Firefox or Zen "
                           "app bundle under an Applications folder, so it is refused on this OS. " + WEB_LAYER_NOT_MAC)
        return fix
    if family == "safari":
        return {"id": "safari-macos-only", "appliable": False,
                "change": "Safari's web layer needs macOS and AppleScript; there is no route on this OS"}
    return {"id": "none", "appliable": False, "change": ""}


# ---------------------------------------------------------------------------
# machine readiness (read-only)
# ---------------------------------------------------------------------------

def screen_recording_preflight():
    """CGPreflightScreenCaptureAccess via ctypes: read-only, never prompts.
    None when it cannot be asked. Reflects the permission of the process
    that macOS holds responsible for this one (normally the terminal app)."""
    try:
        import ctypes
        lib = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        lib.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        return bool(lib.CGPreflightScreenCaptureAccess())
    except (OSError, AttributeError):
        return None


def machine_readiness(env, tmpdir):
    p = env.platform
    if p.name == "macos":
        out = {"platform": "macos", "implemented": True, "readOnly": True}
        try:
            r = p.find_elements("Finder", None, None, 1, 0)
        except Exception as e:  # never break the report
            r = {"error": "probe failed (%s)" % type(e).__name__}
        if isinstance(r, dict) and "error" in r:
            out["accessibility"] = {
                "granted": False, "probe": "find in Finder",
                "fix": "System Settings > Privacy & Security > Accessibility: enable the terminal app "
                       "you run desktop from (then re-run). This tool never changes it."}
        elif isinstance(r, dict) and r.get("matches"):
            out["accessibility"] = {"granted": True, "probe": "find in Finder returned an element"}
        else:
            out["accessibility"] = {"granted": None, "probe": "find in Finder returned no element",
                                    "note": "inconclusive: an ungranted terminal also reads an "
                                            "empty tree; open a Finder window and re-run"}
        shot = os.path.join(tmpdir, "atlas-setup-probe.jpg")
        try:
            sr = p.screenshot(shot, 1)
        except Exception as e:
            sr = {"error": "probe failed (%s)" % type(e).__name__}
        try:
            os.remove(shot)
        except OSError:
            pass
        pre = screen_recording_preflight()
        rec = {"screenshotCommand": "error" not in sr, "preflight": pre,
               "probe": "screenshot, then CGPreflightScreenCaptureAccess"}
        if "error" in sr:
            rec["granted"] = False
        elif pre is None:
            rec["granted"] = None
            rec["note"] = ("screenshot ran, but macOS still produces images without the permission "
                           "(no window contents), and the preflight call was unavailable: inconclusive")
        else:
            rec["granted"] = pre
        if rec["granted"] is not True:
            rec["fix"] = ("System Settings > Privacy & Security > Screen & System Audio Recording: "
                          "enable the terminal app. This tool never changes it.")
        out["screenRecording"] = rec
        return out
    if p.name == "windows":
        caps = p.capabilities()
        needs = []
        if not caps.get("powershell"):
            needs.append("Windows PowerShell 5.1 (powershell.exe) for the UI Automation and screenshot calls")
        if not caps.get("scriptPresent"):
            needs.append("_win.ps1 next to the package (reinstall)")
        if caps.get("interactiveSession") is False:
            needs.append("run inside the logged-in user's interactive session: input injection and UI "
                         "Automation do not work from an SSH session, a locked screen or a service")
        ready = None if caps.get("interactiveSession") is None else not needs
        return {"platform": "windows", "implemented": True, "readOnly": True,
                "backendAvailable": ready, "capabilities": caps, "needs": needs,
                "constraints": [
                    "integrity level: UI Automation and SendInput cannot drive a window of higher "
                    "integrity (an elevated app) from a normal one, so run the tool at the same level",
                    "UAC: secure-desktop prompts are out of reach for any input injection"],
                "message": "Native layer: ctypes SendInput and Windows PowerShell UI Automation. Web layer: "
                           "CDP and Marionette are still refused on Windows because their listener "
                           "verification is lsof-based and has no Windows equivalent yet."}
    if p.name == "linux":
        # DISPLAY wins over WAYLAND_DISPLAY: under XWayland (WSLg) both are set and X tools work
        sess = env.environ.get("XDG_SESSION_TYPE") or ("x11" if env.environ.get("DISPLAY")
                                                      else ("wayland" if env.environ.get("WAYLAND_DISPLAY") else None))
        x_display = bool(env.environ.get("DISPLAY"))
        tools = {t: bool(env.which(t)) for t in ("xdotool", "wmctrl", "xclip", "xprop", "xwininfo", "xrandr",
                                                 "import", "maim", "scrot", "convert", "magick")}
        needs = []
        if not x_display:
            needs.append("an X display (DISPLAY set; XWayland counts). A Wayland-only session is not supported")
        if not tools["xdotool"]:
            needs.append("xdotool for mouse, keyboard, scroll and cursor")
        if not (tools["wmctrl"] or (tools["xwininfo"] and tools["xprop"])):
            needs.append("wmctrl (or xwininfo and xprop) to list windows")
        if not (tools["wmctrl"] or tools["xdotool"]):
            needs.append("wmctrl or xdotool to focus a window")
        if not tools["xrandr"]:
            needs.append("xrandr for display geometry")
        if not (tools["import"] or ((tools["maim"] or tools["scrot"]) and (tools["convert"] or tools["magick"]))):
            needs.append("a screenshot route: ImageMagick import, or maim or scrot with ImageMagick convert")
        return {"platform": "linux", "implemented": True, "readOnly": True,
                "backendAvailable": x_display and tools["xdotool"],
                "needs": needs,
                "detected": {"sessionType": sess, "tools": tools,
                             "note": "detected from the environment and PATH; this tool never installs anything"},
                "elementTree": "AT-SPI element find and press are not implemented on Linux",
                "message": "Native layer: xdotool, wmctrl or xwininfo and xprop, xrandr, ImageMagick. Web "
                           "layer: CDP (Chromium family) and Marionette (Firefox, Zen)."}
    return {"platform": p.name, "implemented": False, "readOnly": True, "message": "No backend for this OS."}


# ---------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------

def build_report(env, only=None, probe=True, profile="Default", tmpdir="/tmp"):
    running = running_set(env)
    browsers = []
    for entry in BROWSERS:
        name, family = entry[0], entry[1]
        if only and name.lower() not in only:
            continue
        path = detect_installed(env, entry)
        item = {"browser": name, "family": family, "installed": bool(path)}
        if path:
            item["path"] = path
        if not path:
            browsers.append(item)
            continue
        is_running = None if running is None else name in running
        item["running"] = is_running
        engines = {"chromium": ["applescript (macOS)", "cdp"], "safari": ["applescript (macOS)"],
                   "firefox": ["marionette"]}[family]
        item["engines"] = engines
        item["webLayer"] = {"ready": None, "checked": False}
        if probe and is_running:
            item["webLayer"] = probe_browser(env, name, family)
        elif not probe:
            item["webLayer"]["note"] = "probe skipped (--no-probe)"
        else:
            item["webLayer"]["note"] = "not running, so it was not probed"
        item["fix"] = build_fix(env, name, family, profile)
        browsers.append(item)
    return {"platform": env.platform.name, "dryRun": True, "machine": machine_readiness(env, tmpdir),
            "browsers": browsers, "cdp": cdp_status(env, probe)}


def cdp_status(env, probe=True):
    """Is a verified CDP listener up? Read-only apart from the one 1+1."""
    port = _cdp.port_from_env()
    plat = {"windows": "win32", "linux": "linux", "macos": "darwin"}.get(env.platform.name, sys.platform)
    problem, _pid = _cdp.inspect_listener(port, run=env.run, platform=plat)
    out = {"port": port, "command": cdp_command(env),
           "note": "needs a non-default --user-data-dir: Chrome 158 on macOS opened no debug port when "
                   "started against its default data dir (measured, see README)"}
    if problem is None:
        out.update(listening=True, verified=True)
        if probe and env.cdp_probe:
            ok, val, err = env.cdp_probe()
            out["ready"] = bool(ok and val == "2")
            if not out["ready"]:
                out["reason"] = err or "unexpected reply"
    elif problem.startswith("No browser is listening"):
        out.update(listening=False, ready=False)
    else:
        out.update(listening=True, verified=False, ready=False, reason=problem)
    return out


def probe_browser(env, name, family):
    """Try the engine that applies and report whether page JS ran. Sends
    only the expression 1+1."""
    if family in ("chromium", "safari") and env.platform.name == "macos" and env.applescript_probe:
        ok, out, err = env.applescript_probe(name, family)
        r = {"checked": True, "engine": "applescript", "ready": bool(ok and out == "2")}
        if not r["ready"]:
            r["reason"] = err or "unexpected reply"
        return r
    if family == "chromium" and env.cdp_probe:
        ok, out, err = env.cdp_probe()
        r = {"checked": True, "engine": "cdp", "ready": bool(ok and out == "2")}
        if not r["ready"]:
            r["reason"] = err or "unexpected reply"
        return r
    if family == "firefox" and env.marionette_probe:
        ok, out, err = env.marionette_probe()
        r = {"checked": True, "engine": "marionette", "ready": bool(ok and out == "2")}
        if not r["ready"]:
            r["reason"] = err or "unexpected reply"
        return r
    return {"checked": False, "ready": None, "note": "no probe available on this platform"}


# ---------------------------------------------------------------------------
# applying a fix (consent flow)
# ---------------------------------------------------------------------------

def _backup_name(path, now):
    cand = "%s.atlas-backup-%s" % (path, now)
    n = 1
    while os.path.exists(cand):  # never overwrite an earlier backup
        n += 1
        cand = "%s.atlas-backup-%s-%d" % (path, now, n)
    return cand


def set_chrome_setting(path, now):
    """Back up then set the key to true. Returns (backup_path, new_value).
    The rewrite keeps the file's mode, uses a private temp file in the same
    directory, and replaces the real target; a symlink that points outside
    the profile directory is refused before anything is written."""
    real = os.path.realpath(path)
    profile_dir = os.path.realpath(os.path.dirname(path))
    if os.path.islink(path) and os.path.commonpath([real, profile_dir]) != profile_dir:
        raise PermissionError("Preferences is a symlink pointing outside the profile directory")
    backup = _backup_name(path, now)
    shutil.copy2(real, backup)
    with open(real, "r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("browser", {})["allow_javascript_apple_events"] = True
    mode = stat.S_IMODE(os.stat(real).st_mode)
    fd, tmp = tempfile.mkstemp(prefix="Preferences.atlas-", suffix=".tmp", dir=os.path.dirname(real))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return backup, read_chrome_setting(path)


def quit_browser(env, name, timeout=20):
    """Ask the app to quit (AppleScript, bounded) and wait until it is gone.
    Never sends the AppleScript unless the app is running: telling a stopped
    app to quit can START it."""
    if env.is_running is not None:
        running = env.is_running(name)
    else:
        names = running_set(env)
        if names is None:
            return False  # cannot tell, so do not risk launching it
        running = name in names
    if not running:
        return True  # nothing to quit
    try:
        env.run(["osascript", "-e", 'tell application "%s" to quit' % name.replace('"', ""),],
                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = running_set(env)
        if r is not None and name not in r:
            return True
        env.sleep(0.5)
    return False


def apply_fix(env, item, yes, confirm, profile="Default"):
    """Apply one browser's fix. `yes` is the set of lowercase browser names
    given with --yes (it pre-approves the settings edit ONLY). Quitting a
    running browser has no command-line bypass: it always goes through
    `confirm(question) -> bool`, which must return False unless a live human
    answers on a terminal. Returns a result dict."""
    name = item["browser"]
    fix = item.get("fix", {})
    res = {"browser": name, "fix": fix.get("id")}
    if not fix.get("appliable"):
        res["status"] = "nothing-to-apply" if fix.get("alreadySet") else "manual"
        res["detail"] = ("the setting is already on" if fix.get("alreadySet") else fix.get("change", ""))
        return res
    shown = "%s: %s. A backup is written first (%s)." % (name, fix["change"], fix.get("backup"))
    res["shown"] = shown
    if name.lower() not in yes and not confirm("Apply this change? " + shown):
        res["status"] = "declined"
        return res
    # re-check at apply time; if it cannot be read, assume it is running
    now_running = running_set(env)
    if now_running is None or name in now_running:
        if not confirm("%s is running. Quit it now (unsaved work may be lost)?" % name):
            res["status"] = "refused"
            res["detail"] = "%s is running and quitting it was not approved. Nothing changed." % name
            return res
        if not quit_browser(env, name):
            res["status"] = "failed"
            res["detail"] = "%s did not quit within the time limit. Nothing changed." % name
            return res
        res["quit"] = True
    try:
        if fix["id"] == "chrome-apple-events":
            backup, now_value = set_chrome_setting(fix["file"], env.now())
            res["backup"] = backup
            res["retest"] = {"method": "re-read the Preferences file", "value": now_value}
        elif fix["id"] == "safari-apple-events":
            plist = safari_domain(env) + ".plist"
            if os.path.exists(plist):
                backup = _backup_name(plist, env.now())
                shutil.copy2(plist, backup)
                res["backup"] = backup
            w = env.run(["defaults", "write", safari_domain(env), "AllowJavaScriptFromAppleEvents",
                         "-bool", "true"], capture_output=True, text=True, timeout=15)
            if w.returncode != 0:
                res["status"] = "failed"
                res["detail"] = "defaults write failed"
                return res
            res["retest"] = {"method": "defaults read", "value": read_safari_setting(env)}
        else:
            res["status"] = "manual"
            return res
    except (OSError, ValueError) as e:
        res["status"] = "failed"
        res["detail"] = "%s (original file left as it was or restorable from the backup)" % type(e).__name__
        return res
    ok = res["retest"]["value"] is True
    res["status"] = "applied" if ok else "failed"
    res["note"] = ("the file now reads true. Start %s and run `desktop setup` again to probe the live "
                   "web layer; that part is not re-tested here because the browser is not running"
                   % name) if ok else "the setting did not read back as true"
    return res


def run_setup(env, only=None, probe=True, apply=False, yes=(), confirm=None,
              profile="Default", tmpdir="/tmp"):
    validate_profile(profile)
    report = build_report(env, only=only, probe=probe, profile=profile, tmpdir=tmpdir)
    if not apply:
        return report
    report["dryRun"] = False
    confirm = confirm or (lambda q: False)
    yes = set(y.lower() for y in yes)
    report["applied"] = [apply_fix(env, b, yes, confirm, profile)
                         for b in report["browsers"] if b.get("installed")]
    return report
