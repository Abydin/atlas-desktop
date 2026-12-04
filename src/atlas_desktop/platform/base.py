"""Platform backend interface for atlas-desktop.

One backend per operating system drives the native layer: mouse, keyboard,
screenshots, app and window listing, and the native element tree. The web
layer (browsers) is a separate axis, chosen by engine, see the README.

Conventions kept from the macOS code so the CLI's JSON shapes do not change:
a backend method that can fail at run time returns a dict with an "error"
key, exactly like the old helpers did. A backend that does not exist yet
raises PlatformNotSupported instead, and the CLI turns that into an error
object naming what the next phase will use.

Stdlib only.
"""


class PlatformNotSupported(RuntimeError):
    """The operation has no backend on this OS yet (or never will)."""


class Platform(object):
    #: short id used in output and tests: "macos", "windows", "linux"
    name = "unknown"
    #: True only when the backend was actually run and tested
    implemented = False
    #: what the next phase plans to use, shown in errors and `desktop setup`
    phase2_plan = ""

    # -- helpers ---------------------------------------------------------

    def unsupported(self, what):
        raise PlatformNotSupported(
            "%s is not available on %s yet. %s This backend is a stub: nothing "
            "here has been run or tested on this OS."
            % (what, self.name, self.phase2_plan))

    # -- input -----------------------------------------------------------

    def click_xy(self, x, y, double=False, right=False):
        """Click screen point (x, y) in points. Returns {"ok": True} or {"error": ...}."""
        self.unsupported("click_xy")

    def type_text(self, text):
        """Type text at the current focus. Returns {"ok": True} or {"error": ...}."""
        self.unsupported("type_text")

    def key(self, key, mods):
        """Press a key combo. mods is a dict of cmd/shift/option/control booleans."""
        self.unsupported("key")

    def scroll(self, direction, amount):
        """Scroll up or down. Returns {"ok", "presses", "direction"} or an error dict."""
        self.unsupported("scroll")

    def cursor_position(self):
        """Live cursor point as {"x", "y"} or None. Never guesses."""
        self.unsupported("cursor_position")

    # -- screen ----------------------------------------------------------

    def screenshot(self, out_path, display):
        """Capture display (1-based int) to a JPEG at out_path, longest side
        1600 px. Returns {"ok": True} or {"error": ...}."""
        self.unsupported("screenshot")

    def screen_width_points(self, display_index=None):
        """Width of a display in points, or an {"error": ...} dict."""
        self.unsupported("screen_width_points")

    # -- apps and windows ------------------------------------------------

    def list_apps(self):
        self.unsupported("list_apps")

    def focus_app(self, app):
        self.unsupported("focus_app")

    def windows_of(self, app):
        self.unsupported("windows_of")

    def find_elements(self, app, role, name, limit, window_index):
        """Native element search. Returns what the macOS `find` returns."""
        self.unsupported("find_elements")

    def press_element(self, app, role, name, index):
        """Run an element's own default action (macOS AXPress, Windows UIA
        InvokePattern, Linux AT-SPI do_action) instead of a coordinate click."""
        self.unsupported("press_element")

    def snapshot(self, app, limit, window_index):
        """Snapshot of the native element tree: find with no role or name
        filter, same return shape as find_elements."""
        return self.find_elements(app, None, None, limit, window_index)

    def native_query(self, command, args):
        """Raw native-tree query used by the macOS-only helpers (display
        geometry, element press, ...). Only the macOS backend has one."""
        self.unsupported("native_query")

    # -- reporting -------------------------------------------------------

    def capabilities(self):
        """What this backend can do, for `desktop setup`. Must not claim
        more than was run."""
        return {"platform": self.name, "implemented": self.implemented,
                "plan": self.phase2_plan}
